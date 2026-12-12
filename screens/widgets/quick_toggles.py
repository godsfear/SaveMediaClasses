"""Быстрые переключатели в шапке окна: тема, прокси, слежение за буфером."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import flet as ft

from config import hex_to_flet, severity_color
from controllers.i18n_target import I18nTarget
from controllers.theme_controller import set_theme_mode
from events import SettingsChangedEvent, StatusMessageEvent
from i18n import Locale

if TYPE_CHECKING:
    from config import ThemeConfig
    from events import EventBus
    from i18n import Strings
    from state import AppState


class QuickToggles(I18nTarget):
    """Три кнопки-переключателя. Пишут в state и шину (SettingsChangedEvent —
    запись на диск); режим темы — тем же set_theme_mode, что редактор тем.
    Вид кнопок — по state: apply_theme() и rebuild_for_language()."""

    def __init__(self, state: "AppState", bus: "EventBus",
                 safe_update: Callable[[], None]) -> None:
        super().__init__()
        self._state       = state
        self._bus         = bus
        self._safe_update = safe_update
        s = Locale.load(state.language)
        self.theme_btn     = ft.IconButton(tooltip=s.theme_mode_tooltip,
                                           on_click=self._toggle_theme)
        self.proxy_btn     = ft.IconButton(on_click=self._toggle_proxy)
        self.clipboard_btn = ft.IconButton(on_click=self._toggle_clipboard)
        self.register_i18n(self.theme_btn, tooltip="theme_mode_tooltip")
        self.apply_theme(state.theme)

    # ── Вид ───────────────────────────────────────────────────────────────────

    def apply_theme(self, t: "ThemeConfig") -> None:
        """Иконки и цвета по state; fg — основной текст палитры (поверх шапки)."""
        s, st = Locale.load(self._state.language), self._state
        fg, on = hex_to_flet(t.text_color), severity_color(t, "ok")
        # Переключатель темы показывает целевой режим.
        self.theme_btn.icon = (ft.Icons.LIGHT_MODE_ROUNDED if st.theme_mode == "dark"
                               else ft.Icons.DARK_MODE_ROUNDED)
        self.theme_btn.icon_color = fg
        self.proxy_btn.icon       = ft.Icons.SHIELD_ROUNDED if st.proxy_enabled \
            else ft.Icons.SHIELD_OUTLINED
        self.proxy_btn.icon_color = on if st.proxy_enabled else fg
        self.proxy_btn.tooltip    = s.proxy_on if st.proxy_enabled else s.proxy_off
        self.clipboard_btn.icon   = ft.Icons.CONTENT_PASTE_ROUNDED if st.clipboard_watch \
            else ft.Icons.CONTENT_PASTE_OFF_ROUNDED
        self.clipboard_btn.icon_color = on if st.clipboard_watch else fg
        self.clipboard_btn.tooltip = s.clipboard_on if st.clipboard_watch else s.clipboard_off

    def rebuild_for_language(self, s: "Strings") -> None:
        self.apply_language(s)
        self.apply_theme(self._state.theme)     # подсказки прокси/буфера зависят от state

    # ── Переключатели ─────────────────────────────────────────────────────────

    def _toggle_theme(self, _=None) -> None:
        # Перекраску (и этих кнопок) делает подписчик ThemeChangedEvent.
        set_theme_mode(self._state, self._bus,
                       "light" if self._state.theme_mode == "dark" else "dark")
        self._safe_update()

    def _toggle_proxy(self, _=None) -> None:
        st = self._state
        if not st.proxy_enabled and not st.proxy_address:
            # Без адреса «включённый» прокси ничего бы не проксировал — трафик
            # шёл бы напрямую при индикаторе «ВКЛ».
            self._bus.emit(StatusMessageEvent(Locale.load(st.language).proxy_required,
                                              "warning"))
            return
        st.proxy_enabled = not st.proxy_enabled
        self._changed()

    def _toggle_clipboard(self, _=None) -> None:
        # Сам опрос ведёт ClipboardController, перечитывая флаг на каждом цикле.
        self._state.clipboard_watch = not self._state.clipboard_watch
        self._changed()

    def _changed(self) -> None:
        self.apply_theme(self._state.theme)
        self._bus.emit(SettingsChangedEvent())
        self._safe_update()
