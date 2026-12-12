"""
NavigationController — переключение экранов и шапка окна.

Ответственность:
  - Показ экрана: видимость, шапка (заголовок по ключу экрана, тулбар),
    нижняя панель — одним циклом по экранам.
  - Кнопки навигации: настройки, история, папка загрузки, выход.
  - Цвета и тексты шапки при смене темы и языка.

Компоненты шапки — свои классы: быстрые переключатели (QuickToggles),
диалог «О программе» (AboutDialog); строка статуса (StatusBar) — общая нижняя
панель всех экранов: сообщение видно там, где совершено действие.
Не знает про сохранение конфига (публикует SettingsChangedEvent в шину)
и про применение темы к экранам (ThemeController).
"""

from __future__ import annotations

import base64
import os
from typing import TYPE_CHECKING, Protocol

import flet as ft

from app_logging import get_logger
from config import hex_to_flet
from controllers.i18n_target import I18nTarget
from events import DownloadPathChangedEvent, Msg, SettingsChangedEvent, StatusMessageEvent
from i18n import Locale
from paths import is_unsafe_download_dir
from screens.widgets.about_dialog import AboutDialog
from screens.widgets.quick_toggles import QuickToggles
from screens.widgets.status_bar import StatusBar

if TYPE_CHECKING:
    from config import ThemeConfig
    from controllers.app_update_controller import AppUpdateController
    from controllers.window_controller import WindowController
    from i18n import Strings
    from services import Services


class Screen(Protocol):
    """Экран для навигации."""
    layout:     ft.Control
    title_key:  str          # ключ Strings заголовка шапки
    root:       bool         # корневой: логотип и полный тулбар; иначе «назад»
    bottom_extra: ft.Control | None   # своя часть нижней панели под строкой статуса

    def on_show(self) -> None: ...


def flutter_locales(language: str) -> ft.LocaleConfiguration:
    """Язык стандартных надписей Flutter (меню полей ввода «Вырезать /
    Копировать / Вставить») — язык интерфейса (R140); английский — первым:
    запасной для языков без перевода Flutter."""
    codes = ["en", *(code for code, _name in Locale.available() if code != "en")]
    return ft.LocaleConfiguration(
        supported_locales=[ft.Locale(code) for code in codes],
        current_locale=ft.Locale(language if language in codes else "en"))


class NavigationController(I18nTarget):

    def __init__(
        self,
        page: ft.Page,
        svc: "Services",
        main_screen: Screen,
        settings_screen: Screen,
        history_screen: Screen,
        window_ctrl: "WindowController",
        app_update: "AppUpdateController",
    ) -> None:
        super().__init__()
        self._page     = page
        self._svc      = svc
        self._main     = main_screen
        self._settings = settings_screen
        self._history  = history_screen
        self._screens  = (main_screen, settings_screen, history_screen)
        self._current: Screen = main_screen
        self._log      = get_logger("app")

        # Логотип тулбара/About: в flet build ft.Image по абсолютному пути с диска
        # не отображается (flet отдаёт картинки только из assets/URL/base64).
        # Встраиваем PNG как data-URI в src — работает и в pack, и в build.
        self._icon_src = self._load_icon_src()
        self._about    = AboutDialog(page, svc.state, app_update, self._icon_src,
                                     svc.safe_update)
        self.toggles   = QuickToggles(svc.state, svc.bus, svc.safe_update)
        self.status_bar = StatusBar(svc.state, svc.bus, svc.safe_update)
        self._folder_picker = ft.FilePicker()

        s = Locale.load(svc.state.language)
        self.settings_btn = ft.IconButton(icon=ft.Icons.SETTINGS_ROUNDED,
                                          on_click=self.show_settings)
        self.history_btn  = ft.IconButton(icon=ft.Icons.HISTORY_ROUNDED,
                                          on_click=self.show_history)
        self.folder_btn   = ft.IconButton(icon=ft.Icons.FOLDER_OPEN_ROUNDED,
                                          on_click=self._open_folder_picker)
        self.exit_btn     = ft.IconButton(icon=ft.Icons.POWER_SETTINGS_NEW_ROUNDED,
                                          on_click=window_ctrl.request_exit)
        self.register_i18n(self.history_btn,  tooltip="nav_history")
        self.register_i18n(self.folder_btn,   tooltip="btn_folder")
        self.register_i18n(self.settings_btn, tooltip="appbar_settings")
        self.register_i18n(self.exit_btn,     tooltip="btn_exit")
        self.apply_language(s)

    # ── Навигация ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Первый показ: главный экран (заголовок — тот же, что после навигации)."""
        self._show(self._main)

    def show_main(self, _=None) -> None:
        # Возврат на главный — точка записи конфига (уход с настроек).
        self._svc.bus.emit(SettingsChangedEvent())
        self._show(self._main)

    def show_settings(self, _=None) -> None:
        self._show(self._settings)

    def show_history(self, _=None) -> None:
        self._show(self._history)

    def _show(self, screen: Screen) -> None:
        for other in self._screens:
            other.layout.visible = other is screen
        self._current = screen
        screen.on_show()
        self._page.appbar = self._make_appbar(screen)
        extra = screen.bottom_extra
        self._page.bottom_appbar.content = self.status_bar.container if extra is None else \
            ft.Column([self.status_bar.container, extra], spacing=4, tight=True)
        self.apply_theme(self._svc.state.theme)
        self._svc.safe_update()

    def _make_appbar(self, screen: Screen) -> ft.AppBar:
        """Корневой экран — логотип и полный тулбар; вложенный — «назад» и тема."""
        if screen.root:
            leading, leading_width = self._logo(), 44
            actions = [self.toggles.theme_btn, self.settings_btn, self.history_btn,
                       self.toggles.proxy_btn, self.toggles.clipboard_btn,
                       self.folder_btn, self.exit_btn]
        else:
            leading = ft.IconButton(icon=ft.Icons.ARROW_BACK_IOS_NEW_ROUNDED,
                                    icon_size=16, on_click=self.show_main,
                                    tooltip=Locale.load(self._svc.state.language).btn_back)
            leading_width, actions = None, [self.toggles.theme_btn]
        title = getattr(Locale.load(self._svc.state.language), screen.title_key)
        return ft.AppBar(
            title=ft.Text(title, size=18, weight=ft.FontWeight.W_600),
            bgcolor=hex_to_flet(self._svc.state.theme.appbar_color),
            leading=leading, leading_width=leading_width, actions=actions,
        )

    # ── Тема и язык шапки ─────────────────────────────────────────────────────

    def apply_theme(self, t: "ThemeConfig") -> None:
        """Иконки и заголовок шапки — по активной палитре: основной текст поверх
        шапки (палитра выбирается режимом, контраст сохраняется). Цель
        ThemeController, как и экраны."""
        fg = hex_to_flet(t.text_color)
        self.toggles.apply_theme(t)
        self.status_bar.apply_theme(t)
        for btn in (self.settings_btn, self.history_btn, self.folder_btn):
            btn.icon_color = fg
        self.exit_btn.icon_color = hex_to_flet(t.status_error_color)
        ab = self._page.appbar
        if ab is not None:
            ab.title.color = fg
            if isinstance(ab.leading, ft.IconButton):
                ab.leading.icon_color = fg
            elif isinstance(getattr(ab.leading, "content", None), ft.Icon):
                ab.leading.content.color = fg

    def rebuild_for_language(self) -> None:
        """Тексты шапки: подсказки кнопок, переключатели, заголовок экрана,
        язык стандартных надписей Flutter. Цель LanguageController, как и экраны."""
        self._page.locale_configuration = flutter_locales(self._svc.state.language)
        s = Locale.load(self._svc.state.language)
        self.apply_language(s)
        self.toggles.rebuild_for_language(s)
        self.status_bar.rebuild_for_language()
        if self._page.appbar is not None:
            self._page.appbar.title.value = getattr(s, self._current.title_key)
            self._page.appbar.leading.tooltip = (s.about_tooltip if self._current.root
                                                 else s.btn_back)

    # ── Диалоги ───────────────────────────────────────────────────────────────

    def show_notice(self, title: str, message: str) -> None:
        """Модальное сообщение, которое нельзя пропустить (строку статуса
        перетирают проверки при старте)."""
        self._page.show_dialog(ft.AlertDialog(
            modal=True,
            bgcolor=hex_to_flet(self._svc.state.theme.card_color),
            title=ft.Text(title),
            content=ft.Text(message, selectable=True, width=420),
            actions=[ft.TextButton(Locale.load(self._svc.state.language).btn_close,
                                   on_click=lambda e: self._page.pop_dialog())],
        ))

    # ── Приватное ─────────────────────────────────────────────────────────────

    def _load_icon_src(self) -> "str | None":
        """Логотип как data-URI для ft.Image(src=...). Единый источник — paths.icon."""
        try:
            b64 = base64.b64encode(self._svc.paths.icon.read_bytes()).decode("ascii")
            return "data:image/png;base64," + b64
        except OSError:
            self._log.debug("logo icon not found: %s", self._svc.paths.icon)
            return None

    def _logo(self) -> ft.Container:
        s = Locale.load(self._svc.state.language)
        img = (ft.Image(src=self._icon_src, width=28, height=28, fit="contain")
               if self._icon_src else ft.Icon(ft.Icons.DOWNLOAD_ROUNDED, size=28))
        return ft.Container(content=img, padding=ft.Padding(left=8, top=0, right=0, bottom=0),
                            on_click=self._about.open, tooltip=s.about_tooltip)

    async def _open_folder_picker(self, _) -> None:
        s: "Strings" = Locale.load(self._svc.state.language)
        path = await self._folder_picker.get_directory_path(dialog_title=s.folder_select_text)
        if not path:
            return
        if is_unsafe_download_dir(path):
            # Скачанное могло бы подменить конфиг и плагины yt-dlp (R143).
            self._svc.bus.emit(StatusMessageEvent(
                Msg.of("download_dir_profile_root", "warning", path=path)))
            return
        # Только state и шина; метку перевыводит сам MainScreen по DownloadPathChangedEvent.
        self._svc.state.download_path = str(path)
        try:
            os.makedirs(self._svc.state.download_path, exist_ok=True)
        except OSError:
            self._log.exception("Failed to create selected download directory: %s",
                                self._svc.state.download_path)
        self._svc.bus.emit(DownloadPathChangedEvent())
        self._svc.bus.emit(SettingsChangedEvent())
        self._svc.safe_update()
