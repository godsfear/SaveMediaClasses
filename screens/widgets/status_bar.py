"""Строка статуса окна (нижняя панель, все экраны)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import flet as ft

from config import severity_color
from events import StatusMessageEvent
from i18n import Locale
from screens.messages import msg_text

if TYPE_CHECKING:
    from config import ThemeConfig
    from events import EventBus, Msg
    from state import AppState


class StatusBar:
    """Последнее StatusMessageEvent: текст — перевод Msg на текущий язык,
    цвет — из серьёзности. Сообщение запоминается: смена языка и темы
    перерисовывают уже показанное."""

    def __init__(self, state: "AppState", bus: "EventBus",
                 safe_update: Callable[[], None]) -> None:
        self._state       = state
        self._safe_update = safe_update
        self._msg: "Msg | None" = None
        self.text = ft.Text("", size=12, color=severity_color(state.theme, "ok"))
        self.container = ft.Container(content=self.text, padding=ft.Padding(left=10, right=10))
        self.unsubscribe = bus.on(StatusMessageEvent, self._on_message)

    def _on_message(self, e: StatusMessageEvent) -> None:
        self._msg = e.msg
        self._render()
        self._safe_update()

    def _render(self) -> None:
        if self._msg is None:
            return
        self.text.value = msg_text(self._msg, Locale.load(self._state.language))
        self.text.color = severity_color(self._state.theme, self._msg.severity)

    def apply_theme(self, t: "ThemeConfig") -> None:
        if self._msg is not None:
            self.text.color = severity_color(t, self._msg.severity)

    def rebuild_for_language(self) -> None:
        self._render()
