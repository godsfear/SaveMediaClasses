"""Тесты DownloadManager: слоты параллельности и жизненный цикл попыток."""

import asyncio
import os
from dataclasses import replace

import pytest

from config import DEFAULT_MAX_PARALLEL, MAX_PARALLEL_CEILING
from events import (
    AppClosingEvent, DownloadCancelledEvent, DownloadCompletedEvent, DownloadSeedingEvent,
    DownloadStartedEvent, EventBus, SeedStoppedEvent, SettingsChangedEvent,
)
from managers.download_manager import DownloadManager
from managers.snapshot import DownloadSnapshot
from tests.fakes import FakeProvider, FakeRegistry


def make_dm(limit_fn=None, bus=None):
    return DownloadManager(
        providers=FakeRegistry({}),
        bus=bus or EventBus(),
        task_runner=lambda *a: None,
        max_parallel=limit_fn,
    )


def test_max_parallel_default_and_clamp():
    assert make_dm().max_parallel == DEFAULT_MAX_PARALLEL
    assert make_dm(lambda: 0).max_parallel == 1                     # нижний кламп
    assert make_dm(lambda: 9999).max_parallel == MAX_PARALLEL_CEILING
    assert make_dm(lambda: "abc").max_parallel == DEFAULT_MAX_PARALLEL  # мусор → дефолт
    assert make_dm(lambda: 3).max_parallel == 3


def test_at_capacity_uses_dynamic_limit():
    limit = {"n": 2}
    dm = make_dm(lambda: limit["n"])
    assert dm.at_capacity is False          # активных нет
    limit["n"] = 1
    assert dm.max_parallel == 1             # лимит перечитан на лету


def test_slot_waiting_respects_limit_increase():
    """Задача ждёт слот; увеличение лимита + SettingsChangedEvent её пропускает."""
    async def scenario():
        limit = {"n": 1}
        bus = EventBus()
        dm = make_dm(lambda: limit["n"], bus=bus)

        await dm._acquire_slot()
        assert dm._running == 1

        # Второй слот при лимите 1 не выдаётся
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(dm._acquire_slot()), timeout=0.05)

        # Подняли лимит в "настройках" — событие будит ожидающих
        limit["n"] = 2
        bus.emit(SettingsChangedEvent())
        await asyncio.wait_for(dm._acquire_slot(), timeout=0.5)
        assert dm._running >= 2

        dm._release_slot()
        dm._release_slot()

    asyncio.run(scenario())


def test_slot_released_frees_waiter():
    async def scenario():
        dm = make_dm(lambda: 1)
        await dm._acquire_slot()

        waiter = asyncio.ensure_future(dm._acquire_slot())
        await asyncio.sleep(0.01)
        assert not waiter.done()            # ждёт слот

        dm._release_slot()                  # освобождение пропускает ожидающего
        await asyncio.wait_for(waiter, timeout=0.5)
        assert dm._running == 1
        dm._release_slot()

    asyncio.run(scenario())


# ── Жизненный цикл попыток ────────────────────────────────────────────────────

def make_live_dm(providers, bus, limit=5):
    """Менеджер с настоящим планировщиком корутин (как page.run_task)."""
    return DownloadManager(
        providers=FakeRegistry(providers),
        bus=bus,
        task_runner=lambda fn, *args: asyncio.ensure_future(fn(*args)),
        max_parallel=lambda: limit,
    )


def _snap(url="https://ex.com/file.zip"):
    return DownloadSnapshot.from_params(url, {})


async def _tick():
    await asyncio.sleep(0.01)


def test_fast_pause_resume_never_runs_task_twice():
    """Resume до выхода убитого процесса: новая попытка ждёт прежнюю, итог один."""
    async def scenario():
        bus, done = EventBus(), []
        bus.on(DownloadCompletedEvent, done.append)
        provider = FakeProvider()
        dm = make_live_dm({"fake": provider}, bus)

        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)
        dm.resume(task_id)                  # прежний run ещё не вернулся
        await _tick()
        assert provider.runs == 1           # вторая попытка ждёт первую

        provider.release.set()              # процесс первой попытки вышел
        await _tick()
        assert provider.runs == 2 and provider.max_running == 1
        assert len(done) == 1 and done[0].success
        assert dm.active_count == 0

    asyncio.run(scenario())


def test_pause_while_waiting_for_slot_does_not_start_process():
    async def scenario():
        bus = EventBus()
        first, second = FakeProvider(), FakeProvider()
        dm = make_live_dm({"first": first, "second": second}, bus, limit=1)

        dm.add(_snap("https://ex.com/1.zip"), "first")
        waiting = dm.add(_snap("https://ex.com/2.zip"), "second")
        await _tick()
        dm.pause(waiting)                   # ждёт слот, процесса ещё нет
        first.release.set()
        await _tick()
        assert second.runs == 0 and dm.is_paused(waiting)

        dm.resume(waiting)
        second.release.set()
        await _tick()
        assert second.runs == 1 and dm.active_count == 0

    asyncio.run(scenario())


def test_build_command_error_finalizes_task():
    async def scenario():
        bus, done = EventBus(), []
        bus.on(DownloadCompletedEvent, done.append)
        dm = make_live_dm({"fake": FakeProvider(fail_build=True)}, bus)

        dm.add(_snap())
        await _tick()
        assert dm.active_count == 0 and not dm.is_active_url(_snap().url)
        assert len(done) == 1 and not done[0].success

    asyncio.run(scenario())


def test_app_closing_kills_processes_without_history_events():
    async def scenario():
        bus, done = EventBus(), []
        bus.on(DownloadCompletedEvent, done.append)
        provider = FakeProvider()
        dm = make_live_dm({"fake": provider}, bus)

        dm.add(_snap())
        await _tick()
        bus.emit(AppClosingEvent())
        assert provider.cancels == 1

        provider.release.set()
        await _tick()
        # Итог не пишется: запись 'running' станет 'incomplete' при следующем старте.
        assert done == []

    asyncio.run(scenario())


def test_history_record_is_created_on_accept():
    """INSERT истории — сразу в add(): meta и превью приходят раньше свободного слота."""
    bus, started = EventBus(), []
    bus.on(DownloadStartedEvent, started.append)
    dm = DownloadManager(FakeRegistry({"fake": FakeProvider}), bus, task_runner=lambda *a: None)

    task_id = dm.add(_snap())

    assert [e.task_id for e in started] == [task_id]


# ── Раздача ──────────────────────────────────────────────────────────────────
# Шаг 1.3 плана: конец раздачи — SeedStoppedEvent (не «загрузка завершена»),
# раздача не занимает слот параллельности.

def _seed_snap():
    return replace(_snap("magnet:?xt=urn:btih:abc"), seed=True)


def _collect(bus, *event_types):
    seen = []
    for et in event_types:
        bus.on(et, seen.append)
    return seen


def test_seed_stop_is_seed_stopped_not_completed_download():
    async def scenario():
        bus = EventBus()
        events = _collect(bus, DownloadSeedingEvent, SeedStoppedEvent,
                          DownloadCompletedEvent, DownloadCancelledEvent)
        provider = FakeProvider()
        dm = make_live_dm({"fake": provider}, bus)

        task_id = dm.add(_seed_snap())
        await _tick()
        dm.cancel(task_id)
        provider.rc = 1                      # taskkill: код ≠ 0, но это остановка
        provider.release.set()
        await _tick()

        assert [type(e) for e in events] == [DownloadSeedingEvent, SeedStoppedEvent]
        assert events[1].task_id == task_id and events[1].error == ""
        assert dm.has_running_processes() is False

    asyncio.run(scenario())


def test_seed_process_failure_reports_error():
    async def scenario():
        bus = EventBus()
        stopped = _collect(bus, SeedStoppedEvent)
        provider = FakeProvider()
        provider.rc = 3
        dm = make_live_dm({"fake": provider}, bus)

        dm.add(_seed_snap())
        await _tick()
        provider.release.set()               # процесс упал сам, без остановки
        await _tick()

        assert [e.error for e in stopped] == ["Exit code 3"]

    asyncio.run(scenario())


def test_seed_cancelled_before_start_is_not_a_cancelled_download():
    """Отмена раздачи до старта процесса не делает запись 'cancelled'
    (иначе «Повторить» перекачал бы весь торрент)."""
    async def scenario():
        bus = EventBus()
        events = _collect(bus, SeedStoppedEvent, DownloadCancelledEvent)
        provider = FakeProvider()
        dm = make_live_dm({"fake": provider}, bus)

        dm.cancel(dm.add(_seed_snap()))      # раньше, чем стартовала корутина
        await _tick()

        assert [type(e) for e in events] == [SeedStoppedEvent]
        assert provider.runs == 0

    asyncio.run(scenario())


def test_seeds_do_not_take_download_slots():
    async def scenario():
        bus = EventBus()
        seed, download = FakeProvider(), FakeProvider()
        dm = make_live_dm({"seed": seed, "dl": download}, bus, limit=1)

        dm.add(_seed_snap(), provider_key="seed")
        dm.add(replace(_seed_snap(), url="magnet:?xt=urn:btih:def"), provider_key="seed")
        await _tick()
        assert dm.at_capacity is False       # раздачи в лимит не входят
        assert dm.has_running_processes() is True

        dm.add(_snap(), provider_key="dl")
        await _tick()
        assert download.runs == 1            # загрузка стартовала сразу
        assert dm.at_capacity is True

        seed.release.set()
        download.release.set()
        await _tick()

    asyncio.run(scenario())


def test_active_temp_dirs_include_queued_tasks():
    """«Очистить временные папки» не удаляет докачку задачи в очереди."""
    async def scenario():
        bus = EventBus()
        running = FakeProvider()
        queued = FakeProvider()
        queued.temp_dir_for = lambda snap: f"C:/dl/.part/{snap.url[-1]}"
        dm = make_live_dm({"run": running, "q": queued}, bus, limit=1)
        dm.add(_snap("https://ex.com/a"), provider_key="run")
        await _tick()
        dm.add(_snap("https://ex.com/b"), provider_key="q")      # ждёт слот
        await _tick()
        assert queued.runs == 0
        assert "C:/dl/.part/b" in dm.active_temp_dirs()
        running.release.set()
        queued.release.set()
        await _tick()

    asyncio.run(scenario())


# ── Отмена и пауза на границах попытки (план 2, шаг 4.1) ──────────────────────

def test_cancel_of_task_waiting_for_slot_is_immediate():
    """Ждущая слота задача отменяется сразу: ровно одно событие, снята из
    активных, бегущая продолжает; процесс отменённой не запускается."""
    async def scenario():
        bus = EventBus()
        events = _collect(bus, DownloadCancelledEvent, DownloadCompletedEvent)
        running, waiting_p = FakeProvider(), FakeProvider()
        dm = make_live_dm({"run": running, "wait": waiting_p}, bus, limit=1)

        dm.add(_snap("https://ex.com/1.zip"), "run")
        waiting = dm.add(_snap("https://ex.com/2.zip"), "wait")
        await _tick()
        dm.cancel(waiting)
        assert [type(e).__name__ for e in events] == ["DownloadCancelledEvent"]
        assert not dm.is_active_url("https://ex.com/2.zip")
        assert running.runs == 1

        running.release.set()
        await _tick()
        assert waiting_p.runs == 0
        assert [type(e).__name__ for e in events] == ["DownloadCancelledEvent",
                                                      "DownloadCompletedEvent"]

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_successful_exit_wins_over_pause_or_cancel(action):
    """Процесс успел завершиться успешно (rc 0), пока шла пауза/отмена: файл
    готов — это завершение, а не 'incomplete' или 'cancelled'. observe_line
    видит вывод до конца (итоговый путь)."""
    async def scenario():
        bus = EventBus()
        events = _collect(bus, DownloadCancelledEvent, DownloadCompletedEvent)
        provider = FakeProvider()
        provider.lines = ["[Merger] Merging formats into \"C:/dl/v.mp4\""]
        dm = make_live_dm({"fake": provider}, bus)

        task_id = dm.add(_snap())
        await _tick()
        getattr(dm, action)(task_id)
        provider.release.set()              # rc 0
        await _tick()
        assert len(events) == 1 and isinstance(events[0], DownloadCompletedEvent)
        assert events[0].success
        assert not dm.is_paused(task_id) and dm.active_count == 0
        assert provider.observed == provider.lines

    asyncio.run(scenario())


def test_pause_then_cancel_before_exit_emits_one_cancel():
    async def scenario():
        bus = EventBus()
        events = _collect(bus, DownloadCancelledEvent, DownloadCompletedEvent)
        provider = FakeProvider()
        provider.rc = 1                     # процесс убит
        dm = make_live_dm({"fake": provider}, bus)

        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)
        dm.cancel(task_id)                  # процесс ещё не вышел
        provider.release.set()
        await _tick()
        assert [type(e).__name__ for e in events] == ["DownloadCancelledEvent"]
        assert dm.active_count == 0 and not dm.is_active_url(_snap().url)

    asyncio.run(scenario())


def test_cancel_of_paused_task_after_exit_is_immediate():
    async def scenario():
        bus = EventBus()
        events = _collect(bus, DownloadCancelledEvent, DownloadCompletedEvent)
        provider = FakeProvider()
        provider.rc = 1
        dm = make_live_dm({"fake": provider}, bus)

        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)
        provider.release.set()              # процесс вышел, задача ждёт resume
        await _tick()
        assert dm.is_paused(task_id) and events == []
        dm.cancel(task_id)
        assert [type(e).__name__ for e in events] == ["DownloadCancelledEvent"]
        assert dm.active_count == 0

    asyncio.run(scenario())


def test_cancel_while_new_attempt_waits_for_old_one_never_starts_process():
    """Пауза → «продолжить» (прежний процесс ещё выходит) → отмена: новая
    попытка не запускает процесс, событие отмены одно."""
    async def scenario():
        bus = EventBus()
        events = _collect(bus, DownloadCancelledEvent, DownloadCompletedEvent)
        provider = FakeProvider()
        provider.rc = 1
        dm = make_live_dm({"fake": provider}, bus)

        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)
        dm.resume(task_id)                  # новая попытка ждёт прежнюю
        dm.cancel(task_id)
        provider.release.set()
        await _tick()
        assert provider.runs == 1
        assert [type(e).__name__ for e in events] == ["DownloadCancelledEvent"]
        assert dm.active_count == 0

    asyncio.run(scenario())


def test_output_after_pause_is_still_logged_for_diagnostics():
    """Строки умирающего после паузы процесса попадают в хвост (диагностика),
    но не порождают событий UI."""
    async def scenario():
        bus = EventBus()
        events = _collect(bus, DownloadCancelledEvent, DownloadCompletedEvent)
        provider = FakeProvider()
        provider.rc = 1
        provider.lines = ["ERROR: interrupted by user"]
        dm = make_live_dm({"fake": provider}, bus)

        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)
        provider.release.set()
        await _tick()
        task = dm._active[task_id]
        assert list(task._tail) == ["ERROR: interrupted by user"]
        assert events == [] and dm.is_paused(task_id)

    asyncio.run(scenario())


def test_paused_task_is_not_parked_while_its_process_is_still_exiting():
    async def scenario():
        bus = EventBus()
        provider = FakeProvider()
        provider.rc = 1
        dm = make_live_dm({"fake": provider}, bus)

        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)                   # процесс ещё не вышел
        assert dm.drop(task_id) is False and dm.is_paused(task_id)
        provider.release.set()
        await _tick()
        assert dm.drop(task_id) is True and not dm.is_active_url(_snap().url)

    asyncio.run(scenario())


def test_status_readouts_are_throttled_for_downloads_too():
    """Строки-сводки без процента (застрявший magnet) — в лог и хвост не чаще
    раза в SEED_LOG_INTERVAL_SECONDS и у обычной загрузки, не только у раздачи."""
    class Readouts(FakeProvider):
        @classmethod
        def is_readout(cls, line):
            return line.startswith("[#")

    async def scenario():
        bus = EventBus()
        done = _collect(bus, DownloadCompletedEvent)
        provider = Readouts()
        provider.rc = 1
        provider.lines = ["[#a1 0B/0B CN:0]"] * 5 + ["ERROR: no peers"]
        dm = make_live_dm({"fake": provider}, bus)
        dm.add(_snap("magnet:?xt=urn:btih:abc"))
        await _tick()
        provider.release.set()
        await _tick()
        assert done[0].output_tail.splitlines() == ["[#a1 0B/0B CN:0]", "ERROR: no peers"]

    asyncio.run(scenario())


def test_output_tail_saved_to_history_has_no_proxy_password():
    async def scenario():
        bus = EventBus()
        done = _collect(bus, DownloadCompletedEvent)
        provider = FakeProvider()
        provider.rc = 1
        provider.lines = ["ERROR: proxy socks5://user:secret@h:1080 refused"]
        dm = make_live_dm({"fake": provider}, bus)
        dm.add(_snap("https://x/v"))
        await _tick()
        provider.release.set()
        await _tick()
        assert "secret" not in done[0].output_tail
        assert "socks5://***@h:1080" in done[0].output_tail

    asyncio.run(scenario())


def test_is_active_reports_live_tasks():
    async def scenario():
        provider = FakeProvider()
        dm = make_live_dm({"fake": provider}, EventBus())
        tid = dm.add(_snap("https://x/v"))
        assert dm.is_active(tid) and not dm.is_active("other")
        provider.release.set()
        await _tick()
        assert not dm.is_active(tid)

    asyncio.run(scenario())


def test_progress_after_resume_is_reported_even_if_it_did_not_move():
    """После «Продолжить» первая сводка докачки сообщается, даже если процент
    тот же, что до паузы: карточка снимает статус «Пауза» сразу, а не через
    1% прогресса (план 4, шаг 11.1; R67)."""
    from events import DownloadProgressEvent

    class Progressing(FakeProvider):
        """Каждая попытка сразу печатает 45% и ждёт release."""
        def parse_progress(self, attempt, line):
            return 0.45

        async def run(self, attempt, on_line, on_finish):
            on_line("45%")
            await super().run(attempt, on_line, on_finish)

    async def scenario():
        bus, progress = EventBus(), []
        bus.on(DownloadProgressEvent, progress.append)
        provider = Progressing()
        dm = make_live_dm({"fake": provider}, bus)
        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)
        provider.rc = 1                     # убитый паузой процесс
        provider.release.set()              # первая попытка вышла
        await _tick()
        provider.release.clear()
        provider.rc = 0
        dm.resume(task_id)
        await _tick()
        assert [e.pct for e in progress] == [0.45, 0.45]
        provider.release.set()
        await _tick()

    asyncio.run(scenario())


def test_attempt_creates_the_download_folder_off_the_event_loop(monkeypatch, tmp_path):
    """Папка загрузки на сетевом диске: makedirs не замораживает окно
    (план 4, шаг 11.3; R65)."""
    import threading
    import managers.download_manager as dm_module
    threads = []
    real = os.makedirs
    monkeypatch.setattr(dm_module.os, "makedirs",
                        lambda *a, **k: threads.append(threading.current_thread()) or real(*a, **k))

    async def scenario():
        provider = FakeProvider()
        dm = make_live_dm({"fake": provider}, EventBus())
        dm.add(DownloadSnapshot.from_params("https://ex.com/f.zip",
                                            {"download_path": str(tmp_path / "dl")}))
        await _tick()
        provider.release.set()
        await _tick()

    asyncio.run(scenario())
    assert threads and threading.main_thread() not in threads


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_pause_or_cancel_while_the_folder_is_created_starts_no_process(monkeypatch, tmp_path,
                                                                        action):
    """Пауза или отмена, пока создаётся папка загрузки (теперь в потоке),
    учитываются: процесс не запускается, отмена финализируется."""
    import threading
    import managers.download_manager as dm_module
    gate = threading.Event()
    monkeypatch.setattr(dm_module.os, "makedirs", lambda *a, **k: gate.wait(2))

    async def scenario():
        bus, cancelled = EventBus(), []
        bus.on(DownloadCancelledEvent, cancelled.append)
        provider = FakeProvider()
        dm = make_live_dm({"fake": provider}, bus)
        task_id = dm.add(DownloadSnapshot.from_params("https://ex.com/f.zip",
                                                      {"download_path": str(tmp_path)}))
        await _tick()
        getattr(dm, action)(task_id)
        gate.set()
        await _tick()
        assert provider.runs == 0
        assert len(cancelled) == (action == "cancel")

    asyncio.run(scenario())


def test_queued_tasks_start_in_the_order_they_were_added():
    """Характеризация перед шагом 13.1: без отмен очередь слотов — по
    порядку добавления."""
    async def scenario():
        providers = {key: FakeProvider() for key in ("a", "b", "c")}
        order = []
        for key, provider in providers.items():
            real = provider.run

            async def run(attempt, on_line, on_finish, _real=real, _key=key):
                order.append(_key)
                await _real(attempt, on_line, on_finish)
            provider.run = run
        dm = make_live_dm(providers, EventBus(), limit=1)
        for key in ("a", "b", "c"):
            dm.add(_snap(f"https://ex.com/{key}.zip"), provider_key=key)
        for provider in providers.values():
            await _tick()
            provider.release.set()
            await _tick()
        return order

    assert asyncio.run(scenario()) == ["a", "b", "c"]


def test_cancel_after_pause_and_resume_does_not_wait_for_a_slot():
    """Пауза → «продолжить» → отмена, пока процесс паузы ещё выходит, а
    очередь ждёт слот: отмена финализируется сразу, а не после чужой
    загрузки (R99)."""
    async def scenario():
        bus = EventBus()
        cancelled = _collect(bus, DownloadCancelledEvent)
        first, queued = FakeProvider(), FakeProvider()
        dm = make_live_dm({"first": first, "queued": queued}, bus, limit=1)
        task_id = dm.add(_snap("https://ex.com/a.zip"), provider_key="first")
        await _tick()
        dm.pause(task_id)
        dm.resume(task_id)                      # новая попытка ждёт прежнюю
        dm.add(_snap("https://ex.com/b.zip"), provider_key="queued")
        await _tick()
        dm.cancel(task_id)
        first.release.set()                     # процесс паузы вышел
        await _tick()
        await _tick()
        assert [e.task_id for e in cancelled] == [task_id]
        queued.release.set()
        await _tick()

    asyncio.run(scenario())


def test_paused_task_with_a_live_process_counts_as_running():
    """Пауза, а убитый процесс ещё не вышел (taskkill не сразу): замена
    бинарников подождёт (R102)."""
    async def scenario():
        provider = FakeProvider()
        dm = make_live_dm({"fake": provider}, EventBus())
        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)
        assert dm.has_running_processes()
        provider.release.set()
        await _tick()
        assert not dm.has_running_processes()

    asyncio.run(scenario())


def test_resumed_attempt_starts_with_an_empty_output_tail():
    """«Подробности» сбоя после «продолжить» — вывод только новой попытки (R103)."""
    async def scenario():
        provider = FakeProvider()
        provider.rc = 1
        provider.lines = ["old attempt line"]
        dm = make_live_dm({"fake": provider}, EventBus())
        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)
        provider.release.set()
        await _tick()
        task = dm._active[task_id]
        assert list(task._tail) == ["old attempt line"]
        dm.resume(task_id)
        assert list(task._tail) == []

    asyncio.run(scenario())


# ── Сбой переноса результата (план 6, шаг 14.2) ───────────────────────────────

class _MoveFails(FakeProvider):
    """«Процесс» вышел успешно, перенос результата упал (файл занят)."""

    async def run(self, attempt, on_line, on_finish):
        await self.release.wait()
        raise PermissionError(13, "Процесс не может получить доступ к файлу", "C:/dl/x", 32)


def test_failed_move_of_the_result_is_an_os_error_not_an_exit_code():
    """R132: в историю — «OS error: …» (переводится), а не «Exit code 1» с
    успешным выводом инструмента."""
    async def scenario():
        bus = EventBus()
        done = _collect(bus, DownloadCompletedEvent)
        provider = _MoveFails()
        dm = make_live_dm({"fake": provider}, bus)
        dm.add(_snap())
        await _tick()
        provider.release.set()
        await _tick()
        assert len(done) == 1 and not done[0].success
        assert done[0].message.startswith("OS error: ")

    asyncio.run(scenario())


def test_pause_during_a_failed_move_waits_for_resume():
    """Пауза, нажатая, пока шёл перенос, который упал: задача ждёт
    «продолжить» (как при коде ≠ 0), а не финализируется ошибкой."""
    async def scenario():
        bus = EventBus()
        done = _collect(bus, DownloadCompletedEvent, DownloadCancelledEvent)
        provider = _MoveFails()
        dm = make_live_dm({"fake": provider}, bus)
        task_id = dm.add(_snap())
        await _tick()
        dm.pause(task_id)
        provider.release.set()
        await _tick()
        assert done == [] and dm.is_paused(task_id)

    asyncio.run(scenario())


def test_failure_output_in_history_hides_a_passkey():
    """R133: хвост вывода упавшей загрузки («Подробности» в истории) — без
    passkey, а ссылка записи — как есть (по ней повтор)."""
    async def scenario():
        bus = EventBus()
        done = _collect(bus, DownloadCompletedEvent)
        provider = FakeProvider()
        provider.rc = 1
        provider.lines = ["05/1 ERR https://t/dl.php?id=1&passkey=SECRET"]
        dm = make_live_dm({"fake": provider}, bus)
        snap = replace(_snap(), url="https://t/dl.php?id=1&passkey=SECRET")
        dm.add(snap)
        await _tick()
        provider.release.set()
        await _tick()
        [event] = done
        assert "SECRET" not in event.output_tail and "passkey=***" in event.output_tail

    asyncio.run(scenario())
