"""
managers/tools_manager.py — generic-движок проверки и обновления инструментов.

Движок НЕ знает про конкретные инструменты. Он итерирует список BaseTool
(из tool_registry) и единообразно выполняет три операции:

    check_all()  — локальные версии бинарников + удалённые версии инструментов
    update_all() — установка/обновление тех инструментов, что помечены needs_update

Вся специфика конкретных инструментов вынесена в managers/tool_registry.py.
Сравнение версий — в managers/tool_specs.classify_version() (единый источник).

Добавление нового инструмента не требует правок в этом файле.

────────────────────────────────────────────────────────────────────────────
Граница взаимодействия (осознанный контракт, НЕ недосмотр)
────────────────────────────────────────────────────────────────────────────
ToolsManager — bus-АГНОСТИЧНЫЙ движок: наружу он сообщает о ходе работы через
типизированные колбэки (OnLocalVersion / OnRemoteDone / OnToolStatus /
OnProgress / OnDone), а НЕ через EventBus. Это порт: движок ничего не знает ни
про UI, ни про событийный вокабуляр приложения, поэтому его можно вызвать из
теста или CLI, подсунув print-колбэки. В события шины их транслирует адаптер —
ToolsController.

Масштабирование на N инструментов НЕ затрагивает этот
файл и не меняет контракт: колбэки ключуются по имени бинарника, движок просто
итерирует DEFAULT_TOOLS. Добавление инструмента = подкласс BaseTool в
tool_registry + строка в DEFAULT_TOOLS.

Конвенция по менеджерам (чтобы стиль интеграции не расходился при росте):
  • менеджер-ДВИЖОК (чистая доменная логика, один оркестрирующий вызывающий,
    ценность в изоляции/тестируемости) → колбэки-порт, адаптер-контроллер
    переводит их в шину.  ← ЭТОТ класс.
  • менеджер-ИСТОЧНИК СОБЫТИЙ (долгоживущий, fire-and-forget прогресс многим
    слушателям, сам по себе естественный издатель) → может брать EventBus
    напрямую.  ← так сделан DownloadManager.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from dataclasses import dataclass, field

import httpx

from app_logging import get_logger
from config import (
    PACKAGE_CHECK_TIMEOUT, PACKAGE_UPGRADE_TIMEOUT, BinaryDef, Version, VersionError,
    VersionState,
)
from managers.tool_specs import (
    BaseTool, InstallContext, ManualInstallRequired,
    STATUS_OK, STATUS_OUTDATED, classify_version, status_needs_update,
)
from managers.infra.http import proxy_failed
from managers.infra.process import run_process
from managers.tool_resolver import ToolLocation, ToolOrigin, ToolResolver
from managers.package_managers import package_manager_for, uv_requirement_with_extras

if TYPE_CHECKING:
    from state import AppState

# ── Типизированные алиасы коллбэков ──────────────────────────────────────────
# check_all
OnLocalVersion = Callable[[str, str], None]              # (binary_name, local_version)
OnRemoteDone   = Callable[[str], None]                  # (binary_name) — итог в status.versions

# update_all
OnToolStatus = Callable[[str, str, str], None]           # (tool_name, code, detail)
OnProgress   = Callable[[Optional[float]], None]         # pct 0..1, или None = индетерминированный
OnDone       = Callable[..., None]                       # (had_errors: bool, critical_err: str = "")


@dataclass
class ToolsStatus:
    """Итог последней проверки В ЭТОЙ СЕССИИ — у него один владелец (ToolsManager).
    RuntimeCache сохраняет из него версии, ToolsController строит панель."""
    versions:     dict[str, VersionState] = field(default_factory=dict)   # по бинарникам
    needs_update: dict[str, bool]         = field(default_factory=dict)   # по инструментам
    remote:       dict[str, Version]      = field(default_factory=dict)   # по инструментам
    # Инструменты, чья целевая версия — из пакетного менеджера (winget): имя менеджера.
    remote_manager: dict[str, str]        = field(default_factory=dict)
    locations:    dict[str, ToolLocation] = field(default_factory=dict)   # по бинарникам
    # Проверка завершилась (после перезапуска «нужно обновить» известно только
    # из кэша — ставить по нему нечего, сначала проверка).
    complete:     bool = False
    # Хоть один запрос версии не прошёл через включённый прокси.
    proxy_failed: bool = False


def prefer_managed_copy(system_ver: Version, managed_ver: Version) -> bool:
    """Запускать управляемую копию вместо неактуальной системной?

    Да — если системная не работает, а управляемая работает, или управляемая
    строго новее. Равные — система (политика «система первой»)."""
    if isinstance(managed_ver, VersionError):
        return False
    if isinstance(system_ver, VersionError):
        return True
    return classify_version(system_ver, managed_ver) == STATUS_OUTDATED


class ToolsManager:

    def __init__(self, paths, resolver: ToolResolver | None = None) -> None:
        self._paths    = paths   # AppPaths — единый источник путей
        self._ext      = ".exe" if os.name == "nt" else ""
        self._log      = get_logger("tools")
        self._resolver = resolver or ToolResolver(paths)

        # Гард повторного запуска. Устанавливается СИНХРОННО в начале check_all()
        # до первого await — поэтому два конкурентных вызова не могут оба пройти.
        self._checking = False
        self._status = ToolsStatus()

    # ── Состояние ─────────────────────────────────────────────────────────────

    @property
    def is_checking(self) -> bool:
        """True пока выполняется check_all() — для блокировки повторного запуска."""
        return self._checking

    @property
    def status(self) -> ToolsStatus:
        return self._status

    @property
    def has_results(self) -> bool:
        return self._status.complete

    @property
    def needs_update(self) -> bool:
        """True если хотя бы один инструмент по итогам проверки подлежит обновлению."""
        return any(self._status.needs_update.values())

    @property
    def managed_overrides(self) -> list[str]:
        """Бинарники, для которых выбрана управляемая копия (переживает перезапуск)."""
        return self._resolver.managed_overrides

    # ── Пути ──────────────────────────────────────────────────────────────────

    def _binary_location(self, binary: BinaryDef) -> ToolLocation:
        """Системный инструмент первым, затем управляемая приложением копия."""
        return self._resolver.resolve(binary.filename)

    # ── Проверка версий ───────────────────────────────────────────────────────

    async def check_all(
        self,
        specs: list[BaseTool],
        state: "AppState",
        proxy_url: str | None,
        on_local_version: OnLocalVersion,
        on_remote_done:   OnRemoteDone,
    ) -> None:
        """
        Проверить локальные версии всех бинарников и удалённые версии всех инструментов.
        Гард _checking защищает от двойного запуска (раньше lock покрывал лишь сброс флагов).
        """
        if self._checking:
            return
        self._checking = True
        try:
            self._resolver.configure(state.tooling.detectors)
            self._status = status = ToolsStatus()

            # 1. Локальные версии — по каждому бинарнику каждого инструмента.
            local: dict[str, str] = {}
            locations: dict[str, ToolLocation] = {}
            for spec in specs:
                for b in spec.binaries(state):
                    # Политика «система первой»: системная копия проверяется при
                    # КАЖДОЙ проверке, даже если раньше выбрали управляемую, —
                    # иначе обновлённая через winget система не вернулась бы.
                    system = self._resolver.system(b.filename)
                    location = system if system.found else self._resolver.managed(b.filename)
                    ver = await self._probe_local_version(
                        spec, b, timeout=state.timeouts.version_probe,
                        location=location)
                    local[b.name] = ver
                    locations[b.name] = location
                    on_local_version(b.name, ver)

            # 2. Удалённые версии — один сетевой запрос на инструмент.
            to = state.timeouts
            timeout = httpx.Timeout(connect=to.connect, read=to.read,
                                    write=to.connect, pool=to.connect)
            package_remotes = await self._fetch_package_remotes(
                locations.values(),
                timeout=PACKAGE_CHECK_TIMEOUT,
                proxy_url=proxy_url,
                package_managers=state.tooling.package_managers,
            )
            # Редиректы — как у установки: URL из настроек с http→https или
            # переименованным репозиторием иначе давал «ошибку» на каждой проверке.
            async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout,
                                         follow_redirects=True) as client:
                for spec in specs:
                    primary = spec.primary_binary(state)
                    primary_location = locations.get(primary.name, ToolLocation())
                    package_key = (
                        primary_location.manager, primary_location.package_id)
                    package_known = package_key in package_remotes
                    package_remote = package_remotes.get(package_key, "")
                    if package_known:
                        # Нет доступного обновления → установленная версия и есть
                        # latest для данного package/channel (Gyan, BtbN, ...).
                        remote = package_remote or local.get(
                            primary.name, VersionError.MISSING)
                        status.remote_manager[spec.name] = primary_location.manager
                    else:
                        remote = await self._fetch_remote(spec, state, client)
                    status.remote[spec.name] = remote

                    # 3. Классификация — по каждому бинарнику; needs_update — агрегат по инструменту.
                    tool_needs = False
                    for b in spec.binaries(state):
                        loc    = local.get(b.name, VersionError.MISSING)
                        verdict = classify_version(loc, remote)
                        location = locations.get(b.name, ToolLocation())

                        # Системная копия не актуальна — управляемая может быть рабочим
                        # fallback. Решает сравнение ДВУХ ЛОКАЛЬНЫХ версий, а не с
                        # удалённой: без сети выбор не должен «прыгать» на систему.
                        if location.origin == ToolOrigin.SYSTEM and verdict != STATUS_OK:
                            managed = self._resolver.managed(b.filename)
                            use_managed = False
                            if managed.found:
                                managed_ver = await self._probe_local_version(
                                    spec, b, timeout=state.timeouts.version_probe,
                                    location=managed)
                                use_managed = prefer_managed_copy(loc, managed_ver)
                            self._resolver.prefer_managed(b.filename, use_managed)
                            if use_managed:
                                loc, location = managed_ver, managed
                                verdict = classify_version(loc, remote)
                        elif location.origin == ToolOrigin.SYSTEM:
                            self._resolver.prefer_managed(b.filename, False)

                        local[b.name] = loc
                        locations[b.name] = location
                        status.versions[b.name] = VersionState(loc, remote, verdict)
                        on_remote_done(b.name)
                        if status_needs_update(verdict, remote, loc):
                            tool_needs = True
                    status.needs_update[spec.name] = tool_needs
            status.locations = locations
            status.complete = True
        finally:
            self._checking = False

    async def _vendor_reaches_target(self, spec: BaseTool, state: "AppState",
                                     client: httpx.AsyncClient) -> bool:
        """Сборка поставщика (HTTP-источник инструмента) не ниже целевой версии
        из пакетного менеджера? Неизвестно — не мешаем установке."""
        target = self._status.remote.get(spec.name, VersionError.UNKNOWN)
        vendor = await self._fetch_remote(spec, state, client)
        if isinstance(vendor, VersionError) or isinstance(target, VersionError):
            return True
        return classify_version(vendor, target) != STATUS_OUTDATED

    async def _verify_download(self, spec: BaseTool, binary: BinaryDef, path: str,
                               timeout: float) -> bool:
        """Скачанный бинарник годится к установке: запускается и называет версию.
        Нераспознанный вызов (HTML вместо exe, битый файл) — нет; таймаут
        (антивирус проверяет свежий exe) и нужный рантайм — проверить нельзя,
        не мешаем."""
        version = await self._probe_local_version(
            spec, binary, timeout, location=ToolLocation(path, ToolOrigin.MANAGED))
        return version is not VersionError.CALL_ERROR

    async def _probe_local_version(self, spec: BaseTool, binary: BinaryDef,
                                   timeout: float,
                                   location: ToolLocation | None = None) -> str:
        """timeout — лимит локального вызова version_probe (timeouts.version_probe)."""
        path = (location or self._binary_location(binary)).path
        if not path:
            return VersionError.MISSING
        # Бинарник на месте, но без нужного рантайма запускать его бессмысленно
        # (generic yt-dlp без Python упадёт с непонятной ошибкой вызова).
        if spec.missing_runtime():
            return VersionError.NEEDS_RUNTIME
        # Любой сбой одного бинарника — его CALL_ERROR, а не обрыв всей проверки.
        try:
            result = await run_process(spec.version_command(binary, path),
                                       timeout=timeout, env=self._resolver.process_env())
            if result.timed_out:
                # Медленный старт (антивирус проверяет свежий exe, launcher pip/uv) —
                # не поломка: TIMEOUT не ведёт к переустановке.
                self._log.warning("Version probe timed out for %s at %s", binary.name, path)
                return VersionError.TIMEOUT
            if not result.ok:
                self._log.warning("Version probe failed for %s at %s (code %s): %s",
                                  binary.name, path, result.returncode, result.text())
                return VersionError.CALL_ERROR
            return spec.parse_version(binary, result.text()) or VersionError.CALL_ERROR
        except Exception:
            self._log.exception("Failed to get local version for %s", binary.name)
            return VersionError.CALL_ERROR

    async def _fetch_remote(self, spec: BaseTool, state: "AppState",
                            client: httpx.AsyncClient) -> str:
        # Общий лимит запроса = timeouts.read (httpx-клиент стережёт фазы
        # соединения/чтения, wait_for — весь вызов целиком).
        try:
            url = spec.version_url(state)
            return await asyncio.wait_for(
                spec.fetch_remote_version(client, url), timeout=state.timeouts.read)
        except Exception as err:
            self._log.warning("Failed to get remote version for %s", spec.name, exc_info=True)
            if proxy_failed(err, state.effective_proxy()):
                self._status.proxy_failed = True
            return VersionError.REMOTE_ERROR

    async def _fetch_package_remotes(
        self, locations, timeout: float, proxy_url: str | None,
        package_managers,
    ) -> dict[tuple[str, str], Version]:
        """Проверить каждый package manager один раз; '' = пакет актуален,
        VersionError.UNKNOWN — вывод менеджера не распознан."""
        grouped: dict[str, set[str]] = {}
        for location in locations:
            if location.manager and location.package_id:
                grouped.setdefault(location.manager, set()).add(location.package_id)

        result: dict[tuple[str, str], Version] = {}
        for manager, package_ids in grouped.items():
            adapter = package_manager_for(manager, package_managers)
            if adapter is None:
                continue
            command = self._manager_command(adapter.check_command(proxy_url))
            # Некоторые менеджеры умеют обновлять пакет, но не имеют безопасной
            # команды проверки обновлений (uv tool). Для них BaseTool сам
            # получает remote version через свой HTTP endpoint. Менеджер не
            # найден в системных папках — тоже нечем проверять.
            if not command:
                continue
            try:
                run = await run_process(command, timeout=timeout,
                                        env=self._resolver.process_env())
            except Exception:
                self._log.warning("Package update check failed for %s", manager, exc_info=True)
                continue
            if not run.ok:
                self._log.warning("Package update check failed for %s (code %s, timed out %s)",
                                  manager, run.returncode, run.timed_out)
                continue
            text = run.output.decode("utf-8", errors="replace")
            for package_id in package_ids:
                parsed = adapter.parse_available_version(text, package_id)
                if parsed is None:
                    self._log.warning("Unrecognized %s output, version of %s unknown",
                                      manager, package_id)
                    parsed = VersionError.UNKNOWN
                result[(manager, package_id)] = parsed
        return result

    # ── Установка / обновление ────────────────────────────────────────────────

    async def update_all(
        self,
        specs: list[BaseTool],
        state: "AppState",
        proxy_url: str | None,
        on_status:   OnToolStatus,
        on_progress: OnProgress,
        on_done:     OnDone,
        busy:        Callable[[], bool] | None = None,
    ) -> None:
        """Установить/обновить инструменты, помеченные needs_update в последней check_all().
        busy() — идут загрузки: замену бинарника под работающим процессом
        откладываем (статус "busy"), остальные инструменты продолжают."""
        had_errors = False
        try:
            self._resolver.configure(state.tooling.detectors)
            # tools_dir может быть в профиле пользователя и ещё не существовать —
            # создаём перед первой записью (stream_to_file пишет в неё напрямую).
            os.makedirs(self._paths.tools_dir, exist_ok=True)
            # Остатки установки, оборванной падением или снятием процесса.
            for stale in Path(self._paths.tools_dir).glob(".staging-*"):
                shutil.rmtree(stale, ignore_errors=True)
            async with httpx.AsyncClient(proxy=proxy_url, timeout=state.timeouts.tool_download,
                                         follow_redirects=True) as client:
                for spec in specs:
                    if not self._status.needs_update.get(spec.name):
                        continue
                    # Загрузку могли начать, пока ставились предыдущие инструменты.
                    if busy is not None and busy():
                        on_status(spec.name, "busy", "")
                        continue

                    on_status(spec.name, "downloading", "")
                    ctx = InstallContext(
                        client=client,
                        tools_dir=str(self._paths.tools_dir),
                        ext=self._ext,
                        download_url=spec.download_url(state),
                        on_progress=on_progress,
                        state=state,
                        verify=lambda b, path, s=spec: self._verify_download(
                            s, b, path, state.timeouts.version_probe),
                    )
                    try:
                        primary = spec.primary_binary(state)
                        location = self._status.locations.get(
                            primary.name, self._binary_location(primary))

                        upgraded = False
                        if location.origin == ToolOrigin.SYSTEM:
                            upgraded = await self._try_system_upgrade(
                                spec, state, location.path, PACKAGE_UPGRADE_TIMEOUT,
                                proxy_url, location.manager, location.package_id)
                            if upgraded:
                                refreshed = await self._probe_local_version(
                                    spec, primary,
                                    timeout=state.timeouts.version_probe,
                                    location=location,
                                )
                                upgraded = classify_version(
                                    refreshed,
                                    self._status.remote.get(
                                        spec.name, VersionError.UNKNOWN),
                                ) == STATUS_OK

                        if not upgraded:
                            manager = self._status.remote_manager.get(spec.name, "")
                            if manager and not await self._vendor_reaches_target(
                                    spec, state, client):
                                # Цель — версия из каталога менеджера (BtbN, nightly…),
                                # сборка поставщика до неё не дотягивает: перекачка
                                # ~100 МБ ничего бы не дала («устарело» навсегда).
                                on_status(spec.name, "package", manager)
                                continue
                            await spec.install(ctx)
                            for binary in spec.binaries(state):
                                self._resolver.prefer_managed(binary.filename)
                        on_status(spec.name, "ok", "")
                    except ManualInstallRequired as manual:
                        on_status(spec.name, "manual", manual.hint)
                    except Exception as err:
                        had_errors = True
                        self._log.exception("Failed to update %s", spec.name)
                        on_status(spec.name, "error", str(err))

            on_done(had_errors)

        except Exception as err:
            self._log.exception("Critical tools update failure")
            on_done(had_errors=True, critical_err=str(err))

    # ── Утилиты ───────────────────────────────────────────────────────────────

    def _manager_command(self, command: list[str]) -> list[str]:
        """Команда менеджера пакетов с абсолютным путём к нему ([] — не найден):
        по голому имени Windows сначала искала бы в папке программы."""
        executable = self._resolver.executable(command[0]) if command else ""
        return [executable, *command[1:]] if executable else []

    async def _uv_command_with_extras(self, command: list[str], package_id: str,
                                      extras: tuple[str, ...], env) -> list[str]:
        """uv tool upgrade обновляет только то, с чем пакет ставили; недостающие
        extras добавляет uv tool install --upgrade. Без --force: программу не из
        uv с тем же именем он не перезапишет, а откажет."""
        if command[1:] != ["tool", "upgrade", package_id]:
            return command      # своя команда в config.json — выполняем её
        try:
            run = await run_process([command[0], "tool", "dir"], timeout=PACKAGE_CHECK_TIMEOUT,
                                    env=env, stderr=subprocess.DEVNULL)
            receipt = Path(run.text(), package_id, "uv-receipt.toml").read_text(encoding="utf-8")
        except (OSError, ValueError):
            return command
        requirement = uv_requirement_with_extras(receipt, package_id, extras)
        return [command[0], "tool", "install", "--upgrade", requirement] if requirement else command

    async def _try_system_upgrade(self, spec: BaseTool, state: "AppState",
                                  executable: str,
                                  timeout: float, proxy_url: str | None,
                                  manager: str = "", package_id: str = "") -> bool:
        """Попытаться обновить системную копию её штатной командой."""
        adapter = package_manager_for(manager, state.tooling.package_managers)
        command = self._manager_command(adapter.upgrade_command(package_id)) \
            if adapter is not None and package_id else []
        if not command and not manager:
            command = spec.self_update_command(state, executable)
        if not command:
            return False
        env = self._resolver.process_env()
        if proxy_url:
            env["HTTP_PROXY"] = proxy_url
            env["HTTPS_PROXY"] = proxy_url
        if manager == "uv" and spec.UV_EXTRAS:
            command = await self._uv_command_with_extras(
                command, package_id, spec.UV_EXTRAS, env)
        try:
            run = await run_process(command, timeout=timeout, env=env)
        except Exception:
            self._log.warning("System update failed for %s", spec.name, exc_info=True)
            return False
        if run.ok:
            return True
        self._log.warning("System update failed for %s (code %s, timed out %s): %s",
                          spec.name, run.returncode, run.timed_out, run.text())
        return False
