"""
managers/thumbnails.py — фоновое получение превью и метаданных загрузки.

Раньше эта логика жила в MainScreen (экран сам создавал YtDlpProvider, ходил в
сеть и писал в репозиторий). Сервис локализует её на сервисном слое:

  • качает превью/метаданные провайдером загрузки (SUPPORTS_METADATA),
    пишет их в DownloadRepository;
  • о готовой картинке сообщает шиной (ThumbnailReadyEvent) — экран лишь
    подписан и рисует, без знания, откуда превью взялось.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app_logging import get_logger
from events import AppClosingEvent, EventBus, ThumbnailReadyEvent

if TYPE_CHECKING:
    from managers.download_repository import DownloadRepository
    from managers.providers import ProviderRegistry
    from managers.snapshot import DownloadSnapshot
    from state import AppState


class ThumbnailService:

    def __init__(self, providers: "ProviderRegistry", bus: EventBus,
                 db: "DownloadRepository | None", state: "AppState") -> None:
        """providers — общий с загрузками реестр (с тем же ToolResolver): иначе
        метаданные запрашивал бы не тот yt-dlp, что выбран проверкой инструментов."""
        self._providers = providers
        self._bus      = bus
        self._db       = db
        self._state    = state
        self._log      = get_logger("app")
        # Идущие запросы превью: при закрытии отменяем — run_process убьёт
        # дерево yt-dlp/deno, иначе они переживали бы приложение.
        self._tasks: set[asyncio.Task] = set()
        bus.on(AppClosingEvent, self._cancel_all)

    def _cancel_all(self, _e: object = None) -> None:
        for task in list(self._tasks):
            task.cancel()

    async def fetch(self, task_id: str, snapshot: "DownloadSnapshot", tool: str) -> None:
        """Получить превью и метаданные, сохранить в БД и оповестить шину.
        Сеть и авторизация — из снимка загрузки. Ошибки не фатальны: загрузка
        идёт независимо от превью."""
        url = snapshot.url
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            provider = self._providers.create(tool)
            exe = provider.resolve_exe()
            if not exe:
                return
            to = self._state.timeouts
            thumb_data, meta = await provider.fetch_thumbnail(
                exe, snapshot,
                connect_timeout=to.thumbnail_connect, read_timeout=to.thumbnail_read,
                meta_timeout=to.thumbnail_meta)
            if self._db is not None:
                if thumb_data:
                    self._db.save_thumbnail(task_id, thumb_data)
                if meta:
                    self._db.save_meta(task_id, meta)
            if thumb_data:
                self._bus.emit(ThumbnailReadyEvent(task_id=task_id, data=thumb_data))
        except Exception:
            self._log.warning("Failed to fetch thumbnail for %s", url, exc_info=True)
        finally:
            self._tasks.discard(task)
