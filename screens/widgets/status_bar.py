"""Строка статуса главного экрана (нижняя панель окна)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import flet as ft

from config import severity_color
from events import StatusMessageEvent

if TYPE_CHECKING:
    from config import ThemeConfig
    from events import EventBus
    from state import AppState


class StatusBar:
    """Последнее StatusMessageEvent в цвет его серьёзности. Серьёзность
    запоминается: при смене темы текст перекрашивается из новой палитры."""

    def __init__(self, state: "AppState", bus: "EventBus",
                 safe_update: Callable[[], None]) -> None:
        self._state       = state
        self._safe_update = safe_update
        self._severity    = "ok"
        self.text = ft.Text("", size=12, color=severity_color(state.theme, "ok"))
        self.container = ft.Container(content=self.text, padding=ft.Padding(left=10, right=10))
        self.unsubscribe = bus.on(StatusMessageEvent, self._on_message)

    def _on_message(self, e: StatusMessageEvent) -> None:
        self._severity   = e.severity
        self.text.value  = e.message
        self.text.color  = severity_color(self._state.theme, e.severity)
        self._safe_update()

    def apply_theme(self, t: "ThemeConfig") -> None:
        self.text.color = severity_color(t, self._severity)
