"""
ConfigPersister — когда записывать конфиг на диск (дебаунс + немедленный flush).

Что именно записать, решает вызывающий (функция write → успех): ConfigPersister
отвечает только за момент. Правка hex-цвета шлёт SettingsChangedEvent на каждый
символ — файл пишется после паузы тишины; при закрытии приложения — сразу
(flush, его итог решает WindowController: окно не закрывается молча с потерей
настроек). Сбой отложенной записи — on_failure.

task_runner — планировщик корутин (в приложении page.run_task); возвращает
future с done()/cancel() — подходят и asyncio.Task, и concurrent.futures.Future.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable


class ConfigPersister:

    def __init__(self, write: Callable[[], bool],
                 task_runner: Callable[..., Any], delay: float,
                 on_failure: Callable[[], None] | None = None) -> None:
        self._write = write
        self._task_runner = task_runner
        self._delay = delay
        self._on_failure = on_failure
        self._pending: Any = None

    def schedule(self, _event: object = None) -> None:
        """Записать после паузы тишины; новая правка переносит запись."""
        self._cancel_pending()
        self._pending = self._task_runner(self._write_later)

    def flush(self) -> bool:
        """Записать сейчас (закрытие приложения); отложенная запись отменяется.
        False — не записано: сообщает вызывающий."""
        self._cancel_pending()
        return self._write()

    async def _write_later(self) -> None:
        await asyncio.sleep(self._delay)
        if not self._write() and self._on_failure is not None:
            self._on_failure()

    def _cancel_pending(self) -> None:
        task = self._pending
        if task is not None and not task.done():
            task.cancel()
        self._pending = None


def wire_persistence(bus, config_mgr, state, cache, *, task_runner: Callable[..., Any],
                     delay: float, on_failure: Callable[[str], None]) -> ConfigPersister:
    """Связка сохранения настроек приложения: SettingsChangedEvent — отложенная
    запись; при закрытии — persister.flush() из WindowController ДО
    AppClosingEvent (сбой — окно не закрывается молча, загрузки ещё живы).
    Первый сбой отложенной записи config.json за сессию — on_failure(путь):
    правки не теряются молча."""
    from events import SettingsChangedEvent
    reported = False

    def write() -> bool:
        ok = config_mgr.save(state)
        config_mgr.save_cache(cache)      # кэш — не настройки: сбой только в лог
        return ok

    def report() -> None:
        nonlocal reported
        if not reported:
            reported = True
            on_failure(str(config_mgr.config_file))

    persister = ConfigPersister(write, task_runner, delay, report)
    bus.on(SettingsChangedEvent, persister.schedule)
    return persister
