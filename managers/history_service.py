"""
HistoryService — фасад истории загрузок для экранов.

Экраны не обращаются к репозиторию и менеджеру загрузок напрямую: операции
над записью, затрагивающие живую задачу, — здесь (удалить запись идущей
раздачи = сначала остановить процесс, иначе он работал бы до выхода).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from managers.download_manager import DownloadManager
    from managers.download_repository import DownloadRepository


class HistoryService:

    def __init__(self, db: "DownloadRepository", dm: "DownloadManager") -> None:
        self._db = db
        self._dm = dm

    def search(self, text: str, status: str | None = None,
               limit: int = 200) -> list:
        """Пустой запрос — последние записи; иначе поиск (см. DownloadRepository.search)."""
        if not text.strip():
            return self._db.get_history(limit=limit, status=status)
        return self._db.search(text, status=status, limit=limit)

    def delete_record(self, task_id: str) -> None:
        """Удалить запись; живую задачу (загрузка, пауза, раздача) — остановить."""
        self._dm.cancel(task_id)        # не активна — ничего не делает
        self._db.delete(task_id)
