"""
managers/models.py — модели данных, которые видят экраны.

Отдельно от репозитория: экран истории работает с записями, не импортируя
слой хранения (SQLite).
"""

import json
from typing import Any, Dict, Optional

from config import download_display_name


class DownloadRecord:
    """
    Запись из БД. params и meta десериализуются в dict при создании.
    """
    __slots__ = (
        "task_id", "url", "source", "status",
        "started_at", "finished_at", "error_message",
        "params", "thumbnail", "meta", "content_hash", "error_output", "file_path",
    )

    def __init__(self, params: str = "{}", thumbnail: Optional[bytes] = None,
                 meta: Optional[str] = None, content_hash: Optional[str] = None,
                 error_output: Optional[str] = None, file_path: Optional[str] = None,
                 **kwargs):
        for k, v in kwargs.items():
            if k in self.__slots__:
                setattr(self, k, v)
        self.error_output: str = error_output or ""
        self.file_path:    str = file_path or ""
        try:
            self.params: Dict[str, Any] = json.loads(params) if isinstance(params, str) else params
        except (json.JSONDecodeError, TypeError):
            self.params = {}
        self.thumbnail: Optional[bytes] = thumbnail
        self.content_hash: Optional[str] = content_hash
        try:
            self.meta: Optional[Dict[str, Any]] = json.loads(meta) if isinstance(meta, str) else meta
        except (json.JSONDecodeError, TypeError):
            self.meta = None

    @property
    def display_name(self) -> str:
        """Человекочитаемое имя: заголовок из метаданных, иначе из URL."""
        meta = self.meta or {}
        return (meta.get("title") or meta.get("fulltitle")
                or download_display_name(self.url) or self.url)

    def __repr__(self) -> str:
        return f"<DownloadRecord {self.task_id[:8]}… {self.status} {self.url[:40]}>"
