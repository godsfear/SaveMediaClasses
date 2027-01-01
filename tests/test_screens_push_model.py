"""Push-модель настроек: правка поля видна в state сразу, без «точек коммита».

Экраны строятся по-настоящему (Services на пустой папке), страница — заглушка:
так проверяется проводка обработчиков, а не только помощник bind_field."""

from types import SimpleNamespace

import pytest

from events import (
    DownloadCancelledEvent, DownloadCompletedEvent, DownloadPausedEvent,
    DownloadResumedEvent, SettingsChangedEvent,
)
from managers.providers import YtDlpOptions
from paths import AppPaths
from screens.main_screen import MainScreen
from screens.settings import SettingsScreen
from services import Services


@pytest.fixture
def svc(tmp_path):
    return Services.create(AppPaths(app_dir=tmp_path), safe_update=lambda: None,
                           task_runner=lambda *a, **k: None)


def _settings(svc):
    return SettingsScreen(_page(), state=svc.state, bus=svc.bus, downloads=svc.downloads,
                          history=svc.history, safe_update=svc.safe_update,
                          tool_binaries=["yt-dlp", "deno", "ffmpeg", "ffprobe", "aria2c"])


def _main(svc):
    return MainScreen(_page(), state=svc.state, bus=svc.bus, downloads=svc.downloads,
                      safe_update=svc.safe_update, log_file=str(svc.paths.log_file))


def _page():
    return SimpleNamespace(update=lambda: None, run_task=lambda *a, **k: None,
                           show_dialog=lambda d: None, pop_dialog=lambda: None)


def _type(control, value, event="on_change"):
    control.value = value
    getattr(control, event)(None)


def test_settings_fields_write_state_immediately(svc):
    events = []
    svc.bus.on(SettingsChangedEvent, events.append)
    screen = _settings(svc)
    p = svc.state.ytdlp.parameters

    _type(screen.general.yt_args_input, "--merge-output-format mkv")
    _type(screen.general.playlist_switch, True)
    _type(screen.general.deno_release_input, "https://mirror/deno")
    _type(screen.general.proxy_input, "10.0.0.1:3128")

    assert p.extra_args.value == "--merge-output-format mkv"
    assert p.playlist.state is True
    assert svc.state.deno.release_url == "https://mirror/deno"
    assert svc.state.proxy_address == "http://10.0.0.1:3128"   # нормализован при вводе
    assert len(events) == 4                                      # запись файла — отложенная


def test_extra_ytdlp_args_are_off_until_switched_on(svc):
    """Выключенное поле хранит текст, но в команду он не попадает."""
    general = _settings(svc).general
    general.sync_from_state()
    assert (general.yt_args_switch.value, general.yt_args_input.disabled) == (False, True)
    svc.state.ytdlp.parameters.extra_args.value = "--limit-rate 1M"
    assert YtDlpOptions.from_state(svc.state).yt_dlp_args == ""
    _type(general.yt_args_switch, True)
    assert general.yt_args_input.disabled is False
    assert YtDlpOptions.from_state(svc.state).yt_dlp_args == "--limit-rate 1M"
    _type(general.yt_args_switch, False)
    assert YtDlpOptions.from_state(svc.state).yt_dlp_args == ""
    assert svc.state.ytdlp.parameters.extra_args.value == "--limit-rate 1M"


def test_invalid_proxy_while_typing_keeps_last_good_value(svc):
    screen = _settings(svc)
    _type(screen.general.proxy_input, "socks5://h:1080")
    _type(screen.general.proxy_input, "ftp://nope")                     # недопустимая схема
    assert svc.state.proxy_address == "socks5://h:1080"
    assert screen.general.proxy_input.error is None                     # ошибка — при уходе из поля
    screen.general.proxy_input.on_blur(None)
    assert screen.general.proxy_input.error


def test_main_screen_switches_write_state_immediately(svc):
    screen = _main(svc)
    p = svc.state.ytdlp.parameters
    _type(screen.audio_only_switch, True)
    assert p.audio_only.state is True
    assert screen.quality_dropdown.disabled is True


def test_theme_change_from_toolbar_refreshes_color_editor(svc):
    """Переключение тёмная/светлая (в т.ч. с панели) показывает в редакторе
    цвета новой палитры, а не прежней."""
    screen = _settings(svc)
    row = next(r for r in screen.theme_editor.color_rows
               if getattr(svc.state.theme_dark, r.field_key)
               != getattr(svc.state.theme_light, r.field_key))
    svc.state.theme_mode = "light"             # как _toggle_theme_mode на панели
    screen.apply_theme(svc.state.theme)        # ThemeChangedEvent → ThemeController
    expected = getattr(svc.state.theme_light, row.field_key).upper().lstrip("#")
    assert row._field.value == expected


def test_language_change_keeps_tools_panel_mode_and_translates_rows(svc):
    from config import VersionError
    from events import Msg, ToolRow, ToolsPanelState, ToolsPanelStateEvent
    from i18n import Locale

    svc.state.language = "ru"
    screen = _settings(svc)
    svc.bus.emit(ToolsPanelStateEvent(ToolsPanelState(
        mode="update", message=Msg.of("status_updates", "warning"),
        rows=(("ffmpeg", ToolRow(Msg.of("tool_versions", name="ffmpeg",
                                        loc=VersionError.MISSING, rem="7.1"))),))))
    ru = Locale.load("ru")
    assert screen.tools.update_btn_text.value == ru.btn_update

    svc.state.language = "en"
    screen.rebuild_for_language()

    en = Locale.load("en")
    assert screen.tools.update_btn_text.value == en.btn_update       # режим «Обновить» сохранён
    assert screen.tools.progress_text.value == en.status_updates
    assert en.tool_status_missing in screen.tools.status_rows["ffmpeg"].value


# ── Карточки загрузок и срок истории (план 2, шаг 5.8) ────────────────────────

def test_card_lifecycle_accepted_progress_completed_faded(svc):
    """Характеризация: карточка появляется, показывает прогресс и итог,
    исчезает через card_fade."""
    import asyncio

    from events import (DownloadAcceptedEvent, DownloadCompletedEvent, DownloadProgressEvent,
                        ProgressDetail)
    from i18n import Locale
    tasks = []
    page = _page()
    page.run_task = lambda fn, *args: tasks.append((fn, args))
    screen = MainScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                        safe_update=svc.safe_update, log_file=str(svc.paths.log_file))
    svc.state.timeouts.card_fade = 0

    svc.bus.emit(DownloadAcceptedEvent(task_id="t1", title="https://x/v", source="yt-dlp"))
    card = screen._cards["t1"]
    assert card.container in screen._cards_column.controls
    svc.bus.emit(DownloadProgressEvent(task_id="t1", pct=0.5,
                                       detail=ProgressDetail(raw="1 MiB/s")))
    assert (card._bar.value, card._status.value) == (0.5, "1 MiB/s")
    svc.bus.emit(DownloadCompletedEvent(task_id="t1", success=True, message="ok"))
    assert card._status.value == Locale.load(svc.state.language).download_completed
    assert card._cancel_btn.visible is False

    [(fade, args)] = tasks
    asyncio.run(fade(*args))
    assert "t1" not in screen._cards
    assert card.container not in screen._cards_column.controls


def test_live_card_and_url_field_follow_language_and_theme(svc):
    from config import hex_to_flet
    from events import DownloadAcceptedEvent, DownloadPausedEvent
    from i18n import Locale
    svc.state.language = "en"
    screen = _main(svc)
    svc.bus.emit(DownloadAcceptedEvent(task_id="t1", title="x", source="aria2c", pausable=True))
    svc.bus.emit(DownloadPausedEvent(task_id="t1"))
    card = screen._cards["t1"]
    _type(screen.url_input, "https://example.com/video")
    assert screen.url_input.border_color == hex_to_flet(svc.state.theme.status_ok_color)

    svc.state.language = "ru"
    screen.rebuild_for_language()
    ru = Locale.load("ru")
    assert card._status.value == ru.status_paused
    assert card._pause_btn.tooltip == ru.btn_resume

    svc.state.theme_mode = "light"
    screen.apply_theme(svc.state.theme)
    light = svc.state.theme
    assert card._bar.color == hex_to_flet(light.status_warning_color)
    assert screen.url_input.border_color == hex_to_flet(light.status_ok_color)


def test_shortening_history_deletes_nothing_without_confirmation(svc, monkeypatch):
    dialogs, purged = [], []
    page = _page()
    page.show_dialog = dialogs.append
    screen = SettingsScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                            history=svc.history, safe_update=svc.safe_update,
                            tool_binaries=["yt-dlp"])
    monkeypatch.setattr(svc.history, "count_older_than", lambda days: 5)
    monkeypatch.setattr(svc.history, "purge_older_than", purged.append)
    before = svc.state.history_keep_days
    dropdown = screen.general.history_keep_dropdown

    _type(dropdown, "30", event="on_select")
    assert purged == [] and svc.state.history_keep_days == before
    assert "5" in dialogs[-1].content.value
    dialogs[-1].actions[0].on_click(None)                     # «Отмена»
    assert purged == [] and dropdown.value == str(before)

    _type(dropdown, "30", event="on_select")
    dialogs[-1].actions[1].on_click(None)                     # «Удалить»
    assert purged == [30] and svc.state.history_keep_days == 30


def _buttons(control):
    """Все IconButton внутри контрола (обход дерева)."""
    import flet as ft
    if isinstance(control, ft.IconButton):
        yield control
    for child in (getattr(control, "controls", None) or []):
        yield from _buttons(child)
    content = getattr(control, "content", None)
    if content is not None and not isinstance(content, str):
        yield from _buttons(content)


def test_history_checks_files_off_the_ui_thread_once_per_show(svc, tmp_path, monkeypatch):
    """Наличие файлов — фоновой задачей, пачкой; поиск (refresh) знает уже
    проверенные пути, новое открытие экрана проверяет заново (план 2, 6.3)."""
    import asyncio

    from i18n import Locale
    from managers.history_service import HistoryService
    from managers.models import DownloadRecord
    from screens.history_screen import HistoryScreen

    video = tmp_path / "video.mp4"
    video.write_bytes(b"x")
    rec = DownloadRecord(task_id="t1", url="https://x/v", source="yt-dlp", status="completed",
                         started_at=1.0, finished_at=2.0, file_path=str(video),
                         error_message=None)
    history = SimpleNamespace(search=lambda text, status=None: [rec], stats=lambda: {})
    tasks, checks = [], []
    page = _page()
    page.run_task = lambda fn, *args: tasks.append((fn, args))
    real = HistoryService.probe_paths
    monkeypatch.setattr(HistoryService, "probe_paths",
                        staticmethod(lambda paths: checks.append(set(paths)) or real(paths)))
    screen = HistoryScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                           history=history, safe_update=svc.safe_update)
    screen.layout.visible = True
    open_file = Locale.load(svc.state.language).btn_open_file

    def has_open_button():
        return any(b.tooltip == open_file for b in _buttons(screen._list))

    screen.on_show()
    assert checks == [] and not has_open_button()            # UI не ждёт диска
    fn, args = tasks.pop()
    asyncio.run(fn(*args))
    assert checks == [{str(video)}] and has_open_button()

    screen.refresh()                                          # набор в поиске
    assert tasks == [] and has_open_button()

    screen.on_show()                                          # новое открытие
    assert len(tasks) == 1
    screen.refresh()                                          # проверка ещё идёт
    assert len(tasks) == 1                                    # — не дублируется
    fn, args = tasks.pop()
    asyncio.run(fn(*args))

    # Файл удалили, пока экран открыт: клик убирает кнопку, а не молчит.
    video.unlink()
    [button] = [b for b in _buttons(screen._list) if b.tooltip == open_file]
    button.on_click(None)
    fn, args = tasks.pop()
    asyncio.run(fn(*args))
    assert not has_open_button()


def test_proxy_field_and_state_do_not_diverge(svc):
    """Прокси вкл. → адрес стёрт (в state остаётся прежний: пустой при
    включённом недопустим) → выключен в шапке → включён снова: раньше трафик
    шёл на «стёртый» адрес, хотя поле пустое (план 3, шаг 8.3)."""
    from screens.widgets.quick_toggles import QuickToggles
    svc.state.proxy_address, svc.state.proxy_enabled = "socks5://10.0.0.1:1080", True
    screen = _settings(svc)
    toggles = QuickToggles(svc.state, svc.bus, svc.safe_update)
    field = screen.general.proxy_input

    _type(field, "")
    field.on_blur(None)
    assert field.error and svc.state.proxy_address == "socks5://10.0.0.1:1080"

    toggles.proxy_btn.on_click(None)                      # выключить
    assert svc.state.proxy_enabled is False
    assert field.error is None and svc.state.proxy_address == ""   # пустое теперь допустимо

    toggles.proxy_btn.on_click(None)                      # включить без адреса — отказ
    assert svc.state.proxy_enabled is False


def test_settings_screen_shows_the_proxy_actually_used(svc):
    """Вернулись на настройки — поле показывает адрес из state, а не
    брошенный негодный ввод."""
    svc.state.proxy_address, svc.state.proxy_enabled = "http://10.0.0.1:3128", True
    screen = _settings(svc)
    field = screen.general.proxy_input
    _type(field, "ftp://nope")
    field.on_blur(None)
    screen.on_show()
    assert field.value == "http://10.0.0.1:3128" and field.error is None


def test_history_cards_are_rebuilt_only_when_their_record_changes(svc, tmp_path, monkeypatch):
    """Повторная перерисовка (поиск, фильтр, завершение другой загрузки) не
    пересоздаёт карточки с превью; проверка файлов меняет только свою карточку,
    тема и язык — все (план 3, шаг 8.6)."""
    import asyncio

    from managers.models import DownloadRecord
    from screens.history_screen import HistoryScreen

    video = tmp_path / "a.mp4"
    video.write_bytes(b"x")
    recs = [DownloadRecord(task_id=t, url=f"https://x/{t}", source="yt-dlp", status="completed",
                           started_at=1.0, finished_at=2.0, error_message=None,
                           file_path=str(video) if t == "a" else "", thumbnail=b"\x89PNG")
            for t in ("a", "b")]
    history = SimpleNamespace(search=lambda text, status=None: recs, stats=lambda: {})
    tasks = []
    page = _page()
    page.run_task = lambda fn, *args: tasks.append((fn, args))
    screen = HistoryScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                           history=history, safe_update=svc.safe_update)
    screen.layout.visible = True
    made = []
    real = screen._make_card
    monkeypatch.setattr(screen, "_make_card", lambda rec: made.append(rec.task_id) or real(rec))

    screen.on_show()
    screen.refresh()
    assert made == ["a", "b"]                             # второй refresh — из кеша
    fn, args = tasks.pop()
    asyncio.run(fn(*args))                                # нашёлся файл записи «a»
    assert made == ["a", "b", "a"]
    screen.apply_theme(svc.state.theme)
    assert made[3:] == ["a", "b"]
    svc.state.language = "ru"
    screen.rebuild_for_language()
    assert made[5:] == ["a", "b"]                         # подписи — на новом языке


@pytest.mark.parametrize("event", [
    lambda: DownloadPausedEvent(task_id="t"),
    lambda: DownloadResumedEvent(task_id="t"),
    lambda: DownloadCompletedEvent(task_id="t", success=True, message=""),
    lambda: DownloadCancelledEvent(task_id="t"),
], ids=["paused", "resumed", "completed", "cancelled"])
def test_download_button_follows_free_slots(svc, monkeypatch, event):
    """Пауза, возобновление, завершение и отмена меняют занятость слотов —
    кнопка «Скачать» пересчитывается сразу (план 3, шаг 8.7)."""
    full = [True]
    monkeypatch.setattr(type(svc.downloads), "at_capacity", property(lambda self: full[0]))
    screen = _main(svc)
    screen._update_download_btn()
    assert screen.download_btn.disabled is True
    full[0] = False
    svc.bus.emit(event())
    assert screen.download_btn.disabled is False


def test_main_screen_does_not_change_cookies_state(svc):
    """Экран только показывает правило (переключатель выключен и недоступен
    без браузера) и не пишет state (план 3, шаг 9.2)."""
    c = svc.state.ytdlp.parameters.cookies
    c.state, c.browser = True, "none"
    screen = _main(svc)
    screen.update_cookies_ui()
    assert c.state is True
    assert screen.cookies_enabled_switch.value is False
    assert screen.cookies_enabled_switch.disabled is True
    c.browser = "firefox"
    screen.update_cookies_ui()
    assert screen.cookies_enabled_switch.value is True
    assert screen.cookies_enabled_switch.disabled is False


def test_history_reuses_cards_when_the_search_narrows_the_list(svc, monkeypatch):
    """Поиск и фильтр сужают список — оставшиеся карточки не пересоздаются
    (характеризация перед шагом 11.4)."""
    from managers.models import DownloadRecord
    from screens.history_screen import HistoryScreen
    recs = [DownloadRecord(task_id=t, url=f"https://x/{t}", source="yt-dlp", status="failed",
                           started_at=1.0, finished_at=2.0, error_message="x")
            for t in ("a", "b")]
    shown = list(recs)
    history = SimpleNamespace(search=lambda text, status=None: shown, stats=lambda: {})
    screen = HistoryScreen(_page(), state=svc.state, bus=svc.bus, downloads=svc.downloads,
                           history=history, safe_update=svc.safe_update)
    screen.layout.visible = True
    made = []
    real = screen._make_card
    monkeypatch.setattr(screen, "_make_card", lambda rec: made.append(rec.task_id) or real(rec))
    screen.refresh()
    shown[:] = recs[:1]
    screen.refresh()
    assert made == ["a", "b"]


def test_reopening_history_rebuilds_no_cards_when_nothing_changed(svc, tmp_path, monkeypatch):
    """Каждое открытие истории перепроверяет файлы, но карточки с теми же
    файлами не пересоздаются и «Открыть файл» не мигает (план 4, шаг 11.4;
    R66). Пропавший файл — пересоздаётся только его карточка."""
    import asyncio

    from managers.models import DownloadRecord
    from screens.history_screen import HistoryScreen

    files = {t: tmp_path / f"{t}.mp4" for t in ("a", "b")}
    for f in files.values():
        f.write_bytes(b"x")
    recs = [DownloadRecord(task_id=t, url=f"https://x/{t}", source="yt-dlp", status="completed",
                           started_at=1.0, finished_at=2.0, error_message=None,
                           file_path=str(files[t]))
            for t in ("a", "b")]
    history = SimpleNamespace(search=lambda text, status=None: recs, stats=lambda: {})
    tasks = []
    page = _page()
    page.run_task = lambda fn, *args: tasks.append((fn, args))
    screen = HistoryScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                           history=history, safe_update=svc.safe_update)
    screen.layout.visible = True
    made = []
    real = screen._make_card
    monkeypatch.setattr(screen, "_make_card", lambda rec: made.append(rec.task_id) or real(rec))

    def open_screen():
        screen.on_show()
        while tasks:
            fn, args = tasks.pop()
            asyncio.run(fn(*args))

    open_screen()
    first = list(made)
    open_screen()
    open_screen()
    assert made == first                                  # ни одной пересозданной
    files["b"].unlink()
    open_screen()
    assert made[len(first):] == ["b"]


# ── Перевод и тема (план 4, шаг 11.7) ─────────────────────────────────────────

def test_auto_downloader_option_is_translated(svc):
    """Пункт «auto» загрузчика — на языке интерфейса (R70)."""
    from i18n import Locale
    screen = _main(svc)
    for lang in ("ru", "en"):
        svc.state.language = lang
        screen.rebuild_for_language()
        auto = next(o for o in screen.downloader_dropdown.options if o.key == "auto")
        assert auto.text == Locale.load(lang).downloader_auto


def test_proxy_field_error_follows_the_language(svc):
    from i18n import Locale
    settings = _settings(svc)
    general = settings.general
    _type(general.proxy_input, "http://bad host:1", "on_blur")
    svc.state.language = "en"
    settings.rebuild_for_language()
    assert general.proxy_input.error == Locale.load("en").proxy_invalid
    svc.state.language = "ru"
    settings.rebuild_for_language()
    assert general.proxy_input.error == Locale.load("ru").proxy_invalid


@pytest.mark.parametrize("stored, key, params", [
    ("Exit code 1 (youtube_auth_required)", "download_error_youtube_auth", {}),
    ("Exit code 2", "download_error_code", {"code": "2"}),
    ("Exit code -1073741510", "download_error_code", {"code": "-1073741510"}),
    ("OS error: [WinError 2]", "download_error_os", {"detail": "[WinError 2]"}),
    ("aria2c does not support SOCKS proxies", None, None),
], ids=["auth", "code", "negative", "os-error", "other"])
def test_history_error_line_is_translated(svc, stored, key, params):
    """Технический текст из БД («Exit code N (kind)», и у старых записей) —
    на языке интерфейса; иной текст — как есть (R70)."""
    from i18n import Locale
    from managers.models import DownloadRecord
    from screens.history_screen import HistoryScreen
    svc.state.language = "ru"
    s = Locale.load("ru")
    screen = HistoryScreen(_page(), state=svc.state, bus=svc.bus, downloads=svc.downloads,
                           history=svc.history, safe_update=svc.safe_update)
    rec = DownloadRecord(task_id="t", url="https://x/t", source="yt-dlp", status="failed",
                         started_at=1.0, finished_at=2.0, error_message=stored)
    line = screen._error_line(rec, s, svc.state.theme)
    expected = s.fmt(key, **params) if key else stored
    assert line.value == expected


def test_one_failing_theme_or_language_target_does_not_stop_the_others(svc):
    """Сбой одной части интерфейса — в лог; остальные части и итоговая
    отрисовка выполняются (R84)."""
    from controllers import ThemeController
    from controllers.language_controller import LanguageController
    done, updates = [], []
    svc.safe_update = lambda: updates.append(1)

    class Broken:
        def apply_theme(self, t):
            raise RuntimeError("broken")

        def rebuild_for_language(self):
            raise RuntimeError("broken")

    class Fine:
        def apply_theme(self, t):
            done.append("theme")

        def rebuild_for_language(self):
            done.append("language")

    page = SimpleNamespace(theme_mode=None, theme=None, bgcolor=None, appbar=None,
                           bottom_appbar=None)
    ThemeController(page, svc, targets=[Broken(), Fine()]).apply()
    LanguageController(svc, targets=[Broken(), Fine()]).apply()
    assert done == ["theme", "language"] and updates == [1]


def test_main_status_says_when_tools_could_not_be_checked(svc):
    from events import StatusMessageEvent, ToolsCheckedEvent
    _main(svc)
    shown = []
    svc.bus.on(StatusMessageEvent, shown.append)
    svc.bus.emit(ToolsCheckedEvent(needs_update=False, unchecked=("ffmpeg",)))
    assert shown[-1].msg.key == "status_tools_unchecked"
    svc.bus.emit(ToolsCheckedEvent(needs_update=False, unchecked=("ffmpeg",), proxy_failed=True))
    assert shown[-1].msg.key == "err_proxy_unreachable"


def test_download_anyway_keeps_links_added_while_the_dialog_was_open(svc, monkeypatch):
    """Пока висел вопрос «уже скачивали», слежение за буфером добавило ссылку
    B: «Скачать всё равно» для A убирает из поля только A (план 5, шаг 12.5;
    R92)."""
    from managers.download_orchestrator import SubmitOutcome
    screen = _main(svc)
    screen.url_input.value = "https://a/x.zip\nhttps://b/y.zip"
    monkeypatch.setattr(svc.downloads, "start_anyway",
                        lambda url, tool: SubmitOutcome("started"))
    screen._handle_outcome(svc.downloads.start_anyway("https://a/x.zip", "auto"),
                           "https://a/x.zip")
    assert screen.url_input.value == "https://b/y.zip"


def test_open_log_button_opens_the_log_file(svc, monkeypatch):
    """Характеризация перед шагом 13.2: «Открыть лог» открывает файл журнала
    (у него расширение .log)."""
    import screens.main_screen as main_module
    opened, tasks = [], []
    monkeypatch.setattr(main_module, "open_path", lambda *a, **k: opened.append((a, k)))
    screen = _main(svc)
    screen._page.run_task = lambda fn, *args: tasks.append((fn, args))
    screen._log_btn.on_click(None)
    fn, args = tasks.pop()
    args[0](*args[1:])
    assert opened and opened[0][0][0] == screen._log_file


@pytest.mark.parametrize("value, presets", [
    ("en+ru", {"en+ru": "--write-subs --embed-subs --sub-langs en,ru"}),
    ("de", {}),
], ids=["own-preset", "language-code"])
def test_subtitles_dropdown_shows_the_value_that_is_really_used(svc, value, presets):
    """Своё значение субтитров (пресет из config.json, код языка) — в списке
    и выбрано, а не «Выкл» при встраивании субтитров (план 5, шаг 13.3; R109)."""
    p = svc.state.ytdlp.parameters.subtitles
    p.presets.update(presets)
    p.value = value
    screen = _main(svc)
    screen.sync_from_state()
    assert screen.subtitles_dropdown.value == value
    assert value in [o.key for o in screen.subtitles_dropdown.options]
    assert "lang" not in [o.key for o in screen.subtitles_dropdown.options]


@pytest.mark.parametrize("error, expected", [
    ("Exit code 1", ("download_error_code", {"code": "1"})),
    ("OS error: [WinError 5] Access is denied", ("download_error_os",
                                                 {"detail": "[WinError 5] Access is denied"})),
])
def test_seed_error_in_the_status_bar_is_translated(svc, monkeypatch, error, expected):
    """Ошибка раздачи — на языке интерфейса, а не сырой английский (R110)."""
    from events import SeedStoppedEvent, StatusMessageEvent
    from screens.history_screen import HistoryScreen
    history = SimpleNamespace(search=lambda text, status=None: [], stats=lambda: {},
                              get=lambda task_id: SimpleNamespace(display_name="Movie"))
    HistoryScreen(_page(), state=svc.state, bus=svc.bus, downloads=svc.downloads,
                  history=history, safe_update=svc.safe_update)
    shown = []
    svc.bus.on(StatusMessageEvent, shown.append)
    svc.bus.emit(SeedStoppedEvent(task_id="t", error=error))
    nested = dict(shown[-1].msg.params)["error"]
    assert (nested.key, dict(nested.params)) == expected


def test_finished_download_into_a_path_known_as_missing_gets_its_open_button(svc, tmp_path):
    """Путь числился «нет файла» (удалили раньше) — загрузка снова его
    создала: кнопка «Открыть файл» появляется без повторного открытия
    истории (R112)."""
    from events import DownloadCompletedEvent
    from screens.history_screen import HistoryScreen
    video = tmp_path / "v.mp4"
    history = SimpleNamespace(search=lambda text, status=None: [], stats=lambda: {})
    tasks = []
    page = _page()
    page.run_task = lambda fn, *args: tasks.append((fn, args))
    screen = HistoryScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                           history=history, safe_update=svc.safe_update)
    screen.layout.visible = True
    screen._file_exists[str(video)] = ""
    video.write_bytes(b"x")
    svc.bus.emit(DownloadCompletedEvent(task_id="t", success=True, message="",
                                        file_path=str(video)))
    assert str(video) not in screen._file_exists


def test_batch_with_a_torrent_through_a_proxy_ends_with_the_warning(svc, monkeypatch):
    """R127: итог пакета не затирает предупреждение «прокси — только трекеры»
    (план 6, шаг 14.5); одиночный запуск торрента — тоже предупреждает."""
    from events import StatusMessageEvent
    from managers.download_orchestrator import BatchOutcome, SubmitOutcome
    screen = _main(svc)
    shown = []
    svc.bus.on(StatusMessageEvent, shown.append)
    monkeypatch.setattr(svc.downloads, "submit_batch", lambda urls, tool: BatchOutcome(
        2, [], None, proxy_trackers_only=True))
    screen._submit_batch(["magnet:?xt=urn:btih:a", "https://ex.com/f.iso"])
    assert shown[-1].msg.key == "proxy_trackers_only"
    screen._handle_outcome(SubmitOutcome("started", proxy_trackers_only=True),
                           "magnet:?xt=urn:btih:a")
    assert shown[-1].msg.key == "proxy_trackers_only"
