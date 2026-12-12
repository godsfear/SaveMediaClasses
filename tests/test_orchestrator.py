"""Тесты DownloadOrchestrator: проверки перед запуском, исходы, события,
сопутствующие записи (meta.title, превью), возобновление из истории."""

import asyncio

import pytest

from events import (
    EventBus, DownloadAcceptedEvent, DownloadParkedEvent, DownloadPausedEvent,
    ResumeDownloadEvent,
)
from state import AppState
from tests.fakes import FakeDB, FakeDM, make_orch


# ── Выбор провайдера и валидация ──────────────────────────────────────────────

def test_resolve_tool_auto_routes_by_url():
    orch, _ = make_orch()
    assert orch.resolve_tool("magnet:?xt=urn:btih:abc", "auto") == "aria2c"
    assert orch.resolve_tool("https://site/file.zip", "auto") == "aria2c"
    assert orch.resolve_tool("https://youtube.com/watch?v=x", "auto") == "yt-dlp"
    assert orch.resolve_tool("https://any", "aria2c") == "aria2c"


def test_is_valid_url_respects_selected_provider():
    orch, _ = make_orch()
    assert orch.is_valid_url("https://youtube.com/watch", "yt-dlp")
    assert not orch.is_valid_url("not a url", "aria2c")


# ── Исходы submit ─────────────────────────────────────────────────────────────

def test_submit_invalid():
    orch, _ = make_orch()
    assert orch.submit("not a url", "aria2c").status == "invalid"


def test_submit_at_capacity():
    orch, _ = make_orch(dm=FakeDM(at_capacity=True))
    assert orch.submit("https://a/b.zip", "aria2c").status == "at_capacity"


def test_submit_already_active():
    url = "https://a/b.zip"
    orch, _ = make_orch(dm=FakeDM(active_url=url))
    assert orch.submit(url, "aria2c").status == "already_active"


def test_submit_duplicate_returns_prev_record():
    prev = object()
    orch, _ = make_orch(db=FakeDB(completed=prev))
    out = orch.submit("https://a/b.zip", "aria2c")
    assert out.status == "duplicate" and out.prev is prev


def test_duplicate_check_uses_the_providers_content_key():
    db = FakeDB()
    orch, _ = make_orch(db=db)
    orch.submit("magnet:?xt=urn:btih:DEAD", "aria2c")
    orch.submit("https://youtube.com/watch?v=x", "yt-dlp")
    assert db.find_calls == [("magnet:?xt=urn:btih:DEAD", "dead"),
                             ("https://youtube.com/watch?v=x", "")]


def test_seed_without_a_seeding_provider_names_no_tool():
    """Раздавать некому — исход no_seeder, а не «aria2c не найден»."""
    from managers.models import DownloadRecord
    from managers.providers import ProviderRegistry, YtDlpProvider
    orch, _ = make_orch()
    orch._providers = ProviderRegistry(None, classes=[YtDlpProvider])
    rec = DownloadRecord(task_id="t1", url="magnet:?xt=urn:btih:a", source="aria2c",
                         file_path="C:/x")
    assert asyncio.run(orch.seed(rec)).status == "no_seeder"


def test_start_anyway_skips_duplicate_check():
    dm = FakeDM()
    orch, _ = make_orch(dm=dm, db=FakeDB(completed=object()))
    assert orch.start_anyway("https://a/b.zip", "aria2c").status == "started"
    assert dm.added[0][1] == "aria2c"


def test_submit_no_exe():
    orch, _ = make_orch(dm=FakeDM(add_result=None))
    assert orch.submit("https://a/b.zip", "aria2c").status == "no_exe"


# ── Запуск: событие, meta.title, превью ───────────────────────────────────────

def test_launch_emits_accepted_and_saves_meta_for_aria2c():
    bus, db = EventBus(), FakeDB()
    accepted = []
    bus.on(DownloadAcceptedEvent, accepted.append)
    orch, runner = make_orch(db=db, bus=bus)

    out = orch.submit("https://a/b.zip", "aria2c")
    assert out.status == "started" and out.task_id == "task-1"
    assert accepted[0].task_id == "task-1"
    assert accepted[0].source == "aria2c" and accepted[0].pausable is True
    # aria2c не отдаёт метаданных — имя сохранено в историю явно
    # (для http-ссылки display name = сам URL).
    assert db.metas == [("task-1", {"title": "https://a/b.zip"})]
    assert runner == []   # превью для aria2c не запускается


def test_launch_schedules_thumbnail_for_ytdlp():
    db = FakeDB()
    orch, runner = make_orch(db=db)
    out = orch.submit("https://youtube.com/watch?v=x", "yt-dlp")
    assert out.status == "started"
    assert db.metas == []          # meta придёт от самого yt-dlp
    assert len(runner) == 1        # запланировано получение превью


# ── Пакетный запуск ───────────────────────────────────────────────────────────

def test_submit_batch_starts_valid_and_returns_leftover():
    orch, _ = make_orch()
    outcome = orch.submit_batch(["https://a/b.zip", "not a url"], "aria2c")
    assert outcome.started == 1
    assert outcome.leftover == ["not a url"]
    assert outcome.refusal.status == "invalid"


# ── Возобновление из истории ──────────────────────────────────────────────────

def test_resume_paused_task_resumes_in_place():
    dm = FakeDM(paused_ids={"t-paused"})
    db = FakeDB()
    orch, _ = make_orch(dm=dm, db=db)
    orch._on_resume_download(ResumeDownloadEvent(
        task_id="t-paused", url="https://a/b.zip", source="aria2c", params={}))
    assert dm.resumed == ["t-paused"]
    assert dm.added == [] and db.deleted == []   # перезапуска и замены записи нет


def test_resume_finished_task_relaunches_and_replaces_record():
    dm = FakeDM()
    db = FakeDB()
    orch, _ = make_orch(dm=dm, db=db)
    orch._on_resume_download(ResumeDownloadEvent(
        task_id="t-old", url="https://a/b.zip", source="aria2c",
        params={"download_path": "X"}, title="b.zip"))
    assert db.deleted == ["t-old"]               # старая incomplete-запись заменена
    snapshot, tool = dm.added[0]
    assert tool == "aria2c" and snapshot.download_path == "X"


def test_resume_unknown_source_falls_back_to_default_provider():
    dm = FakeDM()
    orch, _ = make_orch(dm=dm)
    orch._on_resume_download(ResumeDownloadEvent(
        task_id="t", url="https://a/page", source="nonexistent", params={}))
    assert dm.added[0][1] == "yt-dlp"


def test_resume_keeps_history_record_when_exe_missing():
    dm, db = FakeDM(add_result=None), FakeDB()
    orch, _ = make_orch(dm=dm, db=db)
    orch._on_resume_download(ResumeDownloadEvent(
        task_id="t-old", url="https://a/b.zip", source="aria2c", params={}))
    assert db.deleted == []                      # запуск не принят — запись остаётся


def test_resume_skips_url_already_downloading():
    url = "https://a/b.zip"
    dm, db = FakeDM(active_url=url), FakeDB()
    orch, _ = make_orch(dm=dm, db=db)
    orch._on_resume_download(ResumeDownloadEvent(
        task_id="t-old", url=url, source="aria2c", params={}))
    assert dm.added == [] and db.deleted == []   # второй процесс на тот же .part не нужен


def test_retry_uses_current_cookies_and_proxy_but_keeps_snapshot_format():
    """После сбоя пользователь включил cookies — повтор из истории их применяет."""
    state = AppState()
    state.proxy_enabled, state.proxy_address = True, "http://proxy:3128"
    state.ytdlp.parameters.cookies.state = True
    state.ytdlp.parameters.cookies.browser = "firefox"
    dm = FakeDM()
    orch, _ = make_orch(dm=dm, state=state)

    orch._on_resume_download(ResumeDownloadEvent(
        task_id="t-old", url="https://youtu.be/x", source="yt-dlp",
        params={"cookies_enabled": False, "cookies_browser": "none",
                "proxy_enabled": False, "audio_only": True}))

    snapshot, _ = dm.added[0]
    assert (snapshot.options.cookies_enabled, snapshot.options.cookies_browser) == \
        (True, "firefox")
    assert (snapshot.proxy_enabled, snapshot.proxy_address) == (True, "http://proxy:3128")
    assert snapshot.options.audio_only is True   # формат — из исходного снимка


def test_long_pause_parks_task_in_history_unless_resumed():
    """Политика оркестратора: пауза дольше card_fade — задача уходит из активных
    (DownloadParkedEvent убирает карточку); возобновлённую не трогаем."""
    bus, parked = EventBus(), []
    bus.on(DownloadParkedEvent, lambda e: parked.append(e.task_id))
    state = AppState()
    state.timeouts.card_fade = 0
    dm = FakeDM(paused_ids={"still-paused"})
    orch, runner_calls = make_orch(dm=dm, bus=bus, state=state)

    bus.emit(DownloadPausedEvent(task_id="still-paused"))
    bus.emit(DownloadPausedEvent(task_id="resumed"))        # к сроку уже не на паузе
    for fn, *args in runner_calls:
        asyncio.run(fn(*args))

    assert dm.dropped == ["still-paused"]
    assert parked == ["still-paused"]


def test_timer_of_an_earlier_pause_does_not_park_a_repaused_task():
    """Пауза → продолжение → снова пауза: срок считается от последней паузы."""
    bus = EventBus()
    state = AppState()
    state.timeouts.card_fade = 0
    dm = FakeDM(paused_ids={"t"})
    orch, runner_calls = make_orch(dm=dm, bus=bus, state=state)
    bus.emit(DownloadPausedEvent(task_id="t"))
    bus.emit(DownloadPausedEvent(task_id="t"))     # повторная пауза
    first, second = runner_calls
    asyncio.run(first[0](*first[1:]))
    assert dm.dropped == []                         # таймер первой паузы устарел
    asyncio.run(second[0](*second[1:]))
    assert dm.dropped == ["t"]


@pytest.mark.parametrize("dm_kwargs,expected_key", [
    ({"active_url": "https://youtu.be/x"}, "err_already_active"),
    ({"add_result": None}, "status_tool_missing"),
])
def test_failed_resume_from_history_is_reported(dm_kwargs, expected_key):
    """Повтор не запустился — строка статуса объясняет почему (раньше только лог,
    а пользователь попадал на главный экран без загрузки)."""
    from events import StatusMessageEvent
    bus, messages = EventBus(), []
    bus.on(StatusMessageEvent, messages.append)
    state = AppState()
    orch, _ = make_orch(dm=FakeDM(**dm_kwargs), bus=bus, state=state)
    orch._on_resume_download(ResumeDownloadEvent(
        task_id="t-old", url="https://youtu.be/x", source="yt-dlp", params={}))
    assert [m.msg.key for m in messages] == [expected_key]


@pytest.mark.parametrize("dm_kwargs, expected", [
    ({"add_result": None}, "no_exe"),
    ({"at_capacity": True}, "at_capacity"),
], ids=["no-exe", "at-capacity"])
def test_batch_names_the_real_reason_nothing_started(dm_kwargs, expected):
    """Пакет без yt-dlp или при заполненном лимите — не «Неверная ссылка»."""
    orch, _ = make_orch(dm=FakeDM(**dm_kwargs))
    outcome = orch.submit_batch(["https://youtube.com/watch?v=a",
                                 "https://youtube.com/watch?v=b"], "yt-dlp")
    assert outcome.started == 0 and outcome.refusal.status == expected
    assert outcome.refusal.msg().key != "err_url_invalid"


def test_no_new_downloads_while_the_app_update_is_installing():
    """Установщик вот-вот закроет приложение — новая загрузка оборвалась бы."""
    orch, _ = make_orch()
    orch._installing = lambda: True
    assert orch.submit("https://a/b.zip", "aria2c").status == "app_installing"
    batch = orch.submit_batch(["https://a/b.zip"], "aria2c")
    assert batch.started == 0 and batch.refusal.status == "app_installing"
    assert batch.refusal.msg().key == "err_app_installing"


def test_torrent_file_is_read_once_per_launch(tmp_path, monkeypatch):
    """Имя и ключ контента одного .torrent — одно чтение файла, а не три в
    потоке интерфейса (план 3, шаг 8.5)."""
    import builtins
    import managers.providers as providers
    torrent = tmp_path / "film.torrent"
    torrent.write_bytes(b"d4:infod4:name4:Filmee")
    opened = []
    real_open = builtins.open

    def counting_open(path, *args, **kwargs):
        if str(path) == str(torrent):
            opened.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(providers, "open", counting_open, raising=False)
    providers._torrent_bytes.cache_clear()
    orch, _ = make_orch()
    assert orch.submit(str(torrent), "aria2c").status == "started"
    assert len(opened) == 1


def test_no_downloads_start_while_temp_folders_are_cleaned(monkeypatch):
    """Очистка идёт в потоке: загрузка, начатая в это время, легла бы в папку,
    которую поток уже собрался удалить (ревью фазы 8)."""
    import asyncio
    orch, _ = make_orch()
    seen = []

    def clean(exclude, download_path, providers):
        seen.append((orch.submit("https://a/b.zip", "aria2c").status,
                     orch.start_anyway("https://a/b.zip", "aria2c").status))
        return 0, 0

    monkeypatch.setattr(orch, "_clean_temp_files", clean)
    asyncio.run(orch.clean_temp())
    assert seen == [("cleaning_temp", "cleaning_temp")]
    from managers.download_orchestrator import SubmitOutcome
    assert SubmitOutcome("cleaning_temp").msg().key == "err_cleaning_temp"
    assert orch.submit("https://a/b.zip", "aria2c").status == "started"


def test_submit_reports_the_first_failing_check_in_a_fixed_order():
    """Порядок проверок submit: неверная ссылка → слоты заняты → уже идёт →
    повтор по истории (характеризация перед шагом 11.2)."""
    url = "https://a/b.zip"
    full = FakeDM(at_capacity=True, active_url=url)
    assert make_orch(dm=full)[0].submit("   ", "aria2c").status == "invalid"
    assert make_orch(dm=full)[0].submit(url, "aria2c").status == "at_capacity"
    busy = FakeDM(active_url=url)
    assert make_orch(dm=busy, db=FakeDB(completed=object()))[0].submit(
        url, "aria2c").status == "already_active"
    assert make_orch(db=FakeDB(completed=object()))[0].submit(
        url, "aria2c").status == "duplicate"


@pytest.mark.parametrize("dm, status", [
    (lambda: FakeDM(active_url="https://a/b.zip"), "already_active"),
    (lambda: FakeDM(at_capacity=True), "at_capacity"),
], ids=["already-active", "at-capacity"])
def test_confirmed_redownload_still_checks_activity_and_slots(dm, status):
    """Подтверждение повтора (start_anyway) идёт мимо submit: два диалога и
    два «Скачать» запускали два процесса на одну .part (R58)."""
    fake = dm()
    orch, _ = make_orch(dm=fake)
    assert orch.start_anyway("https://a/b.zip", "aria2c").status == status
    assert fake.added == []


def test_paused_task_is_parked_once_its_process_finally_exits(monkeypatch):
    """Процесс паузы завершается медленно (taskkill, антивирус): выгрузка в
    историю повторяется, пока задача на паузе, а не сдаётся с первой
    попытки (R63)."""
    from events import DownloadParkedEvent, DownloadPausedEvent
    dm = FakeDM(paused_ids={"t"})
    drops = iter([False, False, True])
    dm.drop = lambda task_id: next(drops)
    bus = EventBus()
    orch, _ = make_orch(dm=dm, bus=bus)
    orch._state.timeouts.card_fade = 0
    orch._PARK_RETRY_SECONDS = 0
    parked = []
    bus.on(DownloadParkedEvent, parked.append)
    tasks = []
    orch._task_runner = lambda fn, *args: tasks.append((fn, args))
    bus.emit(DownloadPausedEvent(task_id="t"))
    fn, args = tasks.pop()
    asyncio.run(fn(*args))
    assert [e.task_id for e in parked] == ["t"]


def test_resumed_task_leaves_no_pause_generation_behind():
    """Возобновили до выгрузки — запись поколения паузы убирается (ревью
    фазы 11)."""
    from events import DownloadPausedEvent
    dm = FakeDM(paused_ids={"t"})
    orch, _ = make_orch(dm=dm, bus=(bus := EventBus()))
    orch._state.timeouts.card_fade = 0
    tasks = []
    orch._task_runner = lambda fn, *args: tasks.append((fn, args))
    bus.emit(DownloadPausedEvent(task_id="t"))
    dm._paused.clear()                                   # «Продолжить»
    fn, args = tasks.pop()
    asyncio.run(fn(*args))
    assert "t" not in orch._pause_gen
