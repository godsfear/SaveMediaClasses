"""
ConfigPersister — когда записывать конфиг на диск (дебаунс + немедленный flush).

Что именно записать, решает вызывающий (функция write): ConfigPersister отвечает
только за момент. Правка hex-цвета шлёт SettingsChangedEvent на каждый символ —
файл пишется после паузы тишины; при закрытии приложения — сразу (flush).

task_runner — планировщик корутин (в приложении page.run_task); возвращает
future с done()/cancel() — подходят и asyncio.Task, и concurrent.futures.Future.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable


class ConfigPersister:

    def __init__(self, write: Callable[[], None],
                 task_runner: Callable[..., Any], delay: float) -> None:
        self._write = write
        self._task_runner = task_runner
        self._delay = delay
        self._pending: Any = None

    def schedule(self, _event: object = None) -> None:
        """Записать после паузы тишины; новая правка переносит запись."""
        self._cancel_pending()
        self._pending = self._task_runner(self._write_later)

    def flush(self, _event: object = None) -> None:
        """Записать сейчас (закрытие приложения); отложенная запись отменяется."""
        self._cancel_pending()
        self._write()

    async def _write_later(self) -> None:
        await asyncio.sleep(self._delay)
        self._write()

    def _cancel_pending(self) -> None:
        task = self._pending
        if task is not None and not task.done():
            task.cancel()
        self._pending = None
