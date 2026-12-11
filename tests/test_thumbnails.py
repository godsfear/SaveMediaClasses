"""ThumbnailService: запрос превью отменяется при закрытии приложения."""

import asyncio

from types import SimpleNamespace
from events import AppClosingEvent, EventBus
from managers.snapshot import DownloadSnapshot
from managers.thumbnails import ThumbnailService
from state import AppState


def test_app_closing_cancels_running_thumbnail_fetch(tmp_path, monkeypatch):
    cancelled = []

    class SlowProvider:
        def __init__(self, *args):
            pass

        def resolve_exe(self):
            return "yt-dlp.exe"

        async def fetch_thumbnail(self, *args, **kwargs):
            try:
                await asyncio.sleep(60)          # «висящий» yt-dlp
            except asyncio.CancelledError:
                cancelled.append(True)           # здесь run_process убил бы дерево
                raise

    bus = EventBus()
    service = ThumbnailService(providers=SimpleNamespace(create=lambda key: SlowProvider()),
                               bus=bus, db=None, state=AppState())

    async def scenario():
        task = asyncio.ensure_future(
            service.fetch("t1", DownloadSnapshot.from_params("https://youtu.be/x", {}), "yt-dlp"))
        await asyncio.sleep(0.05)
        bus.emit(AppClosingEvent())
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()

    asyncio.run(scenario())
    assert cancelled == [True]
