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


def wire_persistence(bus, config_mgr, state, cache, *, task_runner: Callable[..., Any],
                     delay: float, on_failure: Callable[[str], None]) -> ConfigPersister:
    """Связка сохранения настроек приложения: SettingsChangedEvent — отложенная
    запись, AppClosingEvent — немедленная (подписываться ПОСЛЕДНИМ: до неё
    закрытие успевает сохранить окно и остановить загрузки). Первый сбой
    записи config.json за сессию — on_failure(путь): правки не теряются молча."""
    from events import AppClosingEvent, SettingsChangedEvent
    reported = False

    def write() -> None:
        nonlocal reported
        ok = config_mgr.save(state)
        config_mgr.save_cache(cache)      # кэш — не настройки: сбой только в лог
        if not ok and not reported:
            reported = True
            on_failure(str(config_mgr.config_file))

    persister = ConfigPersister(write, task_runner, delay)
    bus.on(SettingsChangedEvent, persister.schedule)
    bus.on(AppClosingEvent, persister.flush)
    return persister
