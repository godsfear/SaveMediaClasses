"""Навигация и панель инструментов окна: переключение экранов, заголовки,
быстрые переключатели, выбор папки, строка статуса, About.

Характеризация перед разбором NavigationController (план 2, шаг 6.0) и
его компоненты после разбора (6.1): экраны и сервисы настоящие (Services на
пустой папке), страница — заглушка."""

import asyncio
from types import SimpleNamespace

import flet as ft
import pytest

from config import severity_color
from controllers import NavigationController, ThemeController
from controllers.app_update_controller import AppUpdateController, AppUpdateState
from events import Msg
from controllers.language_controller import LanguageController
from events import (
    DownloadPathChangedEvent, LanguageChangedEvent, SettingsChangedEvent, StatusMessageEvent,
    ThemeChangedEvent,
)
from i18n import Locale
from paths import AppPaths
from screens.history_screen import HistoryScreen
from screens.main_screen import MainScreen
from screens.settings import SettingsScreen
from services import Services


class FakePage(SimpleNamespace):
    def __init__(self):
        super().__init__(appbar=None, bottom_appbar=SimpleNamespace(content=None),
                         dialogs=[], theme_mode=None, theme=None, bgcolor=None)

    def update(self):
        pass

    def run_task(self, fn, *args):
        pass

    def show_dialog(self, dialog):
        self.dialogs.append(dialog)

    def pop_dialog(self):
        if self.dialogs:
            self.dialogs.pop()


@pytest.fixture
def ui(tmp_path):
    svc = Services.create(AppPaths(app_dir=tmp_path), safe_update=lambda: None,
                          task_runner=lambda *a, **k: None)
    svc.state.language = "en"
    page = FakePage()
    main = MainScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                      safe_update=svc.safe_update, log_file=str(svc.paths.log_file))
    settings = SettingsScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                              history=svc.history, safe_update=svc.safe_update,
                              tool_binaries=["yt-dlp"])
    history = HistoryScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                            history=svc.history, safe_update=svc.safe_update)
    update = AppUpdateController(svc.state, svc.paths, svc.bus, svc.downloads,
                                 exit_app=lambda: None)
    nav = NavigationController(page, svc, main_screen=main, settings_screen=settings,
                               history_screen=history,
                               window_ctrl=SimpleNamespace(request_exit=lambda e: None),
                               app_update=update)
    # Как в app.py: тему и язык раздают списком целей.
    parts = [main, settings, history, nav]
    ThemeController(page, svc, targets=parts)
    LanguageController(svc, targets=parts)
    nav.start()
    events = []
    for kind in (SettingsChangedEvent, ThemeChangedEvent, StatusMessageEvent,
                 DownloadPathChangedEvent):
        svc.bus.on(kind, events.append)
    return SimpleNamespace(svc=svc, page=page, nav=nav, main=main, settings=settings,
                           history=history, update=update, events=events)


def _visible(ui):
    return [name for name in ("main", "settings", "history")
            if getattr(ui, name).layout.visible]


def test_screens_switch_with_title_and_bottom_bar(ui):
    en = Locale.load("en")

    ui.nav.show_settings()
    assert _visible(ui) == ["settings"]
    assert ui.page.appbar.title.value == en.appbar_settings
    assert ui.settings.bottom_extra in ui.page.bottom_appbar.content.controls
    assert ui.nav.status_bar.container in ui.page.bottom_appbar.content.controls

    ui.nav.show_history()
    assert _visible(ui) == ["history"]
    assert ui.page.appbar.title.value == en.appbar_history

    ui.events.clear()
    ui.nav.show_main()
    assert _visible(ui) == ["main"]
    assert ui.page.appbar.title.value == en.appbar_main
    assert ui.page.bottom_appbar.content is ui.nav.status_bar.container
    # Уход с настроек — момент записи конфига.
    assert any(isinstance(e, SettingsChangedEvent) for e in ui.events)


def test_start_title_is_the_same_as_after_navigation(ui):
    """Один источник заголовка: раньше на старте был «SaveMedia [GUI]»."""
    started = ui.page.appbar.title.value
    ui.nav.show_settings()
    ui.nav.show_main()
    assert started == ui.page.appbar.title.value == Locale.load("en").appbar_main


def test_root_screen_has_full_toolbar_nested_has_back_and_theme(ui):
    ui.nav.show_main()
    assert ui.nav.exit_btn in ui.page.appbar.actions
    ui.nav.show_settings()
    assert ui.page.appbar.actions == [ui.nav.toggles.theme_btn]
    ui.page.appbar.leading.on_click(None)          # «назад»
    assert _visible(ui) == ["main"]


def test_language_change_retitles_current_screen_and_toggles(ui):
    ui.nav.show_history()
    ui.svc.state.language = "ru"
    ui.svc.bus.emit(LanguageChangedEvent())
    ru = Locale.load("ru")
    assert ui.page.appbar.title.value == ru.appbar_history
    assert ui.nav.toggles.proxy_btn.tooltip == ru.proxy_off
    assert ui.nav.toggles.clipboard_btn.tooltip == ru.clipboard_off
    assert ui.nav.exit_btn.tooltip == ru.btn_exit


def test_theme_toggle_switches_mode_and_persists(ui):
    ui.nav.show_main()
    before = ui.nav.toggles.theme_btn.icon
    ui.nav.toggles.theme_btn.on_click(None)
    assert ui.svc.state.theme_mode == "light"
    assert ui.nav.toggles.theme_btn.icon != before
    kinds = [type(e) for e in ui.events]
    assert ThemeChangedEvent in kinds and SettingsChangedEvent in kinds


def test_proxy_toggle_without_address_warns_and_stays_off(ui):
    ui.svc.state.proxy_address = ""
    ui.nav.toggles.proxy_btn.on_click(None)
    assert ui.svc.state.proxy_enabled is False
    [status] = [e for e in ui.events if isinstance(e, StatusMessageEvent)]
    assert (status.msg.key, status.msg.severity) == ("proxy_required", "warning")


def test_proxy_and_clipboard_toggles_write_state(ui):
    en = Locale.load("en")
    ui.svc.state.proxy_address = "http://10.0.0.1:3128"
    ui.nav.toggles.proxy_btn.on_click(None)
    assert ui.svc.state.proxy_enabled is True
    assert ui.nav.toggles.proxy_btn.tooltip == en.proxy_on

    watch = ui.svc.state.clipboard_watch
    ui.nav.toggles.clipboard_btn.on_click(None)
    assert ui.svc.state.clipboard_watch is (not watch)
    assert sum(isinstance(e, SettingsChangedEvent) for e in ui.events) == 2


def test_folder_picker_sets_download_path(ui, tmp_path):
    target = tmp_path / "videos" / "new"

    async def pick(dialog_title):
        return str(target)

    ui.nav._folder_picker = SimpleNamespace(get_directory_path=pick)
    asyncio.run(ui.nav.folder_btn.on_click(None))
    assert ui.svc.state.download_path == str(target)
    assert target.is_dir()
    kinds = [type(e) for e in ui.events]
    assert DownloadPathChangedEvent in kinds and SettingsChangedEvent in kinds


def test_status_bar_shows_message_and_recolors_with_theme(ui):
    ui.svc.bus.emit(StatusMessageEvent(Msg.of("clipboard_added", "warning")))
    text = ui.nav.status_bar.text
    assert text.value == Locale.load("en").clipboard_added
    assert text.color == severity_color(ui.svc.state.theme, "warning")
    ui.svc.state.theme_mode = "light"
    ui.svc.bus.emit(ThemeChangedEvent())
    assert text.color == severity_color(ui.svc.state.theme, "warning")


def test_about_dialog_renders_update_state(ui):
    ui.nav.show_main()
    ui.page.appbar.leading.on_click(None)          # логотип открывает About
    [dialog] = ui.page.dialogs
    assert isinstance(dialog, ft.AlertDialog)
    ui.update.on_change(AppUpdateState(action="open_page", version="9.9.9",
                                       page_url="https://page"))
    buttons = [c for c in dialog.content.controls[-2].controls if isinstance(c, ft.TextButton)]
    assert buttons and "9.9.9" in buttons[0].content


@pytest.mark.parametrize("close", ["ok", "dismiss"])
def test_about_dialog_unsubscribes_when_closed(ui, close):
    """Закрытый About больше не получает состояния обновления (раньше
    on_change оставался и перерисовывал невидимый диалог)."""
    ui.nav.show_main()
    ui.page.appbar.leading.on_click(None)
    [dialog] = ui.page.dialogs
    assert ui.update.on_change is not None
    if close == "ok":
        dialog.actions[0].on_click(None)
    else:
        dialog.on_dismiss(None)
    assert ui.update.on_change is None


def test_theme_and_language_reach_every_part_once(ui, monkeypatch):
    """Тема и язык раздаются списком целей (6.2): каждая часть — ровно один
    раз за событие, включая шапку (раньше её перекрашивали дважды)."""
    calls = []
    for name in ("main", "settings", "history", "nav"):
        part = getattr(ui, name)
        monkeypatch.setattr(part, "apply_theme",
                            lambda t, n=name: calls.append(("theme", n)))
        monkeypatch.setattr(part, "rebuild_for_language",
                            lambda n=name: calls.append(("lang", n)))
    ui.nav.toggles.theme_btn.on_click(None)
    ui.svc.bus.emit(LanguageChangedEvent())
    assert sorted(calls) == sorted([(kind, n) for kind in ("theme", "lang")
                                    for n in ("main", "settings", "history", "nav")])


def test_closing_one_about_dialog_keeps_the_other_subscribed(ui):
    ui.nav.show_main()
    ui.page.appbar.leading.on_click(None)
    ui.page.appbar.leading.on_click(None)
    first, second = ui.page.dialogs
    first.on_dismiss(None)                       # закрыли старый
    ui.update.on_change(AppUpdateState(action="open_page", version="9.9.9",
                                       page_url="https://page"))
    button = second.content.controls[-2].controls[0]
    assert "9.9.9" in button.content            # открытый продолжает обновляться


# ── Единый канал сообщений (план 3, шаг 8.1) ─────────────────────────────────

def test_message_from_the_history_screen_is_visible_there(ui):
    """Отказ «Раздать» на экране истории виден в его же нижней панели (раньше
    строка статуса была только на главном экране)."""
    ui.nav.show_history()
    ui.svc.bus.emit(StatusMessageEvent(Msg.of("seed_content_missing", "warning")))
    shown = ui.page.bottom_appbar.content
    assert shown is ui.nav.status_bar.container
    assert ui.nav.status_bar.text.value == Locale.load("en").seed_content_missing


def test_shown_message_is_translated_on_language_change(ui):
    ui.svc.bus.emit(StatusMessageEvent(Msg.of("clipboard_added")))
    ui.svc.state.language = "ru"
    ui.svc.bus.emit(LanguageChangedEvent())
    assert ui.nav.status_bar.text.value == Locale.load("ru").clipboard_added


def test_back_button_and_notice_button_say_what_they_do(ui):
    """«Назад» с подсказкой (и на новом языке); кнопка уведомления —
    «Закрыть», а не «OK» (план 3, шаг 8.9)."""
    from i18n import Locale
    ui.nav.show_settings()
    assert ui.page.appbar.leading.tooltip == Locale.load("en").btn_back
    ui.svc.state.language = "ru"
    ui.svc.bus.emit(LanguageChangedEvent())
    s = Locale.load("ru")
    assert ui.page.appbar.leading.tooltip == s.btn_back
    ui.nav.show_notice("T", "M")
    assert ui.page.dialogs[-1].actions[0].content == s.btn_close


def test_profile_root_is_refused_as_download_folder(ui, monkeypatch, tmp_path):
    """R143: корень профиля папкой загрузки — торрент мог бы положить туда
    .config\\yt-dlp.conf или yt-dlp-plugins, и yt-dlp их исполнил бы. Отказ
    с сообщением, прежняя папка остаётся (план 6, шаг 15.4)."""
    home = tmp_path / "Users" / "me"
    home.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    before = ui.svc.state.download_path

    async def pick(dialog_title):
        return str(home) + "\\"

    ui.nav._folder_picker = SimpleNamespace(get_directory_path=pick)
    asyncio.run(ui.nav.folder_btn.on_click(None))
    assert ui.svc.state.download_path == before
    [status] = [e for e in ui.events if isinstance(e, StatusMessageEvent)]
    assert status.msg.key == "download_dir_profile_root"
    assert Locale.load("ru").fmt("download_dir_profile_root", path=home)
