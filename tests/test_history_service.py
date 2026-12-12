"""HistoryService: удаление записи останавливает живую задачу; правила
действий записи (план 2, шаг 6.3)."""

from types import SimpleNamespace

import pytest

from managers.history_service import HistoryService, RecordActions
from managers.models import DownloadRecord


def test_delete_record_cancels_live_task_then_deletes():
    calls = []
    dm = type("DM", (), {"cancel": lambda self, t: calls.append(("cancel", t))})()
    db = type("DB", (), {"delete": lambda self, t: calls.append(("delete", t))})()

    HistoryService(db, dm).delete_record("t1")

    assert calls == [("cancel", "t1"), ("delete", "t1")]


def _rec(status, **kw):
    return DownloadRecord(task_id="t", url="https://x", source="aria2c", status=status, **kw)


@pytest.mark.parametrize("rec, exists, expected", [
    (_rec("running"), False, RecordActions(delete=False)),
    (_rec("incomplete"), False, RecordActions(resume="resume")),
    (_rec("failed"), False, RecordActions(resume="retry")),
    (_rec("failed", error_output="boom"), False, RecordActions(resume="retry", details=True)),
    (_rec("cancelled"), False, RecordActions(resume="retry")),
    (_rec("completed", file_path="C:/v.mp4"), True, RecordActions(open_file=True)),
    (_rec("completed", file_path="C:/v.mp4"), False, RecordActions()),      # файл удалён
    (_rec("completed", file_path="C:/m", content_hash="abc"), True,       # файл без расширения
     RecordActions(seed="start")),
    (_rec("completed", content_hash="abc"), False,                         # путь потерян
     RecordActions(seed="start", seed_needs_path=True)),
    (_rec("seeding", file_path="C:/m", content_hash="abc"), True,
     RecordActions(seed="stop", delete=False)),
], ids=["running", "incomplete", "failed", "failed-output", "cancelled", "completed",
        "completed-file-gone", "torrent", "torrent-no-path", "seeding"])
def test_record_actions_for_every_status(rec, exists, expected):
    assert HistoryService.actions(rec, exists) == expected


@pytest.mark.parametrize("name, openable", [
    ("Movie.mp4", True), ("song.MP3", True), ("cover.jpg", True), ("book.pdf", True),
    ("Show S01", False),          # файл без расширения: Windows запустила бы Show S01.exe рядом
    ("Movie.mp4.exe", False), ("setup.msi", False), ("x.scr", False), ("a.lnk", False),
    ("page.url", False), ("help.chm", False), ("run.bat", False), ("tool.unknownext", False),
])
def test_open_file_only_for_media_and_documents(name, openable):
    """Скачанный исполняемый файл не запускается кнопкой «Открыть файл» —
    для него остаётся «Открыть папку» (план 3, шаг 7.2)."""
    rec = _rec("completed", file_path=f"C:/dl/{name}")
    assert HistoryService.actions(rec, True).open_file is openable


def test_torrent_folder_with_dots_in_its_name_can_be_opened():
    """Папка многофайлового торрента «Movie.2024.1080p.BluRay» — не файл
    с расширением «.bluray»: её открывать можно."""
    rec = _rec("completed", file_path="C:/dl/Movie.2024.1080p.BluRay")
    assert HistoryService.actions(rec, True, is_dir=True).open_file is True
    assert HistoryService.actions(rec, True).open_file is False


def test_probe_paths_reports_files_and_folders(tmp_path):
    here = tmp_path / "a.mp4"
    here.write_bytes(b"x")
    folder = tmp_path / "Show.S01"
    folder.mkdir()
    assert HistoryService.probe_paths([str(here), str(folder), str(tmp_path / "gone"), ""]) == {
        str(here): "file", str(folder): "dir"}


def test_torrent_folder_without_dots_is_opened_as_a_folder():
    """Папка многофайлового торрента без точки в имени — папка (is_dir), её
    открыть можно; файл с тем же именем — нет (план 4, шаг 10.2)."""
    rec = _rec("completed", file_path="C:/dl/Show S01")
    assert HistoryService.actions(rec, True, is_dir=True).open_file is True
    assert HistoryService.actions(rec, True, is_dir=False).open_file is False


@pytest.mark.parametrize("deleted, known, left", [
    ("aa", {"bb"}, ["bb.torrent", "cc.torrent", "notes.txt"]),
    ("aa", {"aa", "bb"}, ["aa.torrent", "bb.torrent", "cc.torrent", "notes.txt"]),
    ("", {"bb"}, ["aa.torrent", "bb.torrent", "cc.torrent", "notes.txt"]),
    ("aa", None, ["aa.torrent", "bb.torrent", "cc.torrent", "notes.txt"]),
], ids=["own-torrent", "still-referenced", "no-hash", "db-unreadable"])
def test_saved_torrents_of_deleted_records_are_removed(tmp_path, deleted, known, left):
    """Запись удалили — её сохранённый .torrent тоже, если на него не ссылается
    другая запись (решение 9.4 плана 5); чужие «сироты» (cc — запись удалила
    прежняя версия) не трогаем: база может быть новой пустой после сброса
    (план 6, шаг 14.1); история не прочиталась — ничего не трогаем."""
    from managers.history_service import HistoryService
    for name in ("aa.torrent", "bb.torrent", "cc.torrent", "notes.txt"):
        (tmp_path / name).write_bytes(b"x")
    db = SimpleNamespace(delete=lambda task_id: deleted, content_hashes=lambda: known)
    dm = SimpleNamespace(cancel=lambda task_id: None)
    HistoryService(db, dm, str(tmp_path)).delete_record("t")
    assert sorted(p.name for p in tmp_path.iterdir()) == left


def test_reset_history_keeps_saved_torrents_on_every_start(tmp_path):
    """R131: испорченная база отложена, новая пуста — .torrent её записей не
    удаляются ни при этом старте, ни при следующих (очистка по сроку при старте)."""
    from events import EventBus
    from managers.download_repository import DownloadRepository
    db_path = tmp_path / "savemedia.db"
    db_path.write_bytes(b"not a database" * 100)
    torrents = tmp_path / "torrents"
    torrents.mkdir()
    (torrents / f"{'aa' * 20}.torrent").write_bytes(b"x")
    dm = SimpleNamespace(cancel=lambda task_id: None)
    for start in range(2):
        repo = DownloadRepository(db_path=str(db_path), bus=EventBus())
        assert (repo.load_issue is not None) == (start == 0)
        HistoryService(repo, dm, str(torrents)).purge_older_than(30)
        assert [p.name for p in torrents.iterdir()] == [f"{'aa' * 20}.torrent"]


def test_deleting_a_record_removes_only_its_own_saved_torrent(tmp_path):
    """Характеризация (план 6, шаг 14.0): удаление записи и очистка по сроку
    убирают .torrent удалённых записей; .torrent живых записей остаются."""
    import sqlite3
    import time

    from events import DownloadCompletedEvent, DownloadStartedEvent, EventBus
    from managers.download_repository import DownloadRepository
    from managers.providers import Aria2Options
    from managers.snapshot import DownloadSnapshot
    from state import AppState

    bus = EventBus()
    repo = DownloadRepository(db_path=str(tmp_path / "h.db"), bus=bus)
    torrents = tmp_path / "torrents"
    torrents.mkdir()
    for task_id, h in (("a", "aa" * 20), ("b", "bb" * 20), ("c", "cc" * 20)):
        url = f"magnet:?xt=urn:btih:{h}"
        snap = DownloadSnapshot.from_state(AppState(), url, Aria2Options)
        bus.emit(DownloadStartedEvent(task_id=task_id, snapshot=snap, source="aria2c",
                                      content_key=h))
        bus.emit(DownloadCompletedEvent(task_id=task_id, success=True, message=""))
        (torrents / f"{h}.torrent").write_bytes(b"x")
    service = HistoryService(repo, SimpleNamespace(cancel=lambda task_id: None), str(torrents))

    service.delete_record("a")
    assert sorted(p.name for p in torrents.iterdir()) == [f"{'bb' * 20}.torrent",
                                                          f"{'cc' * 20}.torrent"]
    old = time.time() - 90 * 86_400
    conn = sqlite3.connect(str(tmp_path / "h.db"))
    conn.execute("UPDATE downloads SET started_at = ?, finished_at = ? WHERE task_id = 'b'",
                 (old, old))
    conn.commit()
    conn.close()
    service.purge_older_than(30)
    assert sorted(p.name for p in torrents.iterdir()) == [f"{'cc' * 20}.torrent"]
