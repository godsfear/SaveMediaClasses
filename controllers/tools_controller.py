"""
controllers/tools_controller.py — оркестрация проверки и обновления инструментов.

Ответственность:
  - check_tools()  : запустить проверку версий по реестру инструментов
  - _update_tools(): запустить установку/обновление
  - ToolsPanelState: единственная UI-модель панели инструментов (режим кнопки,
    строка статуса, прогресс, строки бинарников). Публикуется ЦЕЛИКОМ
    (ToolsPanelStateEvent) — экран лишь рисует последнее состояние, поэтому
    смена языка или переход в настройки ничего не теряют.

Контроллер НЕ знает про конкретные инструменты (их список — в tool_registry)
и про виджеты. Это адаптер между bus-агностичным движком (ToolsManager,
колбэки-порт) и шиной приложения. Итог проверки — ToolsStatus движка: строки
версий строятся из него (колбэк лишь сообщает, что бинарник готов), из него же
заполняется RuntimeCache. Сравнение версий не дублируется.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable

from app_logging import get_logger
from config import (
    SEVERITY_TOKENS, TOOL_STATUS_TOKENS, Version, VersionError, VersionState,
)
from events import (
    Msg, ToolRow, ToolsActionRequestedEvent, ToolsCheckedEvent, ToolsPanelState,
    ToolsPanelStateEvent, ToolsRestoredEvent,
)
from managers.tool_registry import DEFAULT_TOOLS
from managers.tool_specs import remote_is_known
from services import Services
from ui_utils import ProgressThrottle

_MUTED = "text_muted_color"

# Итог установки инструмента (код ToolsManager) → (ключ текста, серьёзность).
_INSTALL_STATUS = {
    "downloading": ("tool_update_downloading", "warning"),
    "ok":          ("tool_update_ok",          "ok"),
    "manual":      ("tool_update_manual",      "warning"),
    "error":       ("tool_update_error",       "error"),
    "busy":        ("tool_update_busy",        "warning"),
    "package":     ("tool_update_via_manager", "warning"),
}


class ToolsController:

    def __init__(self, svc: Services, task_runner: Callable[..., Any]) -> None:
        """task_runner — планировщик coroutine (в app.py: page.run_task);
        нужен, чтобы запускать async-проверку из синхронного обработчика шины."""
        self._activity    = getattr(svc, "activity", None)
        self._tools       = svc.tools
        self._state       = svc.state
        self._cache       = svc.cache
        self._bus         = svc.bus
        self._downloads   = svc.downloads
        self._task_runner = task_runner
        self._specs       = DEFAULT_TOOLS
        self._log         = get_logger("tools")
        self._panel       = ToolsPanelState()
        # Операция по кнопке уже идёт — повторный клик игнорируется. Ставится
        # СИНХРОННО до первого await: двойной клик не запустит две установки.
        self._busy = False

        # Кнопка Check/Update в настройках публикует намерение — экран не
        # держит ссылку на контроллер.
        self._bus.on(ToolsActionRequestedEvent,
                     lambda _e: self._task_runner(self.handle_button_click))
        self._bus.on(ToolsRestoredEvent, self._on_restored)

    # ── Модель панели ─────────────────────────────────────────────────────────

    @property
    def panel(self) -> ToolsPanelState:
        return self._panel

    def _publish(self, **changes: Any) -> None:
        self._panel = replace(self._panel, **changes)
        self._bus.emit(ToolsPanelStateEvent(self._panel))

    def _set_row(self, binary: str, row: ToolRow) -> None:
        rows = dict(self._panel.rows)
        rows[binary] = row
        self._publish(rows=tuple(rows.items()))

    @staticmethod
    def _version_row(binary: str, v: VersionState) -> ToolRow:
        """Строка бинарника из его VersionState (итог проверки или кэш)."""
        return ToolRow(Msg.of("tool_versions", name=binary, loc=v.current, rem=v.latest),
                       TOOL_STATUS_TOKENS.get(v.status, _MUTED))

    def _binaries_of(self, tool_name: str) -> list[str]:
        spec = next((s for s in self._specs if s.name == tool_name), None)
        return [b.name for b in spec.binaries(self._state)] if spec else [tool_name]

    def _idle(self, needs_update: bool, message: Msg) -> None:
        self._publish(mode="update" if needs_update else "check", message=message,
                      progress=None, progress_visible=False)

    def _on_restored(self, e: ToolsRestoredEvent) -> None:
        """Версии из прошлой проверки (до следующей автопроверки)."""
        rows = {name: self._version_row(name, v) for name, v in e.versions.items()}
        message = (Msg.of("status_has_updates", "warning", mins=e.mins_until_check)
                   if e.needs_update else
                   Msg.of("status_all_ok", "ok", mins=e.mins_until_check))
        self._panel = replace(self._panel, rows=tuple(rows.items()))
        self._idle(e.needs_update, message)

    # ── Кнопка ────────────────────────────────────────────────────────────────

    async def handle_button_click(self) -> None:
        """Роутер клика по кнопке Check/Update. Игнорирует клик пока идёт операция."""
        if self._busy or self._tools.is_checking:
            return
        self._busy = True
        try:
            if self._panel.mode == "update":
                # «Обновить» после перезапуска (режим восстановлен из прошлой
                # проверки): у движка ещё нет результатов — сначала проверка.
                if not self._tools.has_results:
                    await self.check_tools()
                if self._panel.mode == "update":
                    await self._update_tools()
            else:
                await self.check_tools()
        finally:
            self._busy = False

    # ── Проверка ──────────────────────────────────────────────────────────────

    async def check_tools(self) -> None:
        """Проверить локальные и удалённые версии всех инструментов из реестра."""
        if self._tools.is_checking:
            return
        self._publish(mode="checking", message=Msg.of("status_checking", "ok"))

        def on_local(binary: str, local: Version) -> None:
            self._set_row(binary, ToolRow(Msg.of("tool_querying", name=binary, loc=local), _MUTED))

        def on_remote(binary: str) -> None:
            self._set_row(binary, self._version_row(binary, self._tools.status.versions[binary]))

        try:
            await self._tools.check_all(
                self._specs, self._state, self._state.effective_proxy(),
                on_local_version=on_local,
                on_remote_done=on_remote,
            )
        except Exception as err:
            # Без этого кнопка навсегда оставалась бы в «Проверка…».
            self._log.exception("Tools check failed")
            # Проверенное до сбоя и выбор управляемых копий (в т.ч. только что
            # поставленных) — в кэш и при сбое: на диск его запишет flush.
            self._cache.tool_versions.update(self._tools.status.versions)
            self._cache.managed_overrides = self._tools.managed_overrides
            self._idle(False, Msg.of("status_critical", "error", err=str(err)))
            return

        needs = self._tools.needs_update
        # Удалённую версию не получить (нет сети, лимит GitHub API) — «всё
        # актуально» было бы неправдой: сказать, что проверить не удалось.
        # UNKNOWN (ответ без версии) — не временный сбой: повторять проверку
        # при каждом запуске незачем.
        unchecked = tuple(sorted(tool for tool, remote in self._tools.status.remote.items()
                                 if remote is VersionError.REMOTE_ERROR))
        if unchecked:
            message = (Msg.of("err_proxy_unreachable", "warning")
                       if self._tools.status.proxy_failed else
                       Msg.of("status_tools_unchecked", "warning", names=", ".join(unchecked)))
        else:
            message = (Msg.of("status_updates", "warning") if needs
                       else Msg.of("status_ok", "ok"))
        self._idle(needs, message)
        # Кэш = итог проверки целиком (бинарники, которых больше нет, уходят);
        # непроверенные сохраняют известную раньше удалённую версию. На диск
        # его запишет SettingsChangedEvent из обработчика в app.py.
        known = self._cache.tool_versions
        self._cache.tool_versions = {
            name: (replace(vs, latest=known[name].latest)
                   if vs.latest is VersionError.REMOTE_ERROR and name in known
                   and remote_is_known(known[name].latest) else vs)
            for name, vs in self._tools.status.versions.items()}
        self._cache.managed_overrides = self._tools.managed_overrides
        self._bus.emit(ToolsCheckedEvent(needs_update=needs, unchecked=unchecked,
                                         proxy_failed=self._tools.status.proxy_failed))

    # ── Обновление ────────────────────────────────────────────────────────────

    async def _update_tools(self) -> None:
        # Замена бинарников под работающим yt-dlp/aria2c/ffmpeg ломала бы и
        # загрузку, и установку (файл занят) — сначала пусть закончатся.
        if self._downloads.has_running_processes():
            self._publish(message=Msg.of("update_busy", "warning"))
            return
        if self._activity is not None and self._activity.app_installing:
            # Установщик SaveMedia вот-вот закроет приложение вместе с winget.
            self._publish(message=Msg.of("err_app_installing", "warning"))
            return
        self._publish(mode="updating", message=Msg.of("status_prep", "ok"),
                      progress=0.0, progress_visible=True)

        result: dict[str, Any] = {"had_errors": False, "critical": "", "postponed": False,
                                  "via_manager": None}

        def on_status(tool_name: str, code: str, detail: str) -> None:
            result["postponed"] = result["postponed"] or code == "busy"
            if code == "package":
                result["via_manager"] = (tool_name, detail)
            key, severity = _INSTALL_STATUS.get(code, _INSTALL_STATUS["error"])
            status = Msg.of(key, severity, hint=detail, detail=detail)
            # Статус — у каждого бинарника инструмента (ffmpeg и ffprobe ставятся
            # одним архивом), а не только у главного.
            for binary in self._binaries_of(tool_name):
                self._set_row(binary, ToolRow(Msg.of("tool_name_status", name=binary,
                                                     status=status), SEVERITY_TOKENS[severity]))

        # Прогресс приходит на каждый чанк (16 КБ) — без троттлинга тысячи
        # перерисовок страницы тормозили бы весь интерфейс.
        throttle = ProgressThrottle()

        def on_progress(pct: float | None) -> None:
            if throttle.should_emit(pct):
                self._publish(progress=pct, progress_visible=True)

        def on_done(had_errors: bool, critical_err: str = "") -> None:
            result["had_errors"], result["critical"] = had_errors, critical_err

        if self._activity is not None:
            self._activity.tools_updating = True
        try:
            await self._tools.update_all(
                self._specs, self._state, self._state.effective_proxy(),
                on_status=on_status,
                on_progress=on_progress,
                on_done=on_done,
                busy=self._downloads.has_running_processes,
            )
        finally:
            if self._activity is not None:
                self._activity.tools_updating = False

        # Перепроверка ВСЕГДА: даже при частичной ошибке поставленные инструменты
        # и выбор управляемых копий должны попасть в состояние (и на диск), иначе
        # до следующей проверки запускались бы старые системные копии.
        await self.check_tools()
        if result["critical"]:
            # Итог установки важнее итога перепроверки — не даём его затереть.
            self._publish(message=Msg.of("status_critical", "error", err=result["critical"]))
        elif result["had_errors"]:
            self._publish(message=Msg.of("err_proxy_unreachable"
                                         if self._tools.status.proxy_failed
                                         else "status_done_errors", "error"))
        elif result["postponed"]:
            # Часть инструментов не заменена: начались загрузки.
            self._publish(message=Msg.of("update_busy", "warning"))
        elif result["via_manager"]:
            # Перепроверка перерисовала строки — подсказка «обновите через
            # winget» остаётся итогом, а не «готово».
            tool, manager = result["via_manager"]
            self._publish(message=Msg.of(
                "tool_name_status", "warning", name=tool,
                status=Msg.of("tool_update_via_manager", "warning", hint=manager)))
        else:
            self._publish(message=Msg.of("status_done_ok", "ok"))
