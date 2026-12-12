"""
SettingsScreen — композиция разделов настроек.

Сам экран — регистратор виджетов (ThemeTarget + I18nTarget) и раскладка;
логика разделов — в GeneralSettings, ToolsPanel и ThemeEditor.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import flet as ft

from controllers.i18n_target import I18nTarget
from controllers.theme_target import ThemeTarget
from events import AppClosingEvent, ToolsPanelStateEvent
from i18n import Locale
from screens.settings.general_section import GeneralSettings
from screens.settings.theme_editor import ThemeEditor
from screens.settings.tools_panel import ToolsPanel

if TYPE_CHECKING:
    from events import EventBus
    from managers.download_orchestrator import DownloadOrchestrator
    from managers.history_service import HistoryService
    from state import AppState


class SettingsScreen(ThemeTarget, I18nTarget):
    title_key = "appbar_settings"
    root      = False

    def __init__(self, page: ft.Page, *, state: "AppState", bus: "EventBus",
                 downloads: "DownloadOrchestrator", history: "HistoryService",
                 safe_update: Callable[[], None], tool_binaries: list[str]) -> None:
        super().__init__()
        self._state = state
        self._s = Locale.load(state.language)

        self.general = GeneralSettings(self, page, state, bus, downloads, history,
                                       safe_update, self._s)
        self.tools = ToolsPanel(self, state, bus, safe_update, self._s, tool_binaries)
        self.theme_editor = ThemeEditor(self, page, state, bus, safe_update, self._s)
        # Строку прогресса и бар инструментов показывает нижняя панель окна
        # (под общей строкой статуса).
        self.bottom_extra = ft.Container(
            content=ft.Column([self.tools.progress_text, self.tools.progress_bar],
                              spacing=4, tight=True),
            padding=ft.Padding(left=10, right=10),
        )

        g = self.general
        self.layout = ft.Column([
            g.card_net,
            g.card_downloaders,
            self.tools.card(g.deps_urls),
            g.card_history,
            self.theme_editor.sets_card,
            self.theme_editor.theme_card,
            g.card_appearance,
        ], visible=False, scroll=ft.ScrollMode.AUTO, expand=True, spacing=15,
           horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

        self._unsubs = [
            bus.on(ToolsPanelStateEvent, lambda e: self.tools.show(e.state)),
            bus.on(AppClosingEvent,      lambda e: self.dispose()),
            self.general._unsubscribe_proxy,
        ]

    def dispose(self) -> None:
        """Отписаться от шины при уничтожении экрана."""
        for unsub in self._unsubs:
            unsub()

    def on_show(self) -> None:
        """Экран показан (навигация): поле прокси — по state."""
        self.general.sync_proxy_field()

    def sync_from_state(self) -> None:
        self.general.sync_from_state()

    def apply_theme(self, t) -> None:
        super().apply_theme(t)
        self.tools.apply_theme(t)
        self.theme_editor.apply_theme(t)

    def rebuild_for_language(self) -> None:
        """Статичные тексты — по регистрации (apply_language), разделы
        обновляют динамику. Отрисовку завершает общий safe_update() LanguageController."""
        self._s = Locale.load(self._state.language)
        self.apply_language(self._s)
        self.general.rebuild_for_language(self._s)
        self.theme_editor.rebuild_for_language(self._s)
        self.tools.rebuild_for_language(self._s)
