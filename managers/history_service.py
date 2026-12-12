"""
HistoryService — фасад истории загрузок для экранов.

Экраны не обращаются к репозиторию и менеджеру загрузок напрямую: операции
над записью, затрагивающие живую задачу, — здесь (удалить запись идущей
раздачи = сначала остановить процесс, иначе он работал бы до выхода).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable

from config.constants import OPENABLE_EXTENSIONS

if TYPE_CHECKING:
    from managers.download_manager import DownloadManager
    from managers.download_repository import DownloadRepository
    from managers.models import DownloadRecord


@dataclass(frozen=True)
class RecordActions:
    """Какие действия доступны записи истории — правила домена, экран лишь
    рисует кнопки по ним."""
    resume:  str | None = None    # "resume" — докачать незавершённую, "retry" — повторить
    seed:    str | None = None    # "start" — раздать завершённый торрент, "stop" — остановить
    # Раздать нельзя: путь результата неизвестен — aria2 искал бы контент в
    # папке загрузки и при совпадении имён писал бы в чужой файл.
    seed_needs_path: bool = False
    open_file: bool = False       # файл результата на месте и не исполняемый
    # Идущую загрузку или раздачу сначала останавливают — удаление записи из-под
    # живого процесса оставляло бы его работать.
    delete:  bool = True
    details: bool = False         # сохранён хвост вывода упавшего процесса

_RESUME = {"incomplete": "resume", "failed": "retry", "cancelled": "retry"}


def _openable(path: str) -> bool:
    """Открыть ассоциацией можно только медиа и документы (OPENABLE_EXTENSIONS).
    Файл без расширения — нет: Windows запустила бы одноимённую программу
    рядом. Папку решает is_dir (в имени торрента бывают точки)."""
    return os.path.splitext(path)[1].lower() in OPENABLE_EXTENSIONS


class HistoryService:

    def __init__(self, db: "DownloadRepository", dm: "DownloadManager",
                 torrents_dir: str = "") -> None:
        self._db = db
        self._dm = dm
        # Сохранённые .torrent раздаваемых записей (AppPaths.torrents_dir).
        self._torrents_dir = torrents_dir

    def search(self, text: str, status: str | None = None,
               limit: int = 200) -> list:
        """Пустой запрос — последние записи; иначе поиск (см. DownloadRepository.search)."""
        if not text.strip():
            return self._db.get_history(limit=limit, status=status)
        return self._db.search(text, status=status, limit=limit)

    def delete_record(self, task_id: str) -> None:
        """Удалить запись; живую задачу (загрузка, пауза, раздача) — остановить."""
        self._dm.cancel(task_id)        # не активна — ничего не делает
        self.prune_torrents([self._db.delete(task_id)])

    def get(self, task_id: str) -> "DownloadRecord | None":
        return self._db.get(task_id)

    def stats(self) -> dict:
        """Сводка для заголовка истории (всего, успешно, ошибок, средняя длительность)."""
        return self._db.get_stats()

    @staticmethod
    def actions(rec: "DownloadRecord", file_exists: bool, is_dir: bool = False) -> RecordActions:
        """Действия записи; file_exists/is_dir — есть ли rec.file_path на диске и
        папка ли это (проверяет вызывающий, пачкой и вне UI-потока: probe_paths)."""
        status = rec.status
        torrent_done = status == "completed" and bool(rec.content_hash)
        return RecordActions(
            resume=_RESUME.get(status),
            seed="stop" if status == "seeding" else "start" if torrent_done else None,
            seed_needs_path=torrent_done and not rec.file_path,
            open_file=(status == "completed" and bool(rec.file_path) and file_exists
                       and (is_dir or _openable(rec.file_path))),
            delete=status not in ("running", "seeding"),
            details=status == "failed" and bool(rec.error_output),
        )

    @staticmethod
    def probe_paths(paths: Iterable[str]) -> dict[str, str]:
        """Какие из путей есть на диске: путь → "file" или "dir" (папка
        многофайлового торрента). Блокирующая (сетевой диск, спящий HDD) —
        звать через asyncio.to_thread."""
        found: dict[str, str] = {}
        for path in paths:
            if path and os.path.exists(path):
                found[path] = "dir" if os.path.isdir(path) else "file"
        return found

    def count_older_than(self, keep_days: int) -> int:
        """Сколько записей удалит purge_older_than(keep_days)."""
        return self._db.count_older_than(keep_days)

    def purge_older_than(self, keep_days: int) -> None:
        """Удалить финальные записи старше keep_days (0 — хранить всё)."""
        self.prune_torrents(self._db.purge_older_than(keep_days))

    def prune_torrents(self, hashes: Iterable[str]) -> None:
        """Убрать сохранённые .torrent удалённых записей (hashes — их
        content_hash), если на них не ссылается другая запись. Только их, а не
        «всё, чего не знает база»: после сброса испорченной истории новая база
        пуста — и стёрла бы .torrent всех прежних записей (R131)."""
        folder = self._torrents_dir
        gone = {h.lower() for h in hashes if h}
        if not folder or not gone:
            return
        known = self._db.content_hashes()
        if known is None:            # история не прочиталась — ничего не трогаем
            return
        for content in gone - known:
            try:
                os.remove(os.path.join(folder, f"{content}.torrent"))
            except OSError:
                pass      # нет или занят
