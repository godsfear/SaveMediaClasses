"""ConfigPersister: дебаунс записи конфига и немедленный flush при закрытии."""

import asyncio

from managers.config_persister import ConfigPersister

DELAY = 0.05


def _persister(writes: list) -> ConfigPersister:
    return ConfigPersister(lambda: writes.append(1),
                           task_runner=lambda fn: asyncio.ensure_future(fn()),
                           delay=DELAY)


def test_burst_of_changes_writes_once_after_quiet_period():
    async def scenario():
        writes = []
        p = _persister(writes)
        for _ in range(5):              # посимвольная правка hex-цвета
            p.schedule()
            await asyncio.sleep(DELAY / 5)
        assert writes == []             # пауза тишины ещё не наступила
        await asyncio.sleep(DELAY * 2)
        assert writes == [1]

    asyncio.run(scenario())


def test_flush_writes_now_and_cancels_pending():
    async def scenario():
        writes = []
        p = _persister(writes)
        p.schedule()
        p.flush()                       # закрытие приложения
        assert writes == [1]
        await asyncio.sleep(DELAY * 2)
        assert writes == [1]            # отложенная запись не продублировала

    asyncio.run(scenario())


def test_flush_without_pending_writes_once():
    writes = []
    _persister(writes).flush()
    assert writes == [1]
