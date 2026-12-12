"""
DownloadRepository — SQLite-слой истории загрузок.

Схема таблицы downloads:

  Индексируемые колонки (по ним ищем и фильтруем):
    task_id       TEXT PRIMARY KEY  — UUID задачи
    url           TEXT              — исходная ссылка
    source        TEXT              — провайдер ("yt-dlp", "aria2c", ...)
    status        TEXT              — "running"|"completed"|"failed"|"cancelled"
                                      |"incomplete" (пауза) |"seeding" (раздача)
    started_at    REAL              — Unix timestamp начала
    finished_at   REAL              — Unix timestamp завершения (NULL пока идёт)
    error_message TEXT              — текст ошибки (NULL если успех)

  Расширяемые поля:
    params        TEXT              — JSON-снимок параметров загрузки (без url — он в отдельной колонке)
    thumbnail     BLOB              — JPEG-байты превью (NULL если нет)
    meta          TEXT              — JSON метаданных из yt-dlp --dump-single-json
"""

import json
import os
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from typing import Generator, List, Optional

from app_logging import get_logger
from managers.infra.backup import aside_path
from managers.models import DownloadRecord
from config import HISTORY_KEEP_DAYS_MAX, magnet_btih, redact_proxy, redact_url, safe_str
from events import (
    EventBus,
    DownloadStartedEvent,
    DownloadCompletedEvent,
    DownloadCancelledEvent,
    DownloadPausedEvent,
    DownloadResumedEvent,
    DownloadSeedingEvent,
    SeedStoppedEvent,
    AppClosingEvent,
)


# ── Схема ─────────────────────────────────────────────────────────────────────

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS downloads (
    task_id       TEXT PRIMARY KEY,
    url           TEXT NOT NULL,
    source        TEXT NOT NULL DEFAULT 'yt-dlp',
    status        TEXT NOT NULL DEFAULT 'running',
    started_at    REAL NOT NULL,
    finished_at   REAL,
    error_message TEXT,
    params        TEXT NOT NULL DEFAULT '{}',
    thumbnail     BLOB,
    meta          TEXT,
    content_hash  TEXT,
    error_output  TEXT,
    file_path     TEXT
);
"""

# Версия схемы — PRAGMA user_version. 0 — база до версионирования (≤ 1.1.x).
#   1 — все столбцы _CREATE_TABLE (старым базам добавляются ОДИН раз);
#   2 — meta обрезана до META_KEYS (раньше хранился весь JSON yt-dlp —
#       сотни КБ на видео, которые грузились при каждом поиске);
#   3 — btih из base32-ссылок приведён к hex (как у .torrent и hex-ссылок);
#   4 — пароли прокси убраны из params и текстов ошибок записей.
_SCHEMA_VERSION = 4

# Столбцы, появившиеся после первой версии таблицы (для баз user_version 0).
_COLUMNS_ADDED = {
    "thumbnail":    "ALTER TABLE downloads ADD COLUMN thumbnail BLOB",
    "meta":         "ALTER TABLE downloads ADD COLUMN meta TEXT",
    "content_hash": "ALTER TABLE downloads ADD COLUMN content_hash TEXT",
    "error_output": "ALTER TABLE downloads ADD COLUMN error_output TEXT",
    "file_path":    "ALTER TABLE downloads ADD COLUMN file_path TEXT",
}

# Ключи метаданных yt-dlp, которые приложение читает (имя, источник, плейлист).
META_KEYS = ("title", "fulltitle", "extractor", "extractor_key", "_type", "_is_playlist")


def trim_meta(meta: dict) -> dict:
    return {k: meta[k] for k in META_KEYS if k in meta}


_CREATE_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_downloads_status       ON downloads (status);",
    "CREATE INDEX IF NOT EXISTS idx_downloads_url          ON downloads (url);",
    "CREATE INDEX IF NOT EXISTS idx_downloads_started_at   ON downloads (started_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_downloads_content_hash ON downloads (content_hash);",
]

_INSERT = """
INSERT OR IGNORE INTO downloads (task_id, url, source, status, started_at, params, content_hash)
VALUES (:task_id, :url, :source, 'running', :started_at, :params, :content_hash);
"""

_UPDATE_FINISHED = """
UPDATE downloads
SET status = :status, finished_at = :finished_at,
    error_message = :error_message, error_output = :error_output,
    file_path = :file_path
WHERE task_id = :task_id;
"""

_UPDATE_STATUS = """
UPDATE downloads SET status = :status, finished_at = :finished_at WHERE task_id = :task_id;
"""

_UPDATE_STATUS_ONLY = """
UPDATE downloads SET status = :status WHERE task_id = :task_id;
"""

# Раздача не переживает перезапуск (процесс умер вместе с приложением) — на старте
# возвращаем «зависшие» seeding-записи в completed (контент-то скачан).
_FIX_STALE_SEEDING = "UPDATE downloads SET status = 'completed' WHERE status = 'seeding';"
# Загрузка, прерванная закрытием или аварией приложения (процесс убит), не «идёт
# вечно»: возвращаем её как незавершённую, чтобы её можно было возобновить.
_FIX_STALE_RUNNING = "UPDATE downloads SET status = 'incomplete' WHERE status = 'running';"

_UPDATE_THUMBNAIL = """
UPDATE downloads SET thumbnail = :thumbnail WHERE task_id = :task_id;
"""

_UPDATE_META = """
UPDATE downloads SET meta = :meta WHERE task_id = :task_id;
"""


def _casefold(value):
    return value.casefold() if isinstance(value, str) else value


# ── Репозиторий ───────────────────────────────────────────────────────────────

def _cutoff(days: int) -> float:
    """Граница «старше days дней». Срок ограничен (огромное значение из
    config.json переполняло бы вычисление и роняло запуск)."""
    return time.time() - min(days, HISTORY_KEEP_DAYS_MAX) * 86_400


class DownloadRepository:

    def __init__(self, db_path, bus: EventBus) -> None:
        # Строка: из AppPaths приходит Path, а к пути дописываются «-wal»/«-shm».
        self._db_path = str(db_path)
        self._bus     = bus
        self._log     = get_logger("db")
        # Проблема при открытии (kind, detail) — её показывает приложение после
        # старта: ("history_reset", куда отложена) или ("history_unavailable", путь).
        self.load_issue: tuple[str, str] | None = None
        self._session_db: str | None = None
        self._open()
        self._subscribe()

    # ── Инициализация ─────────────────────────────────────────────────────────

    def _open(self) -> None:
        """Открыть базу. Испорченная («file is not a database») не должна
        блокировать запуск: она откладывается рядом вместе с -wal/-shm, история
        начинается заново. Временные сбои (занято, нет доступа, диск полон —
        OperationalError) так не лечатся: исправную базу не откладываем."""
        try:
            self._init_db()
            return
        except sqlite3.DatabaseError as err:
            # Порча — ровно DatabaseError («not a database», «malformed»).
            # Подклассы — временный сбой (OperationalError: занято, нет
            # доступа) или ошибка нашей миграции (Integrity/Programming): с ними
            # исправную базу откладывать нельзя.
            if type(err) is not sqlite3.DatabaseError:
                raise
            self._log.exception("History database is corrupt: %s", self._db_path)
        try:
            backup = aside_path(self._db_path, "corrupt")    # backup/ папки данных
            os.replace(self._db_path, backup)
        except OSError:
            # Отложить нельзя — история этой сессии во временной базе; файл
            # пользователя не трогаем.
            self._log.warning("Could not move aside %s", self._db_path, exc_info=True)
            self.load_issue = ("history_unavailable", self._db_path)
            fd, self._db_path = tempfile.mkstemp(prefix="savemedia-session-", suffix=".db")
            os.close(fd)
            self._session_db = self._db_path      # удаляется при закрытии (dispose)
            self._init_db()
            return
        for suffix in ("-wal", "-shm"):             # старый WAL не накатится на новую базу
            try:
                os.replace(self._db_path + suffix, backup + suffix)
            except FileNotFoundError:
                pass
            except OSError:
                self._log.warning("Could not move aside %s%s", self._db_path, suffix,
                                  exc_info=True)
        self.load_issue = ("history_reset", backup)
        self._init_db()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.execute(_CREATE_TABLE)            # новая база — сразу полная схема
            if version < 1:
                # Базовая линия: недостающие столбцы — один раз, а не попытка
                # ALTER на каждом старте (раньше падала и глушилась).
                existing = {row[1] for row in conn.execute("PRAGMA table_info(downloads)")}
                for column, ddl in _COLUMNS_ADDED.items():
                    if column not in existing:
                        conn.execute(ddl)
            if version < 2:
                self._trim_stored_meta(conn)
            if version < 3:
                self._backfill_content_hash(conn)
            if version < 4:
                self._redact_stored_proxies(conn)
            if version < _SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            # Индексы — после столбцов: индекс по content_hash требует колонки.
            for idx in _CREATE_INDEXES:
                conn.execute(idx)
            conn.execute(_FIX_STALE_SEEDING)
            conn.execute(_FIX_STALE_RUNNING)

    def _trim_stored_meta(self, conn) -> None:
        """Миграция 2: обрезать сохранённый JSON yt-dlp до META_KEYS."""
        rows = conn.execute("SELECT task_id, meta FROM downloads WHERE meta IS NOT NULL").fetchall()
        for task_id, raw in rows:
            try:
                meta = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(meta, dict) and meta.keys() - set(META_KEYS):
                conn.execute("UPDATE downloads SET meta = ? WHERE task_id = ?",
                             (json.dumps(trim_meta(meta), ensure_ascii=False), task_id))

    def _redact_stored_proxies(self, conn) -> None:
        """Миграция 4: прежние версии хранили адрес прокси с паролем в params
        каждой записи, а старая маска оставляла хвост пароля с «@» в текстах
        ошибок. Плохой JSON — пропуск (как в _trim_stored_meta)."""
        rows = conn.execute("SELECT task_id, params, error_message, error_output "
                            "FROM downloads").fetchall()
        for task_id, raw, message, output in rows:
            try:
                params = json.loads(raw) if raw else None
            except (TypeError, ValueError):
                params = None
            new_raw = raw
            if isinstance(params, dict) and params.get("proxy_address"):
                params["proxy_address"] = redact_proxy(safe_str(params["proxy_address"]))
                new_raw = json.dumps(params, ensure_ascii=False)
            new_message = redact_url(message) if message else message
            new_output = redact_url(output) if output else output
            if (new_raw, new_message, new_output) != (raw, message, output):
                conn.execute("UPDATE downloads SET params = ?, error_message = ?, "
                             "error_output = ? WHERE task_id = ?",
                             (new_raw, new_message, new_output, task_id))

    def _backfill_content_hash(self, conn) -> None:
        """Миграции 1 и 3: content_hash всех magnet-записей — btih из URL, в hex
        и для base32-ссылок (раньше хранился как в ссылке). Новые записи
        получают его при вставке. .torrent не бэкфиллим — файла может уже не быть."""
        try:
            rows = conn.execute(
                "SELECT task_id, url FROM downloads WHERE url LIKE 'magnet:%'"
            ).fetchall()
            for task_id, url in rows:
                ch = magnet_btih(url)
                if ch:
                    conn.execute("UPDATE downloads SET content_hash = ? WHERE task_id = ?",
                                 (ch, task_id))
        except Exception:
            self._log.exception("content_hash backfill failed")

    def _subscribe(self) -> None:
        self._unsubs = [
            self._bus.on(DownloadStartedEvent,   self._on_started),
            self._bus.on(DownloadCompletedEvent, self._on_completed),
            self._bus.on(DownloadCancelledEvent, self._on_cancelled),
            self._bus.on(DownloadPausedEvent,    self._on_paused),
            self._bus.on(DownloadResumedEvent,   self._on_resumed),
            self._bus.on(DownloadSeedingEvent,   self._on_seeding),
            self._bus.on(SeedStoppedEvent,       self._on_seed_stopped),
            self._bus.on(AppClosingEvent,        lambda e: self.dispose()),
        ]

    def dispose(self) -> None:
        """Отписаться от всех событий шины. Вызывать при уничтожении объекта.
        Временная база сессии (своя база была испорчена и занята) удаляется."""
        for unsub in getattr(self, "_unsubs", []):
            unsub()
        if self._session_db:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(self._session_db + suffix)
                except OSError:
                    pass

    # ── Обработчики событий ───────────────────────────────────────────────────

    def _on_started(self, e: DownloadStartedEvent) -> None:
        snap = e.snapshot
        params_json = json.dumps(snap.to_params(), ensure_ascii=False)
        try:
            with self._connect() as conn:
                conn.execute(_INSERT, {
                    "task_id":      e.task_id,
                    "url":          snap.url,
                    "source":       e.source,
                    "started_at":   time.time(),
                    "params":       params_json,
                    "content_hash": e.content_key or None,
                })
        except Exception:
            self._log.exception("Failed to insert download record: %s", e.task_id)

    def _on_completed(self, e: DownloadCompletedEvent) -> None:
        self._finish(e.task_id, "completed" if e.success else "failed",
                     None if e.success else e.message,
                     None if e.success else (e.output_tail or None),
                     (e.file_path or None) if e.success else None)

    def _on_cancelled(self, e: DownloadCancelledEvent) -> None:
        self._finish(e.task_id, "cancelled", None)

    def _on_paused(self, e: DownloadPausedEvent) -> None:
        # 'incomplete' — приостановлено, не финал: finished_at не ставим.
        self._set_status(e.task_id, "incomplete", finished_at=None)

    def _on_resumed(self, e: DownloadResumedEvent) -> None:
        self._set_status(e.task_id, "running", finished_at=None)

    def _on_seeding(self, e: DownloadSeedingEvent) -> None:
        # Раздача: только статус, finished_at не трогаем (запись была completed).
        self._set_status_only(e.task_id, "seeding")

    def _on_seed_stopped(self, e: SeedStoppedEvent) -> None:
        # Конец раздачи — снова 'completed'; file_path и finished_at загрузки
        # не трогаем: следующая раздача ищет контент по сохранённому пути.
        self._set_status_only(e.task_id, "completed")

    def _set_status_only(self, task_id: str, status: str) -> None:
        try:
            with self._connect() as conn:
                conn.execute(_UPDATE_STATUS_ONLY, {"task_id": task_id, "status": status})
        except Exception:
            self._log.exception("Failed to set status %s for %s", status, task_id)

    def _set_status(self, task_id: str, status: str, finished_at: Optional[float]) -> None:
        try:
            with self._connect() as conn:
                conn.execute(_UPDATE_STATUS, {
                    "task_id": task_id, "status": status, "finished_at": finished_at,
                })
        except Exception:
            self._log.exception("Failed to set status %s for %s", status, task_id)

    def _finish(self, task_id: str, status: str, error: Optional[str],
                error_output: Optional[str] = None,
                file_path: Optional[str] = None) -> None:
        try:
            with self._connect() as conn:
                conn.execute(_UPDATE_FINISHED, {
                    "task_id":       task_id,
                    "status":        status,
                    "finished_at":   time.time(),
                    "error_message": error,
                    "error_output":  error_output,
                    "file_path":     file_path,
                })
        except Exception:
            self._log.exception("Failed to update download record: %s", task_id)

    # ── Публичный API ─────────────────────────────────────────────────────────

    def search(self, text: str, status: Optional[str] = None,
               limit: int = 200) -> List[DownloadRecord]:
        """Записи, где text встречается (без учёта регистра, и для кириллицы)
        в URL, названии или тексте ошибки. Фильтрует SQLite: в Python приходят
        только совпавшие строки, без разбора JSON всей истории."""
        query = ("SELECT * FROM downloads WHERE instr(casefold("
                 "url || ' ' || coalesce(error_message, '') || ' ' || "
                 "CASE WHEN json_valid(meta) THEN "
                 "coalesce(json_extract(meta, '$.title'), '') || ' ' || "
                 "coalesce(json_extract(meta, '$.fulltitle'), '') ELSE '' END"
                 "), ?) > 0")
        params: list = [text.strip().casefold()]
        if status:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY started_at DESC LIMIT ?"
        params.append(limit)
        return self._fetch(query, params)

    def get_history(self, limit: int = 100,
                    status: Optional[str] = None) -> List[DownloadRecord]:
        query  = "SELECT * FROM downloads"
        params: list = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY started_at DESC LIMIT ?"
        params.append(limit)
        return self._fetch(query, params)

    def get(self, task_id: str) -> Optional[DownloadRecord]:
        """Запись по task_id (для уведомлений: имя из meta.title)."""
        rows = self._fetch("SELECT * FROM downloads WHERE task_id = ?", [task_id])
        return rows[0] if rows else None

    def find_completed(self, url: str, content_key: str = "") -> Optional[DownloadRecord]:
        """Самая свежая УСПЕШНО завершённая загрузка того же контента (для
        предупреждения о повторе); раздаваемая — тоже скачана. Незавершённые и
        ошибочные не считаются.

        С ключом контента от провайдера (magnet btih, .torrent infohash) ищем по
        ИНДЕКСИРОВАННОЙ колонке content_hash — поэтому magnet и .torrent одного
        торрента распознаются как один контент. Иначе — точное совпадение URL."""
        if content_key:
            where, param = "content_hash = ?", content_key
        else:
            where, param = "url = ?", url
        rows = self._fetch(
            f"SELECT * FROM downloads WHERE {where} AND status IN ('completed', 'seeding') "
            "ORDER BY started_at DESC LIMIT 1",
            [param]
        )
        return rows[0] if rows else None

    def get_stats(self) -> dict:
        try:
            with self._connect() as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute("""
                    SELECT
                        COUNT(*)                                       AS total,
                        SUM(status = 'completed')                      AS completed,
                        SUM(status = 'failed')                         AS failed,
                        SUM(status = 'cancelled')                      AS cancelled,
                        AVG(CASE WHEN finished_at IS NOT NULL
                            THEN finished_at - started_at END)         AS avg_duration_sec
                    FROM downloads
                """).fetchone()
                return dict(row) if row else {}
        except Exception:
            self._log.exception("Failed to get download stats")
            return {}

    def save_thumbnail(self, task_id: str, data: bytes) -> None:
        """Сохранить JPEG-байты thumbnail в БД."""
        try:
            with self._connect() as conn:
                conn.execute(_UPDATE_THUMBNAIL, {"task_id": task_id, "thumbnail": data})
        except Exception:
            self._log.exception("Failed to save thumbnail: %s", task_id)

    def save_meta(self, task_id: str, meta: dict) -> None:
        """Сохранить JSON-метаданные из yt-dlp."""
        try:
            with self._connect() as conn:
                conn.execute(_UPDATE_META, {
                    "task_id": task_id,
                    # Только читаемые ключи: полный JSON yt-dlp — сотни КБ.
                    "meta":    json.dumps(trim_meta(meta), ensure_ascii=False),
                })
        except Exception:
            self._log.exception("Failed to save metadata: %s", task_id)

    def content_hashes(self) -> set[str] | None:
        """Ключи контента всех записей (для уборки сохранённых .torrent);
        None — прочитать не удалось."""
        try:
            with self._connect() as conn:
                rows = conn.execute("SELECT DISTINCT content_hash FROM downloads "
                                    "WHERE content_hash != ''").fetchall()
        except Exception:
            self._log.exception("Failed to read content hashes")
            return None
        return {safe_str(row[0]).lower() for row in rows}

    def delete(self, task_id: str) -> str:
        """Удалить запись из истории. Возвращает её content_hash ('' — нет или
        не удалось): по нему убирается сохранённый .torrent."""
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT content_hash FROM downloads WHERE task_id = ?",
                                   (task_id,)).fetchone()
                conn.execute("DELETE FROM downloads WHERE task_id = ?", (task_id,))
            return safe_str(row[0]) if row and row[0] else ""
        except Exception:
            self._log.exception("Failed to delete download record: %s", task_id)
            return ""

    # Что удаляет purge_older_than (и считает count_older_than) — одно условие.
    _PURGEABLE = ("WHERE status IN ('completed', 'failed', 'cancelled') "
                  "AND IFNULL(finished_at, started_at) < ?")

    def count_older_than(self, days: int) -> int:
        """Сколько записей удалит purge_older_than(days) — для подтверждения."""
        if days <= 0:
            return 0
        try:
            with self._connect() as conn:
                return conn.execute(f"SELECT COUNT(*) FROM downloads {self._PURGEABLE}",
                                    (_cutoff(days),)).fetchone()[0]
        except Exception:
            self._log.exception("History count failed")
            return 0

    def purge_older_than(self, days: int) -> list[str]:
        """Удалить ФИНАЛЬНЫЕ записи (completed/failed/cancelled) старше days дней.
        Возобновляемые статусы (incomplete) и активные (running/seeding) не
        трогаем независимо от возраста. days <= 0 — хранить всё. Возвращает
        content_hash каждой удалённой записи ('' — без него): по ним убираются
        сохранённые .torrent. Вызывается при старте и при смене настройки."""
        if days <= 0:
            return []
        cutoff = _cutoff(days)
        try:
            with self._connect() as conn:
                rows = conn.execute(f"SELECT content_hash FROM downloads {self._PURGEABLE}",
                                    (cutoff,)).fetchall()
                conn.execute(f"DELETE FROM downloads {self._PURGEABLE}", (cutoff,))
            if rows:
                self._log.info("History purge: removed %d records older than %d days",
                               len(rows), days)
            return [safe_str(row[0]) if row[0] else "" for row in rows]
        except Exception:
            self._log.exception("History purge failed")
            return []

    # ── Приватное ─────────────────────────────────────────────────────────────

    def _fetch(self, query: str, params: list) -> List[DownloadRecord]:
        try:
            with self._connect() as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(query, params).fetchall()
                return [DownloadRecord(**dict(r)) for r in rows]
        except Exception:
            self._log.exception("Failed to fetch download records")
            return []

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(self._db_path, timeout=5)
        # LIKE/lower() в SQLite не знают регистр кириллицы — для поиска своя функция.
        conn.create_function("casefold", 1, _casefold, deterministic=True)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
