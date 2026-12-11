"""
Панель инструментов: строки версий, кнопка «Проверить/Обновить», прогресс.

Только отрисовка последнего ToolsPanelState (его публикует ToolsController);
клик по кнопке — намерение на шину, без ссылки на контроллер.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import flet as ft

from config import Version, VersionError, hex_to_flet, severity_color
from events import Msg, ToolsActionRequestedEvent, ToolsPanelState
from i18n import Strings
from screens.widgets.common import section_card

if TYPE_CHECKING:
    from events import EventBus
    from state import AppState


_VERSION_ERROR_TEXT = {
    VersionError.MISSING:       "tool_status_missing",
    VersionError.CALL_ERROR:    "tool_status_call_error",
    VersionError.TIMEOUT:       "tool_status_timeout",
    VersionError.NEEDS_RUNTIME: "tool_status_needs_python",
    VersionError.REMOTE_ERROR:  "tool_status_error",
    VersionError.UNKNOWN:       "tool_status_error",
}


def _resolve_version(version: Version, s: Strings) -> str:
    """Версия инструмента → отображаемая строка. Причины отсутствия версии
    (VersionError) языконезависимы — перевод здесь, на уровне UI."""
    if isinstance(version, VersionError):
        return getattr(s, _VERSION_ERROR_TEXT[version])
    return version


class ToolsPanel:

    def __init__(self, target, state: "AppState", bus: "EventBus",
                 safe_update: Callable[[], None], s: Strings,
                 binaries: list[str]) -> None:
        """binaries — имена строк (из реестра инструментов): новый инструмент
        получает строку без правок здесь."""
        self._state       = state
        self._bus         = bus
        self._safe_update = safe_update
        self._s           = s
        self._panel       = ToolsPanelState()
        t = state.theme

        self.status_rows: dict[str, ft.Text] = {
            name: ft.Text(s.fmt("tool_dash", name=name), size=13,
                          color=hex_to_flet(t.text_muted_color), weight=ft.FontWeight.BOLD)
            for name in binaries
        }
        # progress_text НЕ регистрируется в теме: его цвет — severity сообщения
        # панели (перекрашивается при отрисовке). Строку и бар показывает
        # нижняя панель окна (NavigationController).
        self.progress_text = ft.Text(s.status_waiting, size=12,
                                     color=severity_color(t, "ok"))
        self.progress_bar = target.register_progress(ft.ProgressBar(
            value=0.0, color=hex_to_flet(t.progress_color),
            bgcolor=hex_to_flet(t.border_color), visible=False,
        ))
        self.update_btn_icon = target.register_button_texts(
            ft.Icon(ft.Icons.REFRESH_ROUNDED, color=ft.Colors.WHITE))
        self.update_btn_text = target.register_button_texts(
            ft.Text(s.btn_check, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD))
        self.update_btn = target.register_buttons(ft.Button(
            content=ft.Row([self.update_btn_icon, self.update_btn_text], tight=True, spacing=8),
            bgcolor=ft.Colors.GREEN,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8), elevation=2),
            on_click=lambda _: self._bus.emit(ToolsActionRequestedEvent()),
        ))
        self._header = target.register_i18n(target.register_headers(ft.Text(
            s.section_deps, size=14, weight=ft.FontWeight.BOLD, color=ft.Colors.CYAN_400)),
            value="section_deps")
        self._target = target

    def card(self, urls: ft.Control) -> ft.Container:
        """Карточка зависимостей: строки, кнопка, свёрнутые URL (их даёт экран)."""
        return section_card(
            self._target,
            self._header,
            ft.Column(list(self.status_rows.values()), spacing=6),
            ft.Row([self.update_btn], alignment=ft.MainAxisAlignment.END),
            urls)

    def show(self, panel: ToolsPanelState) -> None:
        self._panel = panel
        self.render()

    def apply_theme(self, t) -> None:
        # Подложка прогресс-бара (register_progress красит только .color).
        self.progress_bar.bgcolor = hex_to_flet(t.border_color)
        self.render(update=False)    # цвета строк — из новой палитры

    def rebuild_for_language(self, s: Strings) -> None:
        self._s = s
        self.render(update=False)    # подписи — из последнего состояния, а не «по умолчанию»

    def _text(self, msg: Msg) -> str:
        """Перевести сообщение панели: параметры-версии и вложенные Msg тоже."""
        params = {}
        for name, value in msg.params:
            if isinstance(value, Msg):
                value = self._text(value)
            elif isinstance(value, VersionError):
                value = _resolve_version(value, self._s)
            params[name] = value
        return self._s.fmt(msg.key, **params)

    def render(self, update: bool = True) -> None:
        """Нарисовать последнее состояние панели — кнопку, статус, прогресс,
        строки инструментов — на текущем языке и в текущей палитре."""
        st, s, t = self._panel, self._s, self._state.theme
        icon, label = {
            "check":    (ft.Icons.REFRESH_ROUNDED,       s.btn_check),
            "update":   (ft.Icons.DOWNLOAD_ROUNDED,      s.btn_update),
            "checking": (ft.Icons.REFRESH_ROUNDED,       s.btn_checking),
            "updating": (ft.Icons.HOURGLASS_TOP_ROUNDED, s.btn_updating),
        }[st.mode]
        self.update_btn.disabled   = st.busy
        self.update_btn_icon.name  = icon
        self.update_btn_text.value = label
        self.progress_bar.visible  = st.progress_visible
        self.progress_bar.value    = st.progress
        self.progress_text.value   = self._text(st.message)
        self.progress_text.color   = severity_color(t, st.message.severity)
        for name, widget in self.status_rows.items():
            row = st.row(name)
            widget.value = self._text(row.msg) if row else s.fmt("tool_dash", name=name)
            widget.color = hex_to_flet(getattr(t, row.token if row else "text_muted_color"))
        if update:
            self._safe_update()
