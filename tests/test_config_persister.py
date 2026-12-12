"""ConfigPersister: дебаунс записи конфига и немедленный flush при закрытии."""

import asyncio

from i18n import Locale
from managers.config_persister import ConfigPersister

# Запас на дрожание цикла на CI (таймер Windows ~15,6 мс): между правками
# STEP, до проверки «ещё не записано» проходит ~STEP — много меньше DELAY.
DELAY = 0.5
STEP = 0.02


def _persister(writes: list) -> ConfigPersister:
    return ConfigPersister(lambda: writes.append(1) or True,
                           task_runner=lambda fn: asyncio.ensure_future(fn()),
                           delay=DELAY)


def test_burst_of_changes_writes_once_after_quiet_period():
    async def scenario():
        writes = []
        p = _persister(writes)
        for _ in range(5):              # посимвольная правка hex-цвета
            p.schedule()
            await asyncio.sleep(STEP)
        assert writes == []             # пауза тишины ещё не наступила
        await asyncio.sleep(DELAY * 1.5)
        assert writes == [1]

    asyncio.run(scenario())


def test_flush_writes_now_and_cancels_pending():
    async def scenario():
        writes = []
        p = _persister(writes)
        p.schedule()
        p.flush()                       # закрытие приложения
        assert writes == [1]
        await asyncio.sleep(DELAY * 1.5)
        assert writes == [1]            # отложенная запись не продублировала

    asyncio.run(scenario())


def test_flush_without_pending_writes_once():
    writes = []
    _persister(writes).flush()
    assert writes == [1]


# ── Связка сохранения и сбой записи (план 3, шаг 7.4) ────────────────────────

def _wired(tmp_path, monkeypatch=None):
    import asyncio

    from events import AppClosingEvent, EventBus, SettingsChangedEvent
    from managers.config_manager import ConfigManager
    from managers.config_persister import wire_persistence
    from state import RuntimeCache
    bus, failures, tasks = EventBus(), [], []
    mgr = ConfigManager(tmp_path / "config.json", languages=Locale)
    state = mgr.load()
    persister = wire_persistence(bus, mgr, state, RuntimeCache(),
                                 task_runner=lambda fn: tasks.append(fn), delay=0,
                                 on_failure=failures.append)
    closed = []

    def change_and_close():
        state.download_tool = "aria2c"
        bus.emit(SettingsChangedEvent())
        assert tasks                                       # запись отложена
        closed.append(persister.flush())                   # закрытие — сразу (WindowController)
        bus.emit(AppClosingEvent())                        # второй записи нет
        asyncio.run(tasks[-1]())                           # отменённая запись не вредит
    change_and_close.closed = closed
    return mgr, failures, change_and_close


def test_change_then_close_writes_the_config(tmp_path):
    import json
    mgr, failures, change_and_close = _wired(tmp_path)
    change_and_close()
    saved = json.loads(open(mgr.config_file, encoding="utf-8").read())
    assert saved["settings"]["download_tool"] == "aria2c" and failures == []
    assert change_and_close.closed == [True]


def test_failed_write_is_reported_once(tmp_path):
    """config.json только для чтения: правки сессии не теряются молча —
    одно сообщение за сессию, .tmp не остаётся."""
    import os
    import stat
    mgr, failures, change_and_close = _wired(tmp_path)
    open(mgr.config_file, "w", encoding="utf-8").write("{}")
    os.chmod(mgr.config_file, stat.S_IREAD)
    try:
        change_and_close()
        change_and_close()
    finally:
        os.chmod(mgr.config_file, stat.S_IWRITE | stat.S_IREAD)
    assert failures == [str(mgr.config_file)]             # отложенная запись — сообщение
    assert change_and_close.closed == [False, False]      # выход — решает WindowController
    assert not os.path.exists(f"{mgr.config_file}.tmp")
