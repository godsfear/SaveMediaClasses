"""
managers/tool_specs.py — единая абстракция внешнего инструмента (yt-dlp, ffmpeg, …).

Идея (симметрия с providers.DownloadProvider):
  ToolsManager — это generic-движок. Он НЕ знает ни про yt-dlp, ни про ffmpeg.
  Он итерирует список ToolSpec и для каждого единообразно выполняет:
      • проверку локальной версии каждого бинарника  (probe → ToolSpec.parse_version)
      • запрос удалённой версии                       (ToolSpec.fetch_remote_version)
      • установку/обновление                          (ToolSpec.install)

Добавить новый инструмент:
  1. Реализовать ToolSpec в managers/tool_registry.py.
  2. Добавить его в DEFAULT_TOOLS.
  Больше ничего менять не нужно — он автоматически попадает в проверку версий,
  в установку, в события и в список виджетов на экране настроек.

Сравнение версий («устарело ли») живёт в ОДНОМ месте — classify_version().
Сетевой стриминг с прогрессом — в ОДНОМ месте — stream_to_file().
"""

from __future__ import annotations

import abc
import asyncio
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Optional, Protocol, runtime_checkable

from app_logging import get_logger
from config import CommandSpec, safe_int, ToolConfig, Version, VersionError
from managers.infra.archive import install_members_from_zip
from managers.infra.github import Release, latest_release

if TYPE_CHECKING:
    import httpx
    from state import AppState


# ── Sentinel-константы статусов версий (языконезависимы, не для отображения) ──
# Перевод в текст UI происходит в settings_screen._resolve_version().
# Причины отсутствия версии — config.VersionError (тип, а не строковые sentinel'ы).

# Статусы (единый словарь значений). needs_update выводится из статуса.
STATUS_OK       = "ok"
STATUS_OUTDATED = "outdated"
STATUS_MISSING  = "missing"
STATUS_ERROR    = "error"

# Статусы, при которых инструмент подлежит обновлению (если удалённая версия известна).
_INSTALLABLE_STATUSES = (STATUS_MISSING, STATUS_OUTDATED)


# ── Единственная функция сравнения версий ─────────────────────────────────────

_VERSION_NUM_RE = re.compile(r"\d+")


def _version_key(version: str) -> tuple[int, ...]:
    """Числовые компоненты: '7.1.1-full_build' → (7, 1, 1), '2025.06.30' → (2025, 6, 30)."""
    return tuple(int(n) for n in _VERSION_NUM_RE.findall(version))


def classify_version(local: Version, remote: Version) -> str:
    """Определить статус по локальной и удалённой версии. Единый источник истины.

    Сравнивается порядок числовых компонентов (недостающие = 0). Установленная
    версия новее удалённой — тоже ok: иначе «обновление» откатило бы её назад."""
    if local is VersionError.MISSING:
        return STATUS_MISSING
    if isinstance(local, VersionError) or not remote_is_known(remote):
        return STATUS_ERROR
    lk, rk = _version_key(local), _version_key(remote)
    if not lk or not rk:   # нечисловая версия — только точное совпадение
        return STATUS_OK if local == remote else STATUS_OUTDATED
    width = max(len(lk), len(rk))
    lk += (0,) * (width - len(lk))
    rk += (0,) * (width - len(rk))
    return STATUS_OK if lk >= rk else STATUS_OUTDATED


def remote_is_known(remote: Version) -> bool:
    """True если удалённую версию удалось получить (можно обновлять)."""
    return isinstance(remote, str) and bool(remote)


def status_needs_update(status: str, remote: Version,
                        local: Version = VersionError.MISSING) -> bool:
    """Подлежит ли бинарник обновлению/переустановке.

    Найденный, но не запускающийся executable эквивалентен нерабочему — при
    известной удалённой версии его нужно заменить managed-копией. Не ответивший
    вовремя (TIMEOUT) — не сломан: медленный старт не повод для переустановки.
    Отсутствующий runtime остаётся диагностической ошибкой: повторная загрузка
    бинарника его не исправит.
    """
    installable = status in _INSTALLABLE_STATUSES or local is VersionError.CALL_ERROR
    return remote_is_known(remote) and installable


@dataclass(frozen=True)
class ToolBinary:
    """
    Один исполняемый файл, предоставляемый инструментом.

    Один инструмент может давать несколько бинарников: ffmpeg-комплект
    предоставляет ffmpeg + ffprobe. Расширение (.exe) добавляет
    движок по платформе — здесь хранится базовое имя.
    """
    name:          str                         # отображаемое имя (ключ виджета): "yt-dlp", "ffmpeg"
    filename:      str                         # базовое имя файла без расширения
    version_probe: CommandSpec = field(
        default_factory=lambda: CommandSpec(args=("--version",))
    )
    is_primary:    bool = False                # версия представляет весь инструмент


# ── Контекст установки ────────────────────────────────────────────────────────

@dataclass
class InstallContext:
    """Всё, что нужно ToolSpec.install() для скачивания/распаковки."""
    client:       "httpx.AsyncClient"
    tools_dir:    str
    ext:          str                          # ".exe" на Windows, "" иначе
    download_url: str
    on_progress:  Callable[[Optional[float]], None]  # pct 0..1, или None = индетерминированно
    state:        "AppState" = None            # type: ignore[assignment]
    chunk_size:   int = 8_192


class ManualInstallRequired(Exception):
    """
    Поднимается из ToolSpec.install(), если автоматическая установка невозможна
    (например, ffmpeg вне Windows). hint — подсказка пользователю с командой.
    """
    def __init__(self, hint: str) -> None:
        super().__init__(hint)
        self.hint = hint


# ── Протокол инструмента ──────────────────────────────────────────────────────

@runtime_checkable
class ToolSpec(Protocol):
    """Контракт одного инструмента. ToolsManager работает только с этим интерфейсом."""

    name: str

    def binaries(self, state: "AppState") -> list[ToolBinary]:
        """Список бинарников инструмента (первый/помеченный is_primary — главный)."""
        ...

    def missing_runtime(self) -> bool:
        """
        True, если для запуска инструмента не хватает внешнего рантайма
        (например, generic-сборка yt-dlp требует системный Python 3). По умолчанию
        False — большинство инструментов self-contained.
        """
        ...

    def parse_version(self, binary: ToolBinary, output: str) -> str:
        """Распарсить вывод декларативной version_probe в версию. '' если не удалось."""
        ...

    def version_url(self, state: "AppState") -> str:
        """URL для запроса удалённой версии (может читать пользовательские настройки из state)."""
        ...

    def download_url(self, state: "AppState") -> str:
        """URL для скачивания при установке/обновлении."""
        ...

    def chunk_size(self, state: "AppState") -> int:
        """Размер чанка при потоковой загрузке."""
        ...

    async def fetch_remote_version(self, client: "httpx.AsyncClient", url: str) -> str:
        """
        Получить удалённую версию. Вернуть строку версии либо VersionError.UNKNOWN,
        если ответ корректен, но версии в нём нет. Сетевые ошибки — поднимать
        исключение (движок переведёт их в VersionError.REMOTE_ERROR).
        """
        ...

    async def install(self, ctx: InstallContext) -> None:
        """
        Скачать и установить инструмент. При невозможности авто-установки —
        поднять ManualInstallRequired(hint).
        """
        ...

    def self_update_command(self, state: "AppState", executable: str) -> list[str]:
        """Команда self-update из конфигурации или пустой список."""
        ...


# ── Базовый класс инструмента ─────────────────────────────────────────────────

class BaseTool(abc.ABC):
    """
    Общая база для всех инструментов (реализует ToolSpec).

    Главное, что она даёт, — СВЯЗЬ инструмента с его конфигом в одном месте
    (cfg). Раньше каждый метод каждого инструмента делал
    `state.tools.get(self.name, ToolConfig())`, местами с хардкодом строк-имён.
    Теперь lookup один — через self.cfg(state) — и типобезопасен через
    default_config(). Дефолтная конфигурация объявляется тут же: из неё
    автоматически собирается весь реестр (tool_registry.default_tools_config),
    так что добавление инструмента не требует правок в пакете config.
    """
    name: str

    @abc.abstractmethod
    def default_config(self) -> ToolConfig:
        """Дефолтная статическая конфигурация инструмента (единый источник истины)."""
        ...

    def cfg(self, state: "AppState | None") -> ToolConfig:
        """Конфиг инструмента из state; дефолт, если state или ключа нет."""
        cfg = state.tools.get(self.name) if state is not None else None
        return cfg if cfg is not None else self.default_config()

    # ── Общие геттеры (раньше дублировались в каждом инструменте) ──────────────

    def version_url(self, state: "AppState") -> str:
        return self.cfg(state).version_url

    def download_url(self, state: "AppState") -> str:
        return self.cfg(state).download_url

    def chunk_size(self, state: "AppState") -> int:
        return self.cfg(state).chunk_size

    # ── Бинарники: единообразно для всех инструментов из cfg.binaries ──────────

    def binaries(self, state: "AppState") -> list[ToolBinary]:
        """
        Список бинарников инструмента — прямое отображение cfg.binaries.
        Реализация общая: и yt-dlp (один бинарник), и ffmpeg (три) описаны
        одинаково в конфиге, поэтому переопределять в подклассах не нужно.
        """
        return [
            ToolBinary(name=name,
                       filename=bd.filename or name,
                       version_probe=bd.version_probe,
                       is_primary=bd.is_primary)
            for name, bd in self.cfg(state).binaries.items()
        ]

    def primary_binary(self, state: "AppState") -> ToolBinary:
        """Главный бинарник инструмента (по is_primary; иначе — первый)."""
        bins = self.binaries(state)
        return next((b for b in bins if b.is_primary), bins[0])

    # ── Рантайм-предусловие (по умолчанию инструмент self-contained) ───────────

    def missing_runtime(self) -> bool:
        """Переопределяется инструментом, которому нужен внешний рантайм (см. ToolSpec)."""
        return False

    def self_update_command(self, state: "AppState", executable: str) -> list[str]:
        command = self.cfg(state).self_update
        return command.render(executable) if command.args else []

    # ── Инструмент-специфика — реализуют подклассы ─────────────────────────────

    @abc.abstractmethod
    def parse_version(self, binary: ToolBinary, output: str) -> str:
        ...

    @abc.abstractmethod
    async def fetch_remote_version(self, client: "httpx.AsyncClient", url: str) -> str:
        ...

    @abc.abstractmethod
    async def install(self, ctx: InstallContext) -> None:
        ...


class GitHubReleaseTool(BaseTool):
    """Инструмент из GitHub Releases (yt-dlp, deno, aria2c).

    Версия и ссылка на ассет берутся из ОДНОГО ответа releases/latest: ответ
    кэшируется по URL, поэтому установка deno/aria2c (тот же API-URL) не
    делает второй запрос. HTTP-ошибки (лимит API, 5xx) — исключения, а не
    «версии нет» и не «ассет не найден»."""

    def __init__(self) -> None:
        self._releases: dict[str, Release] = {}

    def tag_version(self, tag: str) -> Version:
        """Тег релиза → версия ('v2.1.4' → '2.1.4')."""
        return tag.strip().lstrip("vV") or VersionError.UNKNOWN

    async def release(self, client: "httpx.AsyncClient", url: str,
                      refresh: bool = False) -> Release | None:
        cached = None if refresh else self._releases.get(url)
        if cached is not None:
            return cached
        rel = await latest_release(client, url)
        if rel is not None:          # «ответ без тега» не кэшируем — спросим снова
            self._releases[url] = rel
        return rel

    async def fetch_remote_version(self, client: "httpx.AsyncClient", url: str) -> Version:
        rel = await self.release(client, url, refresh=True)
        return self.tag_version(rel.tag) if rel else VersionError.UNKNOWN

    async def release_asset_url(self, ctx: "InstallContext",
                                match: Callable[[str], bool]) -> str:
        rel = await self.release(ctx.client, ctx.download_url)
        url = rel.find_asset_url(match) if rel else ""
        if not url:
            raise RuntimeError(f"{self.name}: release asset for this platform not found")
        return url


# ── Общие примитивы для реализаций ToolSpec ──────────────────────────────────

async def stream_to_file(
    client: "httpx.AsyncClient",
    url: str,
    dest_path: str,
    on_progress: Callable[[Optional[float]], None],
    chunk_size: int = 8_192,
) -> str:
    """
    Скачать url в dest_path потоково, отдавая прогресс 0..1 через on_progress.
    Пишет во временный .part, проверяет непустоту, атомарно заменяет.
    При ошибке удаляет временный файл и пробрасывает исключение.
    """
    temp_path = dest_path + ".part"
    try:
        if os.path.exists(temp_path):
            os.remove(temp_path)

        downloaded = 0
        async with client.stream("GET", url) as res:
            res.raise_for_status()
            total = safe_int(res.headers.get("content-length", "0"))
            with open(temp_path, "wb") as f:
                async for chunk in res.aiter_bytes(chunk_size=chunk_size):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        on_progress(min(downloaded / total, 1.0))

        if not os.path.exists(temp_path) or os.path.getsize(temp_path) == 0:
            raise RuntimeError(f"Downloaded empty file: {os.path.basename(dest_path)}")

        os.replace(temp_path, dest_path)
        return dest_path

    except Exception:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            get_logger("tools").debug("Failed to remove %s", temp_path, exc_info=True)
        raise


async def install_zip(ctx: "InstallContext", url: str, members: set[str],
                      label: str) -> list[str]:
    """Скачать zip и поставить из него members «всё или ничего»
    (infra/archive): неполный архив или сбой замены не оставляют смешанный
    комплект. Общий путь всех инструментов, поставляемых архивом."""
    zip_path = os.path.join(ctx.tools_dir, f"{label}_temp.zip")
    try:
        await stream_to_file(ctx.client, url, zip_path, ctx.on_progress, ctx.chunk_size)
        ctx.on_progress(None)   # индетерминированный — идёт распаковка
        installed = await asyncio.to_thread(
            install_members_from_zip, zip_path, ctx.tools_dir, members)
        if os.name != "nt":
            for path in installed:
                os.chmod(path, 0o755)
        return installed
    finally:
        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)
        except OSError:
            get_logger("tools").warning("Failed to remove %s", zip_path, exc_info=True)
