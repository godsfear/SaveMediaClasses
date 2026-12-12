"""Тесты DownloadRepository: запись через события шины, error_output, миграции."""

import json
import os
from pathlib import Path
import sqlite3

import pytest

from events import (
    DownloadCompletedEvent, DownloadStartedEvent, EventBus,
)
from managers.download_repository import DownloadRepository
from managers.snapshot import DownloadSnapshot


@pytest.fixture
def bus():
    return EventBus()


@pytest.fixture
def repo(tmp_path, bus):
    return DownloadRepository(db_path=str(tmp_path / "test.db"), bus=bus)


def _start(bus, task_id="t1", url="https://x"):
    snap = DownloadSnapshot.from_params(url, {})
    bus.emit(DownloadStartedEvent(task_id=task_id, snapshot=snap, source="yt-dlp"))


def test_failed_download_stores_error_output(repo, bus):
    _start(bus)
    tail = "WARNING: something\nERROR: Video unavailable"
    bus.emit(DownloadCompletedEvent(
        task_id="t1", success=False, message="Exit code 1",
        error_code=1, output_tail=tail,
    ))
    rec = repo.get_history()[0]
    assert rec.status == "failed"
    assert rec.error_message == "Exit code 1"
    assert rec.error_output == tail


def test_successful_download_has_no_error_output(repo, bus):
    _start(bus)
    bus.emit(DownloadCompletedEvent(task_id="t1", success=True, message="",
                                    file_path=r"C:\dl\video.mp4"))
    rec = repo.get_history()[0]
    assert rec.status == "completed"
    assert rec.error_output == ""           # DownloadRecord нормализует None → ""
    assert rec.file_path == r"C:\dl\video.mp4"


def test_failed_download_does_not_store_file_path(repo, bus):
    _start(bus)
    bus.emit(DownloadCompletedEvent(task_id="t1", success=False, message="Exit code 1",
                                    file_path="ignored"))
    assert repo.get_history()[0].file_path == ""


def test_migration_adds_error_output_to_old_db(tmp_path, bus):
    """БД старой схемы (без error_output) дополняется колонкой при инициализации."""
    db_path = str(tmp_path / "old.db")
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE downloads (
            task_id       TEXT PRIMARY KEY,
            url           TEXT NOT NULL,
            source        TEXT NOT NULL DEFAULT 'yt-dlp',
            status        TEXT NOT NULL DEFAULT 'running',
            started_at    REAL NOT NULL,
            finished_at   REAL,
            error_message TEXT,
            params        TEXT NOT NULL DEFAULT '{}'
        );
    """)
    conn.execute(
        "INSERT INTO downloads (task_id, url, started_at) VALUES ('old1', 'https://y', 1.0)")
    conn.commit()
    conn.close()

    repo = DownloadRepository(db_path=db_path, bus=bus)
    rec = repo.get_history()[0]              # SELECT * работает с новой колонкой
    assert rec.task_id == "old1"
    assert rec.error_output == ""

    # И запись сбоя в мигрированную БД работает
    bus.emit(DownloadCompletedEvent(task_id="old1", success=False,
                                    message="Exit code 2", output_tail="boom"))
    assert repo.get_history()[0].error_output == "boom"


def test_interrupted_download_is_resumable_after_restart(tmp_path, bus):
    """Приложение закрылось посреди загрузки: при старте 'running' → 'incomplete'."""
    db_path = str(tmp_path / "restart.db")
    DownloadRepository(db_path=db_path, bus=bus)
    _start(bus, "t1")
    assert DownloadRepository(db_path=db_path, bus=EventBus()).get("t1").status == "incomplete"


def test_get_by_task_id(repo, bus):
    _start(bus, "t9", "https://nine")
    rec = repo.get("t9")
    assert rec is not None and rec.url == "https://nine"
    assert repo.get("missing") is None


def test_purge_older_than(repo, bus, tmp_path):
    import time as _time
    for tid, status in (("done", True), ("bad", False)):
        _start(bus, tid, f"https://{tid}")
        bus.emit(DownloadCompletedEvent(task_id=tid, success=status, message="",
                                        output_tail="" if status else "x"))
    _start(bus, "active", "https://active")          # running — не трогается

    # Состарим финальные записи напрямую в БД (события пишут текущее время)
    old = _time.time() - 90 * 86_400
    conn = sqlite3.connect(str(tmp_path / "test.db"))
    conn.execute("UPDATE downloads SET started_at = ?, finished_at = ? "
                 "WHERE task_id IN ('done', 'bad')", (old, old))
    conn.commit(); conn.close()

    assert repo.purge_older_than(0) == []            # 0 = хранить всё
    assert repo.purge_older_than(365) == []          # моложе года
    assert repo.count_older_than(30) == 2            # подтверждение видит то же число
    assert len(repo.purge_older_than(30)) == 2       # старше месяца — удалены
    left = {r.task_id for r in repo.get_history()}
    assert left == {"active"}                        # running пережил чистку


def test_history_filter_and_find_completed(repo, bus):
    _start(bus, "a", "https://a")
    bus.emit(DownloadCompletedEvent(task_id="a", success=True, message=""))
    _start(bus, "b", "https://b")
    bus.emit(DownloadCompletedEvent(task_id="b", success=False, message="Exit code 1",
                                    output_tail="x"))
    assert {r.task_id for r in repo.get_history(status="failed")} == {"b"}
    assert repo.find_completed("https://a") is not None
    assert repo.find_completed("https://b") is None   # failed не считается завершённой


def test_seeding_download_counts_as_completed(repo, bus):
    """Раздаётся — значит скачано: повтор той же ссылки предупреждает
    (план 3, шаг 8.7)."""
    from events import DownloadSeedingEvent
    _start(bus, "s", "magnet:?xt=urn:btih:dead")
    bus.emit(DownloadSeedingEvent(task_id="s"))
    assert repo.find_completed("magnet:?xt=urn:btih:dead").task_id == "s"


def test_content_key_from_event_finds_the_same_torrent_by_another_link(repo, bus):
    """Ключ приносит событие; magnet и .torrent одного контента — повтор."""
    snap = DownloadSnapshot.from_params("magnet:?xt=urn:btih:dead", {})
    bus.emit(DownloadStartedEvent(task_id="m", snapshot=snap, source="aria2c",
                                  content_key="dead"))
    bus.emit(DownloadCompletedEvent(task_id="m", success=True, message=""))
    assert repo.find_completed("C:/films/movie.torrent", "dead").task_id == "m"
    assert repo.find_completed("C:/films/movie.torrent") is None   # без ключа — по ссылке


# ── Поиск (SQLite с casefold) ─────────────────────────────────────────────────

def _record(repo, bus, task_id, url, title=None, error=None, status_ok=True):
    _start(bus, task_id=task_id, url=url)
    if title:
        repo.save_meta(task_id, {"title": title})
    bus.emit(DownloadCompletedEvent(task_id=task_id, success=status_ok,
                                    message="" if status_ok else (error or "x")))


def test_search_is_case_insensitive_for_cyrillic_title_url_and_error(repo, bus):
    _record(repo, bus, "a", "https://youtube.com/watch?v=ABC", title="Моё Видео Про Кошек")
    _record(repo, bus, "b", "https://x.org/file.zip", error="ERROR: Sign in required",
            status_ok=False)
    _record(repo, bus, "c", "https://other.net/v")

    ids = lambda recs: sorted(r.task_id for r in recs)
    assert ids(repo.search("видео про КОШЕК")) == ["a"]      # кириллица без учёта регистра
    assert ids(repo.search("YOUTUBE")) == ["a"]
    assert ids(repo.search("sign in")) == ["b"]
    assert ids(repo.search("sign in", status="completed")) == []
    assert ids(repo.search("нет такого")) == []


def test_search_survives_broken_meta_json(repo, bus, tmp_path):
    _record(repo, bus, "a", "https://x/a")
    with sqlite3.connect(str(tmp_path / "test.db")) as conn:
        conn.execute("UPDATE downloads SET meta = '{broken' WHERE task_id = 'a'")
    assert [r.task_id for r in repo.search("x/a")] == ["a"]

# ── Версии схемы ──────────────────────────────────────────────────────────────

def _old_db_with_fat_meta(path):
    """База 1.1.x: все столбцы, user_version 0, полный JSON yt-dlp в meta."""
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE downloads (
        task_id TEXT PRIMARY KEY, url TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'yt-dlp',
        status TEXT NOT NULL DEFAULT 'running', started_at REAL NOT NULL, finished_at REAL,
        error_message TEXT, params TEXT NOT NULL DEFAULT '{}', thumbnail BLOB, meta TEXT,
        content_hash TEXT, error_output TEXT, file_path TEXT)""")
    fat = {"title": "Клип", "extractor_key": "Youtube", "_type": "video",
           "formats": [{"url": "x" * 1000}] * 50, "automatic_captions": {"en": ["…"]}}
    conn.execute("INSERT INTO downloads (task_id, url, status, started_at, meta) "
                 "VALUES ('t1', 'https://x', 'completed', 1, ?)", (json.dumps(fat),))
    conn.commit()
    conn.close()


def test_old_database_is_versioned_and_meta_trimmed_once(tmp_path, bus, caplog):
    path = str(tmp_path / "old.db")
    _old_db_with_fat_meta(path)

    repo = DownloadRepository(db_path=path, bus=bus)

    rec = repo.get_history()[0]
    assert rec.meta == {"title": "Клип", "extractor_key": "Youtube", "_type": "video"}
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    conn.close()
    assert "migration failed" not in caplog.text.lower()   # без попыток ALTER


def test_new_metadata_is_saved_trimmed(repo, bus):
    _start(bus)
    repo.save_meta("t1", {"title": "A", "formats": [1, 2, 3], "_is_playlist": True})
    assert repo.get_history()[0].meta == {"title": "A", "_is_playlist": True}


# ── Повреждённая база (план 3, шаг 7.7) ──────────────────────────────────────

def test_corrupt_history_is_set_aside_and_a_new_one_works(tmp_path, bus):
    db = tmp_path / "savemedia.db"
    db.write_bytes(b"this is not a database" * 100)
    (tmp_path / "savemedia.db-wal").write_bytes(b"old wal")

    repo = DownloadRepository(db_path=db, bus=bus)        # Path — как AppPaths.db_file
    _start(bus, "t1", "https://x")

    assert repo.get("t1") is not None                        # новая база работает
    kind, detail = repo.load_issue
    assert kind == "history_reset" and "corrupt" in detail
    assert os.path.exists(detail)                             # отложена рядом
    assert not (tmp_path / "savemedia.db-wal").exists()      # WAL не накатится на новую


def test_corrupt_history_that_cannot_be_moved_uses_a_session_database(
        tmp_path, bus, monkeypatch):
    import managers.download_repository as module
    db = tmp_path / "savemedia.db"
    db.write_bytes(b"garbage" * 100)

    def refuse(src, dst):
        raise PermissionError("in use")

    monkeypatch.setattr(module.os, "replace", refuse)
    repo = DownloadRepository(db_path=str(db), bus=bus)
    _start(bus, "t1", "https://x")

    assert repo.get("t1") is not None
    assert repo.load_issue == ("history_unavailable", str(db))
    assert db.read_bytes() == b"garbage" * 100                # файл пользователя не тронут


def test_locked_history_is_not_set_aside(tmp_path, bus, monkeypatch):
    """«database is locked» — временный сбой, а не порча: исправную базу не
    откладываем (ошибка старта, как раньше)."""
    import sqlite3
    db = tmp_path / "savemedia.db"
    DownloadRepository(db_path=str(db), bus=EventBus())       # исправная база
    real_connect = sqlite3.connect

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite3, "connect", locked)
    with pytest.raises(sqlite3.OperationalError):
        DownloadRepository(db_path=str(db), bus=bus)
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    assert not list(tmp_path.glob("*corrupt*"))


def test_migration_bug_is_not_treated_as_corruption(tmp_path, bus, monkeypatch):
    """IntegrityError и др. подклассы — не порча: исправная база остаётся."""
    import sqlite3
    db = tmp_path / "savemedia.db"
    DownloadRepository(db_path=str(db), bus=EventBus())

    def broken(self):
        raise sqlite3.IntegrityError("migration bug")

    monkeypatch.setattr(DownloadRepository, "_init_db", broken)
    with pytest.raises(sqlite3.IntegrityError):
        DownloadRepository(db_path=str(db), bus=bus)
    assert db.exists() and not list(tmp_path.glob("*corrupt*"))


def test_session_database_is_removed_on_close(tmp_path, bus, monkeypatch):
    import managers.download_repository as module
    db = tmp_path / "savemedia.db"
    db.write_bytes(b"garbage" * 100)
    monkeypatch.setattr(module.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("busy")))
    repo = DownloadRepository(db_path=str(db), bus=bus)
    session = repo._session_db
    assert session and os.path.exists(session)
    repo.dispose()
    assert not os.path.exists(session)


def test_old_base32_magnet_records_get_the_hex_content_hash(tmp_path, bus):
    """Записи прошлых версий хранят btih как в ссылке (base32) — миграция
    приводит его к hex, иначе .torrent того же контента не узнаётся."""
    path = str(tmp_path / "v2.db")
    DownloadRepository(db_path=path, bus=EventBus()).dispose()
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO downloads (task_id, url, status, started_at, content_hash) "
                 "VALUES ('m', 'magnet:?xt=urn:btih:YEX6DQDLXISUVHOJ6UM3GNNKPQJWPKEK', 'completed', 1, 'yex6dqdlxisuvhoj6um3gnnkpqjwpkek')")
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()
    repo = DownloadRepository(db_path=path, bus=bus)
    assert repo.find_completed("C:/f.torrent", "c12fe1c06bba254a9dc9f519b335aa7c1367a88a").task_id == "m"


def test_base32_hashes_of_a_1_1_database_become_hex(tmp_path, bus):
    """База 1.1.x (user_version 0) тоже хранила btih как в ссылке."""
    path = str(tmp_path / "old.db")
    _old_db_with_fat_meta(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO downloads (task_id, url, status, started_at, content_hash) "
                 "VALUES ('m', 'magnet:?xt=urn:btih:YEX6DQDLXISUVHOJ6UM3GNNKPQJWPKEK', 'completed', 1, 'yex6dqdlxisuvhoj6um3gnnkpqjwpkek')")
    conn.commit()
    conn.close()
    repo = DownloadRepository(db_path=path, bus=bus)
    assert repo.find_completed("C:/f.torrent", "c12fe1c06bba254a9dc9f519b335aa7c1367a88a").task_id == "m"


def test_migration_4_removes_proxy_passwords_from_old_records(tmp_path, bus):
    """Записи прошлых версий хранили адрес прокси с паролем в params, а старая
    маска оставляла хвост пароля с «@» в тексте ошибки."""
    path = str(tmp_path / "v3.db")
    DownloadRepository(db_path=path, bus=EventBus()).dispose()
    conn = sqlite3.connect(path)
    params = json.dumps({"v": 2, "proxy_enabled": True,
                         "proxy_address": "http://user:s3cret@proxy:3128"})
    conn.execute("INSERT INTO downloads (task_id, url, status, started_at, params, "
                 "error_message, error_output) VALUES ('t', 'https://x', 'failed', 1, ?, ?, ?)",
                 (params, "refused: http://***@cr@et@proxy:3128", "via http://***@cr@et@h:1"))
    conn.execute("INSERT INTO downloads (task_id, url, status, started_at, params) "
                 "VALUES ('broken', 'https://y', 'failed', 1, 'not json')")
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()
    DownloadRepository(db_path=path, bus=bus).dispose()
    conn = sqlite3.connect(path)
    row = conn.execute("SELECT params, error_message, error_output FROM downloads "
                       "WHERE task_id = 't'").fetchone()
    assert "s3cret" not in row[0] and "et@" not in row[1] and "et@" not in row[2]
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    conn.close()


def test_corrupt_history_is_moved_into_the_backup_folder(tmp_path, bus):
    """Отложенная база — в backup/ папки данных (R82)."""
    db = tmp_path / "savemedia.db"
    db.write_bytes(b"this is not a database" * 100)
    repo = DownloadRepository(db_path=db, bus=bus)
    _kind, detail = repo.load_issue
    moved = Path(detail)
    assert moved.parent == tmp_path / "backup" and moved.name.startswith("savemedia.db.corrupt-")
    assert moved.read_bytes() == b"this is not a database" * 100
    repo.dispose()
