"""
controllers/tools_controller.py — оркестрация проверки и обновления инструментов.

Ответственность:
  - check_tools()  : запустить проверку версий по реестру инструментов
  - _update_tools(): запустить установку/обновление

Контроллер НЕ знает про конкретные инструменты (их список — в tool_registry)
и про UI (всё наружу — через EventBus).
Сравнение версий не дублируется: статус приходит готовым из движка.

Роль в слоях: это АДАПТЕР между bus-агностичным движком (ToolsManager, общается
колбэками-портом) и шиной приложения. Здесь колбэки on_local/on_remote/on_status/
on_progress/on_done транслируются в типизированные события (ToolVersionRemoteEvent,
ToolInstallStatusEvent и т.д.), на которые подписан UI. Подробнее о контракте и
конвенции по менеджерам — в docstring managers/tools_manager.py.
"""

from __future__ import annotations

from typing import Any, Callable, Literal

from app_logging import get_logger
from ui_utils import ProgressThrottle
from config import VersionState
from events import (
    ToolsCheckedEvent, ToolsActionRequestedEvent,
    ToolVersionLocalEvent, ToolVersionRemoteEvent,
    ToolButtonStateEvent,
    ToolProgressEvent, ToolProgressMessageEvent,
    ToolInstallStatusEvent,
)
from managers.tool_registry import DEFAULT_TOOLS
from services import Services


class ToolsController:

    def __init__(self, svc: Services, task_runner: Callable[..., Any]) -> None:
        """task_runner — планировщик coroutine (в app.py: page.run_task);
        нужен, чтобы запускать async-проверку из синхронного обработчика шины."""
        self._tools       = svc.tools
        self._resolver    = svc.tool_resolver
        self._state       = svc.state
        self._bus         = svc.bus
        self._task_runner = task_runner
        self._specs       = DEFAULT_TOOLS
        self._btn_mode: Literal["check", "update"] = "check"
        self._log = get_logger("tools")
        self._downloads = svc.downloads

        # Кнопка Check/Update в настройках публикует намерение — экран не
        # держит ссылку на контроллер (раньше была сеттер-инъекция).
        self._bus.on(ToolsActionRequestedEvent,
                     lambda _e: self._task_runner(self.handle_button_click))

    @property
    def btn_mode(self) -> Literal["check", "update"]:
        return self._btn_mode

    async def handle_button_click(self) -> None:
        """Роутер клика по кнопке Check/Update. Игнорирует клик пока идёт операция."""
        if self._tools.is_checking:
            return
        if self._btn_mode == "update":
            await self._update_tools()
        else:
            await self.check_tools()

    async def check_tools(self) -> None:
        """Проверить локальные и удалённые версии всех инструментов из реестра."""
        if self._tools.is_checking:
            return

        self._bus.emit(ToolButtonStateEvent("checking"))
        self._bus.emit(ToolProgressMessageEvent("checking", "ok"))

        def on_local(binary: str, local: str) -> None:
            self._bus.emit(ToolVersionLocalEvent(binary, local))

        def on_remote(binary: str, loc: str, rem: str, status: str) -> None:
            # Runtime-версии живут отдельно от конфига, ключ — имя бинарника.
            # Никакого разбора primary/secondary: структура единообразна.
            self._state.tool_versions[binary] = VersionState(
                current=loc, latest=rem, status=status
            )
            self._bus.emit(ToolVersionRemoteEvent(binary, loc, rem, status))

        try:
            await self._tools.check_all(
                self._specs, self._state, self._state.effective_proxy(),
                on_local_version=on_local,
                on_remote_done=on_remote,
            )
        except Exception as err:
            # Без этого кнопка навсегда оставалась бы в «Проверка…».
            self._log.exception("Tools check failed")
            # Выбор управляемых копий (в т.ч. только что поставленных) — в
            # состояние даже при сбое проверки: на диск его запишет flush.
            self._state.managed_overrides = self._resolver.managed_overrides
            self._btn_mode = "check"
            self._bus.emit(ToolButtonStateEvent("check"))
            self._bus.emit(ToolProgressMessageEvent(f"critical:{err}", "error"))
            return

        needs = self._tools.needs_update
        if needs:
            self._btn_mode = "update"
            self._bus.emit(ToolButtonStateEvent("update"))
            self._bus.emit(ToolProgressMessageEvent("updates", "warning"))
        else:
            self._btn_mode = "check"
            self._bus.emit(ToolButtonStateEvent("check"))
            self._bus.emit(ToolProgressMessageEvent("ok", "ok"))

        # Выбор fallback-копий переживает перезапуск (на диск его запишет
        # SettingsChangedEvent из обработчика ToolsCheckedEvent в app.py).
        self._state.managed_overrides = self._resolver.managed_overrides
        self._bus.emit(ToolsCheckedEvent(needs_update=needs))

    # ── Обновление ────────────────────────────────────────────────────────────

    async def _update_tools(self) -> None:
        # Замена бинарников под работающим yt-dlp/aria2c/ffmpeg ломала бы и
        # загрузку, и установку (файл занят) — сначала пусть закончатся.
        if self._downloads.has_running_processes():
            self._bus.emit(ToolProgressMessageEvent("busy", "warning"))
            return
        self._bus.emit(ToolButtonStateEvent("updating"))
        self._bus.emit(ToolProgressEvent(0.0, True))
        self._bus.emit(ToolProgressMessageEvent("prep", "ok"))

        had_errors_box:   list[bool] = [False]
        critical_err_box: list[str]  = [""]

        def on_status(tool_name: str, code: str, detail: str) -> None:
            self._bus.emit(ToolInstallStatusEvent(tool_name, code, detail))

        # Прогресс приходит на каждый чанк (16 КБ) — без троттлинга тысячи
        # перерисовок страницы тормозили бы весь интерфейс.
        throttle = ProgressThrottle()

        def on_progress(pct: float | None) -> None:
            if throttle.should_emit(pct):
                self._bus.emit(ToolProgressEvent(pct, True))

        def on_done(had_errors: bool, critical_err: str = "") -> None:
            had_errors_box[0]   = had_errors
            critical_err_box[0] = critical_err
            self._bus.emit(ToolProgressEvent(None, False))
            if critical_err:
                self._bus.emit(ToolProgressMessageEvent(f"critical:{critical_err}", "error"))
            elif had_errors:
                self._bus.emit(ToolProgressMessageEvent("done_errors", "error"))
            else:
                self._bus.emit(ToolProgressMessageEvent("done_ok", "ok"))
            self._btn_mode = "check"
            self._bus.emit(ToolButtonStateEvent("check"))

        await self._tools.update_all(
            self._specs, self._state, self._state.effective_proxy(),
            on_status=on_status,
            on_progress=on_progress,
            on_done=on_done,
        )

        # Перепроверка ВСЕГДА: даже при частичной ошибке поставленные инструменты
        # и выбор управляемых копий должны попасть в состояние (и на диск), иначе
        # до следующей проверки запускались бы старые системные копии.
        await self.check_tools()
        if had_errors_box[0] or critical_err_box[0]:
            # Итог установки важнее итога перепроверки — не даём его затереть.
            self._bus.emit(ToolProgressMessageEvent(
                f"critical:{critical_err_box[0]}" if critical_err_box[0] else "done_errors",
                "error"))

    # ── Утилиты ───────────────────────────────────────────────────────────────


