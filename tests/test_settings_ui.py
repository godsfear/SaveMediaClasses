"""Редактор тем, строка цвета, очистка временных папок и действия истории —
характеризация перед изменениями фазы 8 (план 3, шаг 8.0)."""

import asyncio
from types import SimpleNamespace

import flet as ft
import pytest

from events import ResumeDownloadEvent, SettingsChangedEvent, StatusMessageEvent, ThemeChangedEvent
from managers.download_orchestrator import SubmitOutcome
from managers.models import DownloadRecord
from paths import AppPaths
from screens.history_screen import HistoryScreen
from screens.settings import SettingsScreen
from services import Services


class Page(SimpleNamespace):
    def __init__(self):
        super().__init__(dialogs=[], tasks=[])

    def update(self):
        pass

    def run_task(self, fn, *args):
        self.tasks.append((fn, args))

    def show_dialog(self, dialog):
        self.dialogs.append(dialog)

    def pop_dialog(self):
        return self.dialogs.pop() if self.dialogs else None


@pytest.fixture
def ui(tmp_path):
    svc = Services.create(AppPaths(app_dir=tmp_path), safe_update=lambda: None,
                          task_runner=lambda *a, **k: None)
    svc.state.language = "en"
    page = Page()
    settings = SettingsScreen(page, state=svc.state, bus=svc.bus, downloads=svc.downloads,
                              history=svc.history, safe_update=svc.safe_update,
                              tool_binaries=["yt-dlp"])
    events = []
    for kind in (SettingsChangedEvent, ThemeChangedEvent, StatusMessageEvent, ResumeDownloadEvent):
        svc.bus.on(kind, events.append)
    return SimpleNamespace(svc=svc, page=page, editor=settings.theme_editor,
                           general=settings.general, events=events)


# ── Редактор тем ──────────────────────────────────────────────────────────────

def test_mode_buttons_switch_theme_mode(ui):
    ui.editor._set_mode("light")
    assert ui.svc.state.theme_mode == "light"
    assert ThemeChangedEvent in [type(e) for e in ui.events]


def test_save_apply_and_delete_named_theme(ui):
    st = ui.svc.state
    st.theme_dark.accent_color = "123456"
    ui.editor._open_save_dialog(None)
    dialog = ui.page.dialogs[-1]
    dialog.content.value = "Mine"
    dialog.actions[1].on_click(None)                      # «Сохранить»
    assert st.saved_themes["Mine"].config.accent_color == "123456"
    assert ui.editor.set_dropdown.value == "Mine"

    st.theme_dark.accent_color = "ABCDEF"
    ui.editor._apply_saved_theme(None)
    assert st.theme_dark.accent_color == "123456" and st.theme_mode == "dark"

    ui.editor._delete_saved_theme(None)
    ui.page.dialogs[-1].actions[1].on_click(None)         # «Удалить» в подтверждении
    assert "Mine" not in st.saved_themes and ui.editor.set_dropdown.value is None


# ── Подтверждения (план 3, шаг 8.9): отказ ничего не меняет ───────────────────

def _decline(ui):
    dialog = ui.page.dialogs[-1]
    dialog.actions[0].on_click(None)                      # «Отмена»
    assert dialog not in ui.page.dialogs


def test_reset_palette_asks_first(ui):
    ui.svc.state.theme_dark.bg_color = "000001"
    ui.editor._reset_theme(None)
    _decline(ui)
    assert ui.svc.state.theme_dark.bg_color == "000001"


def test_delete_theme_set_asks_first(ui):
    from config import NamedTheme, ThemeConfig
    ui.svc.state.saved_themes["Mine"] = NamedTheme("dark", ThemeConfig())
    ui.editor._refresh_set_options()
    ui.editor.set_dropdown.value = "Mine"
    ui.editor._delete_saved_theme(None)
    assert "Mine" in ui.page.dialogs[-1].content.value
    _decline(ui)
    assert "Mine" in ui.svc.state.saved_themes


def test_overwriting_a_theme_set_asks_first(ui):
    from config import NamedTheme, ThemeConfig
    st = ui.svc.state
    st.saved_themes["Mine"] = NamedTheme("dark", ThemeConfig(accent_color="111111"))
    st.theme_dark.accent_color = "222222"
    ui.editor._open_save_dialog(None)
    ui.page.dialogs[-1].content.value = "Mine"
    ui.page.dialogs[-1].actions[1].on_click(None)         # «Сохранить» — имя занято
    _decline(ui)
    assert st.saved_themes["Mine"].config.accent_color == "111111"

    ui.editor._open_save_dialog(None)
    ui.page.dialogs[-1].content.value = "Mine"
    ui.page.dialogs[-1].actions[1].on_click(None)
    ui.page.dialogs[-1].actions[1].on_click(None)         # «Заменить»
    assert st.saved_themes["Mine"].config.accent_color == "222222"
    assert ui.page.dialogs == []


def test_save_dialog_requires_a_name(ui):
    ui.editor._open_save_dialog(None)
    dialog = ui.page.dialogs[-1]
    dialog.content.value = "   "
    dialog.content.update = lambda: None                  # поле не на странице
    dialog.actions[1].on_click(None)
    assert ui.svc.state.saved_themes == {} and dialog in ui.page.dialogs


def test_reset_restores_the_active_palette_defaults(ui):
    from config import ThemeConfig
    ui.svc.state.theme_dark.bg_color = "000001"
    ui.editor._reset_theme(None)
    ui.page.dialogs[-1].actions[1].on_click(None)         # «Сбросить»
    assert ui.svc.state.theme_dark == ThemeConfig.dark_default()


# ── Строка цвета ──────────────────────────────────────────────────────────────

def _row(ui, key="accent_color"):
    return next(r for r in ui.editor.color_rows if r.field_key == key)


def test_color_row_accepts_hex_with_hash_and_rejects_garbage(ui):
    row = _row(ui)
    row._field.value = "#abcdef"
    row._on_field_change(None)
    assert ui.svc.state.theme.accent_color == "ABCDEF"
    row._field.value = "XYZ"
    row._on_field_change(None)
    assert ui.svc.state.theme.accent_color == "ABCDEF" and row._field.border_color


def test_color_row_palette_sample_sets_the_color(ui):
    row = _row(ui, "appbar_color")
    row._apply("1c1c1c")
    assert ui.svc.state.theme.appbar_color == "1C1C1C"    # в состоянии — как везде, верхний
    assert row._field.value == "1C1C1C"


# ── Очистка временных папок ───────────────────────────────────────────────────

def test_clean_temp_asks_then_works_off_the_ui_thread(ui, monkeypatch):
    """Обход и удаление гигабайт — в потоке; кнопка выключена, пока идёт
    очистка (план 3, шаг 8.5)."""
    import threading
    seen = []

    def clean(exclude, download_path, providers):
        seen.append((threading.current_thread() is threading.main_thread(),
                     ui.general.aria2_clean_btn.disabled))
        return 2, 2048

    monkeypatch.setattr(ui.svc.downloads, "_clean_temp_files", staticmethod(clean))
    ui.general._clean_temp(None)
    confirm = ui.page.dialogs[-1]
    asyncio.run(confirm.actions[1].on_click(None))         # «Очистить»
    assert seen == [(False, True)]
    assert ui.general.aria2_clean_btn.disabled is False
    assert "2" in ui.page.dialogs[-1].content.value


# ── Действия истории ──────────────────────────────────────────────────────────

def _history(ui, rec, monkeypatch, seed_outcome=None):
    history = SimpleNamespace(search=lambda text, status=None: [rec], stats=lambda: {},
                              delete_record=lambda tid: deleted.append(tid))
    deleted = []
    if seed_outcome is not None:
        async def seed(rec):
            return seed_outcome

        monkeypatch.setattr(ui.svc.downloads, "seed", seed)
    screen = HistoryScreen(ui.page, state=ui.svc.state, bus=ui.svc.bus,
                           downloads=ui.svc.downloads, history=history,
                           safe_update=lambda: None)
    return screen, deleted


def _record(status, **kw):
    return DownloadRecord(task_id="t1", url="magnet:?xt=urn:btih:a", source="aria2c",
                          status=status, started_at=1.0, finished_at=2.0,
                          error_message=None, **kw)


def test_history_resume_asks_the_orchestrator(ui, monkeypatch):
    screen, _ = _history(ui, _record("incomplete"), monkeypatch)
    screen._resume(_record("incomplete"))
    [event] = [e for e in ui.events if isinstance(e, ResumeDownloadEvent)]
    assert event.task_id == "t1"


def test_history_delete_asks_then_removes_the_record(ui, monkeypatch):
    screen, deleted = _history(ui, _record("failed"), monkeypatch)
    screen._delete_record(_record("failed"))
    _decline(ui)
    assert deleted == []
    screen._delete_record(_record("failed"))
    ui.page.dialogs[-1].actions[1].on_click(None)
    assert deleted == ["t1"]


def test_deleting_an_unfinished_record_warns_about_resume(ui, monkeypatch):
    from i18n import Locale
    s = Locale.load("en")
    screen, _ = _history(ui, _record("incomplete"), monkeypatch)
    screen._delete_record(_record("incomplete"))
    text = ui.page.dialogs[-1].content.value
    assert text == s.fmt("history_delete_confirm_unfinished", name=_record("incomplete").display_name)


# ── Подсказки и кнопки (план 3, шаг 8.9) ──────────────────────────────────────

def test_cancel_cross_and_color_preview_have_their_own_tooltips(ui):
    from i18n import Locale
    from screens.widgets.download_card import DownloadCard
    s = Locale.load("en")
    card = DownloadCard(task_id="t", title="x", on_cancel=lambda e: None, s=s,
                        t=ui.svc.state.theme)
    assert card._cancel_btn.tooltip == s.btn_cancel
    assert _row(ui)._preview.tooltip == s.color_palette_tooltip


def test_history_seed_refusal_is_reported(ui, monkeypatch):
    rec = _record("completed", content_hash="a", file_path="C:/x")
    screen, _ = _history(ui, rec, monkeypatch, SubmitOutcome("content_missing", tool="aria2c"))
    asyncio.run(screen._seed_start(rec))
    [status] = [e for e in ui.events if isinstance(e, StatusMessageEvent)]
    assert status.msg.key == "seed_content_missing"


def test_history_open_file_checks_the_file_first(ui, monkeypatch, tmp_path):
    import screens.history_screen as module
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    opened = []
    monkeypatch.setattr(module, "open_path", lambda path, kind: opened.append((path, kind)))
    screen, _ = _history(ui, _record("completed", file_path=str(video)), monkeypatch)
    asyncio.run(screen._open_file(str(video)))
    assert opened == [(str(video), "file")]
    video.unlink()
    asyncio.run(screen._open_file(str(video)))
    assert opened == [(str(video), "file")]               # удалённый не открывается


def test_history_open_folder_reports_a_missing_folder(ui, monkeypatch, tmp_path):
    """Папки нет (переименована, диск отключён) — сообщение, а не тишина
    (план 5, шаг 13.2; R114)."""
    screen, _ = _history(ui, _record("completed", file_path=str(tmp_path / "x.mp4")), monkeypatch)
    asyncio.run(screen._open_folder(str(tmp_path / "gone")))
    [status] = [e for e in ui.events if isinstance(e, StatusMessageEvent)]
    assert status.msg.key == "folder_missing"


def test_history_screen_controls_are_flet_controls(ui, monkeypatch):
    screen, _ = _history(ui, _record("completed", file_path="C:/x.mp4"), monkeypatch)
    screen.layout.visible = True
    screen.refresh()
    assert all(isinstance(c, ft.Control) for c in screen._list.controls)


def test_clearing_the_cookie_browser_turns_cookies_off(ui):
    """Снять браузер — значит не отправлять куки: выбор «включено» не
    оживает сам при следующем выборе браузера (ревью фазы 9)."""
    c = ui.svc.state.ytdlp.parameters.cookies
    c.state, c.browser = True, "firefox"
    ui.general.cookies_browser_dropdown.value = "none"
    ui.general._on_browser_dropdown_change(None)
    ui.general.cookies_browser_dropdown.value = "chrome"
    ui.general._on_browser_dropdown_change(None)
    assert c.browser == "chrome" and c.active is False


# ── Открытие путей (план 4, шаг 10.2) ─────────────────────────────────────────

def test_open_path_never_lets_windows_pick_a_program_next_to_the_path(tmp_path, monkeypatch):
    """Для «X» без расширения ShellExecute ищет X.exe/X.cmd рядом и запускает
    его даже при существующей папке X. Папка — с завершающим разделителем;
    несуществующее и файл без расширения — не открываются."""
    import os
    import sys

    import ui_utils
    opened = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_utils.os, "startfile", opened.append, raising=False)
    folder = tmp_path / "Youtube"
    folder.mkdir()
    (tmp_path / "Youtube.cmd").write_text("echo pwned")
    noext = tmp_path / "README"
    noext.write_text("x")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")

    for path, kind in ((folder, "folder"), (str(folder).replace("\\", "/"), "folder"),
                       (noext, "file"), (tmp_path / "missing.mp4", "file"), (video, "file")):
        ui_utils.open_path(str(path), kind)
    assert opened == [str(folder) + os.sep, str(folder) + os.sep, str(video)]


def test_open_path_checks_the_kind_of_target_when_clicked(tmp_path, monkeypatch):
    """Вид цели проверяется в момент клика (R107): «папка» — только папка
    (файл с тем же именем не запускается), «файл» — только из списка
    открываемых (папка торрента — как папка), «лог» — журнал .log."""
    import os
    import sys

    import ui_utils
    opened = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_utils.os, "startfile", opened.append, raising=False)
    exe = tmp_path / "Album.v1.exe"
    exe.write_bytes(b"MZ")
    log = tmp_path / "savemedia.log"
    log.write_text("x")
    folder = tmp_path / "Album"
    folder.mkdir()
    results = [ui_utils.open_path(str(exe), "folder"), ui_utils.open_path(str(exe), "file"),
               ui_utils.open_path(str(log), "file"), ui_utils.open_path(str(log), "log"),
               ui_utils.open_path(str(folder), "file")]
    assert results == [False, False, False, True, True]
    assert opened == [str(log), str(folder) + os.sep]


def test_seed_button_is_disabled_while_the_content_is_checked(ui, monkeypatch):
    """Проверка перед раздачей идёт минуты на больших раздачах — кнопка в это
    время выключена, потом снова доступна (ревью фазы 10)."""
    import flet as ft
    rec = _record("completed", content_hash="a", file_path="C:/x")
    screen, _ = _history(ui, rec, monkeypatch)
    button = ft.IconButton(icon=ft.Icons.UPLOAD_ROUNDED)
    seen = []

    async def seed(r):
        seen.append(button.disabled)
        return SubmitOutcome("content_changed", tool="aria2c")

    monkeypatch.setattr(ui.svc.downloads, "seed", seed)
    asyncio.run(screen._seed_start(rec, button))
    assert seen == [True] and button.disabled is False


def test_resumed_card_drops_the_paused_status_at_once(ui):
    """«Продолжить» — карточка сразу без «Пауза» и предупреждающего цвета
    (план 4, шаг 11.1; R67)."""
    from i18n import Locale
    from screens.widgets.download_card import DownloadCard
    s = Locale.load("en")
    card = DownloadCard(task_id="t", title="x", on_cancel=lambda e: None, on_pause=lambda: None,
                        s=s, t=ui.svc.state.theme)
    from events import ProgressDetail
    card.set_progress(0.45, ProgressDetail(done="4.5MiB", total="10MiB"))
    card.set_paused(True)
    assert card._status.value == s.status_paused
    card.set_paused(False)
    assert card._status.value != s.status_paused and card._status_key is None
    assert card._bar_key == "progress_color"


def test_tool_url_typed_with_spaces_is_stored_trimmed(ui):
    """Ссылка, вставленная с пробелом или переводом строки (R72)."""
    field = ui.general.aria2_release_input
    field.value = " https://example.com/aria2/releases\n"
    field.on_change(None)
    assert ui.svc.state.aria2c.release_url == "https://example.com/aria2/releases"


def test_russian_texts_have_no_english_leftovers():
    """«Авто» вместо «auto» в подсказке, единицы размера по-русски (R113)."""
    from i18n import Locale
    from screens.settings.general_section import _fmt_size
    s = Locale.load("ru")
    assert "auto" not in s.err_check_downloader and "Авто" in s.err_check_downloader
    assert _fmt_size(12_900_000, s) == "12.3 МБ" and _fmt_size(512, s) == "512 Б"
    assert _fmt_size(512, Locale.load("en")) == "512 B"


# ── Характеризация фазы 15 (план 6, шаг 15.0) ─────────────────────────────────

def _controls(control):
    yield control
    for child in (getattr(control, "controls", None) or []):
        yield from _controls(child)
    content = getattr(control, "content", None)
    if isinstance(content, ft.Control):
        yield from _controls(content)


def _open_folder_target(ui, monkeypatch, rec):
    """Куда ведёт кнопка «Открыть папку» записи rec."""
    from i18n import Locale
    s = Locale.load(ui.svc.state.language)
    screen, _ = _history(ui, rec, monkeypatch)
    screen.layout.visible = True
    screen.refresh()
    [button] = [c for c in _controls(screen._list)
                if isinstance(c, ft.IconButton) and c.tooltip == s.btn_open_folder]
    button.on_click(None)
    _fn, args = ui.page.tasks[-1]
    return args[0]


def test_open_folder_of_a_video_torrent_folder_and_multi_file_result(ui, monkeypatch, tmp_path):
    """Характеризация: «Открыть папку» одиночного видео — его папка сервиса;
    папки торрента и многофайлового итога aria2c — папка загрузки."""
    import json
    import os
    dl = tmp_path / "dl"
    video = DownloadRecord(task_id="v", url="https://youtu.be/x", source="yt-dlp",
                           status="completed", started_at=1.0, finished_at=2.0,
                           error_message=None,
                           params=json.dumps({"download_path": str(dl), "save_to_source": True}),
                           meta=json.dumps({"extractor_key": "Youtube"}),
                           file_path=str(dl / "Youtube" / "v.mp4"))
    assert _open_folder_target(ui, monkeypatch, video) == os.path.join(str(dl), "Youtube")
    torrent = _record("completed", content_hash="a", file_path=str(dl / "Album"),
                      params=json.dumps({"download_path": str(dl)}))
    assert _open_folder_target(ui, monkeypatch, torrent) == str(dl)
    multi = _record("completed", file_path=str(dl), params=json.dumps({"download_path": str(dl)}))
    assert _open_folder_target(ui, monkeypatch, multi) == str(dl)


# ── Интерфейс (план 6, шаг 15.5) ──────────────────────────────────────────────

def test_open_folder_of_a_playlist_falls_back_to_the_download_folder(ui, monkeypatch, tmp_path):
    """R138: плейлист или канал с подпапками сервисов — файлы лежат в папке
    роликов (Youtube), а не в …\\YoutubeTab: «Открыть папку» открывает папку
    загрузки, без ложного «папки нет»; нет и её — сообщение."""
    import json
    import os
    import screens.history_screen as module
    dl = tmp_path / "dl"
    (dl / "Youtube").mkdir(parents=True)
    rec = DownloadRecord(task_id="p", url="https://youtube.com/playlist?list=x", source="yt-dlp",
                         status="completed", started_at=1.0, finished_at=2.0, error_message=None,
                         params=json.dumps({"download_path": str(dl), "save_to_source": True}),
                         meta=json.dumps({"extractor_key": "YoutubeTab", "_type": "playlist"}))
    opened = []
    monkeypatch.setattr(module, "open_path",
                        lambda path, kind: os.path.isdir(path) and not opened.append(path))
    screen, _ = _history(ui, rec, monkeypatch)
    screen.layout.visible = True
    screen.refresh()
    from i18n import Locale
    s = Locale.load(ui.svc.state.language)
    [button] = [c for c in _controls(screen._list)
                if isinstance(c, ft.IconButton) and c.tooltip == s.btn_open_folder]
    button.on_click(None)
    fn, args = ui.page.tasks[-1]
    asyncio.run(fn(*args))
    assert opened == [str(dl)]
    assert not [e for e in ui.events if isinstance(e, StatusMessageEvent)]
    (dl / "Youtube").rmdir()
    dl.rmdir()
    asyncio.run(fn(*args))
    [status] = [e for e in ui.events if isinstance(e, StatusMessageEvent)]
    assert status.msg.key == "folder_missing"


def test_progress_line_is_shown_in_the_interface_language(ui):
    """R141: строка под полосой — на языке интерфейса, а не «ETA», «of», «at»
    yt-dlp и aria2c; нераспознанная строка — как есть."""
    from events import ProgressDetail
    from i18n import Locale
    from managers.providers import Aria2cProvider, YtDlpProvider
    from screens.widgets.download_card import DownloadCard
    ru = Locale.load("ru")
    card = DownloadCard(task_id="t", title="x", on_cancel=lambda e: None, s=ru,
                        t=ui.svc.state.theme)
    card.set_progress(0.44, Aria2cProvider.format_status(
        "[#7d2e8c 166MiB/378MiB(44%) CN:5 DL:2.3MiB ETA:1m2s]"))
    assert card._status.value == "166 МиБ/378 МиБ  •  2,3 МиБ/с  •  осталось 1 мин 2 с"
    card.set_progress(0.37, YtDlpProvider.format_status(
        "[download]  37.5% of ~ 10.00MiB at  1.50MiB/s ETA 00:30 (frag 3/10)"))
    assert card._status.value == ("~10,00 МиБ  •  1,50 МиБ/с  •  осталось 30 с  •  "
                                  "фрагмент 3 из 10")
    card.set_progress(0.12, YtDlpProvider.format_status(
        "[download]  12.0% of ~ 1.23GiB at Unknown B/s ETA Unknown (frag 15/120)"))
    assert card._status.value == "~1,23 ГиБ  •  фрагмент 15 из 120"
    card.set_progress(0.5, ProgressDetail(raw="something else"))
    assert card._status.value == "something else"
    card.set_progress(0.44, Aria2cProvider.format_status("[#7d2e8c 1KiB/2KiB(50%) DL:0B]"))
    card.set_strings(Locale.load("en"))
    assert card._status.value == "1 KiB/2 KiB  •  0 B/s"
