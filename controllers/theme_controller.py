"""
ThemeController — применение темы ко всем экранам приложения.

Ответственность:
  - Хранить ссылки на все части интерфейса, реализующие apply_theme()
    (экраны, шапка окна).
  - По ThemeChangedEvent читать ThemeConfig из AppState и раздавать его им.
  - Выставлять page.theme_mode и seed Material-палитры (от accent_color).
  - Обновлять цвета AppBar/BottomAppBar, если они уже созданы.

Не знает про навигацию, сохранение или язык.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

import flet as ft

from app_logging import get_logger
from config import hex_to_flet
from events import SettingsChangedEvent, ThemeChangedEvent

if TYPE_CHECKING:
    from config import ThemeConfig
    from events import EventBus
    from services import Services
    from state import AppState


def set_theme_mode(state: "AppState", bus: "EventBus", mode: str) -> bool:
    """Сменить режим темы — единый путь для редактора тем и переключателя в
    шапке: перекраску делает подписчик ThemeChangedEvent, запись на диск —
    SettingsChangedEvent. False — режим уже такой."""
    if state.theme_mode == mode:
        return False
    state.theme_mode = mode
    bus.emit(ThemeChangedEvent())
    bus.emit(SettingsChangedEvent())
    return True


class Themeable(Protocol):
    """Контракт экрана, который умеет применять тему."""
    def apply_theme(self, t: "ThemeConfig") -> None: ...


_log = get_logger("app")


class ThemeController:

    def __init__(
        self,
        page: ft.Page,
        svc: "Services",
        targets: list[Themeable],
    ) -> None:
        """
        targets — части интерфейса в порядке применения темы.
                  Новая часть = просто добавить в список при вызове.
        """
        self._page    = page
        self._svc     = svc
        self._targets = targets
        svc.bus.on(ThemeChangedEvent, lambda e: self._on_changed())

    def _on_changed(self) -> None:
        self.apply()
        self._svc.safe_update()

    # ── Публичный API ─────────────────────────────────────────────────────────

    def apply(self) -> None:
        """Применить текущую тему из state ко всем экранам, странице и барам."""
        t = self._svc.state.theme
        self._page.theme_mode = (
            ft.ThemeMode.LIGHT if self._svc.state.theme_mode == "light"
            else ft.ThemeMode.DARK
        )
        # Seed Material-палитры Flet: от него зависят элементы вне токенов темы
        # (меню дропдаунов, шевроны ExpansionTile, TextButton в диалогах).
        self._page.theme = ft.Theme(color_scheme_seed=hex_to_flet(t.accent_color))
        self._page.bgcolor = hex_to_flet(t.bg_color)
        for target in self._targets:
            try:
                target.apply_theme(t)
            except Exception:       # сбой одной части — не повод оставить другие без темы
                _log.exception("Theme not applied to %s", type(target).__name__)
        self._update_bars(t)

    # ── Приватное ─────────────────────────────────────────────────────────────

    def _update_bars(self, t: "ThemeConfig") -> None:
        if self._page.appbar:
            self._page.appbar.bgcolor = hex_to_flet(t.appbar_color)
        if self._page.bottom_appbar:
            self._page.bottom_appbar.bgcolor = hex_to_flet(t.bottom_bar_color)
