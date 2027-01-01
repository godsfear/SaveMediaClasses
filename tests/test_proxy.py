"""Прокси: один нормализованный адрес на всё приложение, без «тихого» обхода."""

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from i18n import Locale

from config import normalize_proxy
from events import EventBus, ResumeDownloadEvent, StatusMessageEvent, ToolsPanelStateEvent
from managers.models import DownloadRecord
from managers.config_manager import ConfigManager
from managers.providers import Aria2cProvider, YtDlpProvider
from managers.snapshot import DownloadSnapshot
from state import AppState, RuntimeCache
from tests.fakes import FakeDB, FakeDM, make_orch


@pytest.mark.parametrize("raw,expected", [
    ("", ""),
    ("   ", ""),
    ("socks5://127.0.0.1:1080", "socks5://127.0.0.1:1080"),
    ("SOCKS5H://proxy.lan:9050", "socks5h://proxy.lan:9050"),
    ("http://user:p%40ss@10.0.0.1:3128", "http://user:p%40ss@10.0.0.1:3128"),
    ("10.0.0.1:3128", "http://10.0.0.1:3128"),            # без схемы — HTTP
    ("https://proxy.example.com/", "https://proxy.example.com"),
    ("socks4://10.0.0.5:1080", "socks4://10.0.0.5:1080"),   # yt-dlp умеет — не отнимаем
    ("http://[::1]:8080", "http://[::1]:8080"),
])
def test_normalize_proxy_accepts(raw, expected):
    assert normalize_proxy(raw) == expected


@pytest.mark.parametrize("raw", [
    "ftp://1.2.3.4:21",
    "http://my proxy:8080",         # пробел в имени хоста
    "http://:8080",                 # нет хоста
    "http://host:99999",            # порт вне диапазона
    "http://host:abc",
    "http://host:8080/path",        # не адрес прокси
])
def test_normalize_proxy_rejects(raw):
    with pytest.raises(ValueError):
        normalize_proxy(raw)


def test_effective_proxy_only_when_enabled():
    assert AppState(proxy_enabled=False, proxy_address="http://h:1").effective_proxy() is None
    assert AppState(proxy_enabled=True, proxy_address="http://h:1").effective_proxy() == "http://h:1"
    assert AppState(proxy_enabled=True, proxy_address="").effective_proxy() is None


# ── Граница: загрузка конфига ─────────────────────────────────────────────────

def _load(tmp_path, proxy_address, enabled=True):
    cfg = tmp_path / "config.json"
    cfg.write_text(
        '{"settings": {"proxy_enabled": %s, "proxy_address": "%s"}}'
        % ("true" if enabled else "false", proxy_address), encoding="utf-8")
    mgr = ConfigManager(cfg, languages=Locale)
    return mgr, mgr.load()


def test_saved_proxy_without_scheme_is_normalized(tmp_path):
    mgr, state = _load(tmp_path, "10.0.0.1:3128")
    assert state.effective_proxy() == "http://10.0.0.1:3128"
    assert mgr.load_issues == []


def test_invalid_saved_proxy_turns_proxy_off_and_reports(tmp_path):
    mgr, state = _load(tmp_path, "ftp://1.2.3.4:21")
    assert state.proxy_enabled is False and state.proxy_address == ""
    assert mgr.load_issues[0].kind == "proxy_invalid"
    assert mgr.load_issues[0].detail == "ftp://1.2.3.4:21"


def test_saved_socks4_proxy_keeps_working_for_ytdlp(tmp_path):
    """Обновление не отнимает прокси у тех, кто качал через socks4."""
    mgr, state = _load(tmp_path, "socks4://10.0.0.5:1080")
    assert state.effective_proxy() == "socks4://10.0.0.5:1080"
    assert mgr.load_issues == []
    assert not Aria2cProvider.supports_proxy(state.effective_proxy())


# ── Инструменты ───────────────────────────────────────────────────────────────

def _snap(url, proxy, enabled=True, **kw):
    return replace(DownloadSnapshot.from_params(url, {}), proxy_enabled=enabled,
                   proxy_address=proxy, **kw)


def test_aria2c_refuses_socks_instead_of_going_direct(tmp_path):
    provider = Aria2cProvider(SimpleNamespace())
    assert Aria2cProvider.supports_proxy("http://h:3128")
    assert Aria2cProvider.supports_proxy(None)
    assert not Aria2cProvider.supports_proxy("socks5://h:1080")
    with pytest.raises(ValueError):
        provider.build_command("aria2c.exe", _snap("https://x/f.zip", "socks5://h:1080",
                                                   download_path=str(tmp_path))).argv


def test_aria2c_http_proxy_and_legacy_address_without_scheme(tmp_path):
    provider = Aria2cProvider(SimpleNamespace())
    cmd = provider.build_command(
        "aria2c.exe", _snap("https://x/f.zip", "10.0.0.1:3128", download_path=str(tmp_path))).argv
    assert "--all-proxy=http://10.0.0.1:3128" in cmd


def test_ytdlp_gets_normalized_proxy():
    args = YtDlpProvider._network_args(_snap("https://youtu.be/x", "10.0.0.1:3128"))
    assert args[:2] == ["--proxy", "http://10.0.0.1:3128"]
    assert YtDlpProvider._network_args(_snap("https://youtu.be/x", "http://h:1", enabled=False)) == []


def test_orchestrator_refuses_aria2c_with_socks_proxy():
    state = AppState(proxy_enabled=True, proxy_address="socks5://127.0.0.1:1080")
    dm = FakeDM()
    orch, _ = make_orch(dm=dm, state=state)

    outcome = orch.submit("magnet:?xt=urn:btih:abc", "aria2c")

    assert outcome.status == "proxy_unsupported" and outcome.tool == "aria2c"
    assert dm.added == []                                   # напрямую не пошли
    assert orch.submit("https://youtu.be/x", "yt-dlp").status == "started"


# ── Проверка инструментов не залипает ─────────────────────────────────────────

def test_tools_check_failure_releases_button():
    from controllers.tools_controller import ToolsController
    from managers.tools_manager import ToolsStatus

    class BrokenTools:
        is_checking = False
        managed_overrides: list = []
        status = ToolsStatus()

        async def check_all(self, *args, **kwargs):
            raise ImportError("Using SOCKS proxy, but the 'socksio' package is not installed")

    bus, panels = EventBus(), []
    bus.on(ToolsPanelStateEvent, lambda e: panels.append(e.state))
    svc = SimpleNamespace(tools=BrokenTools(), state=AppState(), cache=RuntimeCache(), bus=bus, downloads=None)
    ctrl = ToolsController(svc, task_runner=lambda *a: None)

    asyncio.run(ctrl.check_tools())

    assert [p.mode for p in panels] == ["checking", "check"]     # кнопка не залипла
    assert panels[-1].message.severity == "error"


def _socks_state():
    return AppState(proxy_enabled=True, proxy_address="socks5://127.0.0.1:1080")


def test_batch_reports_proxy_refusal_not_invalid_url():
    orch, _ = make_orch(state=_socks_state())
    outcome = orch.submit_batch(["magnet:?xt=urn:btih:a", "magnet:?xt=urn:btih:b"], "aria2c")
    assert outcome.started == 0
    assert (outcome.refusal.status, outcome.refusal.tool) == ("proxy_unsupported", "aria2c")


def test_resume_refused_by_proxy_keeps_history_record():
    bus, messages = EventBus(), []
    bus.on(StatusMessageEvent, messages.append)
    dm, db = FakeDM(), FakeDB()
    orch, _ = make_orch(dm=dm, db=db, bus=bus, state=_socks_state())

    bus.emit(ResumeDownloadEvent(task_id="old", url="magnet:?xt=urn:btih:a",
                                 source="aria2c", params={}, title="Film"))

    assert dm.added == [] and db.deleted == []          # запись «незавершённая» цела
    assert [m.msg.severity for m in messages] == ["error"]


@pytest.fixture
def content(tmp_path):
    """Скачанный контент раздачи: при конфликте имён он лежит в «name (N)»."""
    path = tmp_path / "dl" / "Film (1)" / "Film"
    path.mkdir(parents=True)
    return path


def _torrent_record(params, file_path):
    return DownloadRecord(task_id="t1", url="magnet:?xt=urn:btih:a", source="aria2c",
                          params=json.dumps(params), file_path=str(file_path))


def test_seed_uses_current_proxy_not_the_one_saved_with_download(content):
    dm = FakeDM()
    orch, _ = make_orch(dm=dm, state=AppState(proxy_enabled=True,
                                              proxy_address="http://10.0.0.1:3128"))

    outcome = asyncio.run(orch.seed(_torrent_record({"proxy_enabled": True,
                                         "proxy_address": "socks5://old:1080",
                                         "download_path": str(content.parent.parent)},
                                        content)))

    assert outcome.status == "started"
    [(snapshot, tool)] = dm.added
    assert tool == "aria2c" and snapshot.seed
    assert snapshot.proxy_url == "http://10.0.0.1:3128"
    assert snapshot.download_path == str(content.parent)    # там, где лежит контент
    # Раздача через HTTP-прокси: пиры видят настоящий IP — предупреждение (R127).
    assert outcome.proxy_trackers_only and outcome.msg().key == "proxy_trackers_only"


def test_seed_of_unknown_source_goes_to_a_seeding_provider(content):
    """Запись от неизвестного провайдера раздаёт aria2c, а не загрузчик по
    умолчанию (yt-dlp скачал бы ссылку заново вместо раздачи)."""
    dm = FakeDM()
    orch, _ = make_orch(dm=dm)
    rec = _torrent_record({"download_path": str(content.parent.parent)}, content)
    rec.source = "old-tool"
    assert asyncio.run(orch.seed(rec)).status == "started"
    assert [tool for _, tool in dm.added] == ["aria2c"]


def test_seed_refused_with_socks_proxy(content):
    dm = FakeDM()
    orch, _ = make_orch(dm=dm, state=_socks_state())
    assert asyncio.run(orch.seed(_torrent_record({}, content))).status == "proxy_unsupported"
    assert dm.added == []


@pytest.mark.parametrize("file_path", ["", "missing"])
def test_seed_without_content_on_disk_is_refused(tmp_path, file_path):
    """Файлы удалены или перемещены: aria2c с --check-integrity скачал бы
    торрент заново целиком (без карточки и слота) — отказ, а не раздача."""
    dm = FakeDM()
    orch, _ = make_orch(dm=dm)
    rec = _torrent_record({}, tmp_path / file_path if file_path else "")
    assert asyncio.run(orch.seed(rec)).status == "content_missing"
    assert dm.added == []


def test_cleared_proxy_address_survives_restart(tmp_path):
    """Пустой адрес — выбор пользователя (прокси выключен), а не «нет значения»:
    раньше после перезапуска он превращался в socks5://127.0.0.1:1080, и кнопка
    на панели включала прокси на адрес, который пользователь удалил."""
    mgr = ConfigManager(tmp_path / "config.json", languages=Locale)
    state = mgr.defaults()
    state.proxy_address = ""
    mgr.save(state)
    assert mgr.load().proxy_address == ""
    assert mgr.load_issues == []


def test_enabled_proxy_without_address_is_switched_off_with_notice(tmp_path):
    mgr = ConfigManager(tmp_path / "config.json", languages=Locale)
    (tmp_path / "config.json").write_text(json.dumps(
        {"schema": 2, "settings": {"proxy_enabled": True, "proxy_address": ""}}),
        encoding="utf-8")
    state = mgr.load()
    assert state.proxy_enabled is False and state.proxy_address == ""
    assert [i.kind for i in mgr.load_issues] == ["proxy_required"]


def test_socks_refusal_text_has_no_password():
    """Текст отказа уходит в запись истории — пароль прокси в нём замаскирован."""
    from managers.providers import Aria2cProvider
    from managers.snapshot import DownloadSnapshot
    snap = DownloadSnapshot.from_params("https://x/f.zip", {
        "proxy_enabled": True, "proxy_address": "socks5://user:secret@h:1080"})
    with pytest.raises(ValueError) as err:
        Aria2cProvider(SimpleNamespace()).build_command("aria2c.exe", snap).argv
    assert "secret" not in str(err.value)


def test_second_seed_of_the_same_record_is_refused(content):
    """Двойной клик «Раздать»: второй процесс с тем же task_id заменил бы
    первый в менеджере — тот раздавал бы без кнопки «стоп» (план 3, 7.9)."""
    dm = FakeDM()
    orch, _ = make_orch(dm=dm)
    rec = _torrent_record({"download_path": str(content.parent.parent)}, content)
    assert asyncio.run(orch.seed(rec)).status == "started"
    assert asyncio.run(orch.seed(rec)).status == "already_active"
    assert len(dm.added) == 1


@pytest.mark.parametrize("enabled, address, expected", [
    (False, "http://h:3128", None),
    (True,  "",              None),
    (True,  "h:3128",        "http://h:3128"),       # старая запись без схемы
    (True,  "socks5://h:1080", "socks5://h:1080"),
])
def test_one_proxy_rule_for_settings_and_snapshots(enabled, address, expected):
    """Настройки и снимок загрузки выводят прокси одним правилом; тег «прокси»
    — только когда он реально используется (план 3, шаг 9.3)."""
    from config.utils import proxy_url
    from managers.snapshot import DownloadSnapshot
    state = AppState(proxy_enabled=enabled, proxy_address=address)
    snap = DownloadSnapshot("https://x", proxy_enabled=enabled, proxy_address=address)
    assert proxy_url(enabled, address) == state.effective_proxy() == snap.proxy_url == expected
    assert ("tag_proxy" in snap.tags()) == (expected is not None)


# ── Раздача не перезаписывает файлы (план 4, шаг 10.6; план 5, шаг 12.1) ──────

@pytest.mark.parametrize("verdict, status", [
    ("changed", "content_changed"), ("unchecked", "seed_unchecked"), ("ok", "started")])
def test_seed_starts_only_after_the_content_check_passes(content, monkeypatch, verdict, status):
    """С --check-integrity aria2c докачал бы недостающее и перезаписал бы
    изменённое: раздача — только если проверка без записи подтвердила, что
    файлы целы; стартует она с проверенного локального .torrent."""
    from managers.providers import SeedCheck
    dm = FakeDM()
    orch, _ = make_orch(dm=dm)
    checked = []

    async def check(self, snapshot, content_root, infohash=""):
        checked.append((snapshot.seed, content_root, infohash))
        return SeedCheck(verdict, "C:/data/torrents/a.torrent")

    monkeypatch.setattr(Aria2cProvider, "check_seed_content", check)
    rec = _torrent_record({"download_path": str(content.parent.parent)}, content)
    outcome = asyncio.run(orch.seed(rec))
    assert outcome.status == status and checked == [(True, str(content), rec.content_hash)]
    assert len(dm.added) == (1 if verdict == "ok" else 0)
    if verdict == "ok":
        snap = dm.added[0][0]
        assert snap.seed_torrent == "C:/data/torrents/a.torrent"
        assert snap.url == rec.url           # по ссылке менеджер узнаёт идущую раздачу
    else:
        assert outcome.msg().key == {"changed": "seed_content_changed",
                                     "unchecked": "seed_unchecked"}[verdict]


def test_record_deleted_during_the_check_is_not_seeded(content, monkeypatch):
    """Запись удалили, пока шла проверка: раздача вернула бы её в историю
    (R96)."""
    from managers.providers import SeedCheck
    dm, db = FakeDM(), FakeDB()
    orch, _ = make_orch(dm=dm, db=db)
    rec = _torrent_record({"download_path": str(content.parent.parent)}, content)

    async def check(self, snapshot, content_root, infohash=""):
        db.delete(rec.task_id)
        return SeedCheck("ok")

    monkeypatch.setattr(Aria2cProvider, "check_seed_content", check)
    outcome = asyncio.run(orch.seed(rec))
    assert dm.added == [] and outcome.msg() is None


def test_second_seed_click_during_the_check_is_refused(content, monkeypatch):
    """Двойной клик, пока идёт проверка: вторая раздача не стартует."""
    from managers.providers import SeedCheck
    dm = FakeDM()
    orch, _ = make_orch(dm=dm)
    rec = _torrent_record({"download_path": str(content.parent.parent)}, content)

    async def check(self, snapshot, content_root, infohash=""):
        await asyncio.sleep(0.05)
        return SeedCheck("ok")

    monkeypatch.setattr(Aria2cProvider, "check_seed_content", check)

    async def both():
        return await asyncio.gather(orch.seed(rec), orch.seed(rec))

    first, second = asyncio.run(both())
    assert {first.status, second.status} == {"started", "already_active"}
    assert len(dm.added) == 1


def _seed_check_setup(tmp_path, monkeypatch, hash_check):
    """Запись с локальным .torrent (альбом из двух файлов) и подставной
    aria2c: `-S` печатает файлы торрента, проверка хешей — hash_check(argv)."""
    import managers.providers as providers_module
    from managers.infra.process import ProcessResult
    from tests.aria2_real import make_torrent
    t = make_torrent(str(tmp_path), "Album", {"a.bin": b"data", "b.bin": b"more"},
                     str(tmp_path / "t"), "http://127.0.0.1:9/a")
    seen = []

    async def run_process(argv, *, timeout, env):
        seen.append((argv, timeout))
        if "-S" in argv:
            return ProcessResult(0, b"  1|./Album/a.bin\n   |4B (4)\n---+---\n"
                                    b"  2|./Album/b.bin\n   |4B (4)\n", False)
        return hash_check(argv)

    monkeypatch.setattr(providers_module, "run_process", run_process)
    provider = Aria2cProvider(SimpleNamespace(torrents_dir=str(tmp_path / "torrents")),
                              SimpleNamespace(resolve=lambda name: SimpleNamespace(
                                  path="C:/tools/aria2c.exe"), process_env=lambda: {}))
    snap = DownloadSnapshot(t.path, download_path=str(tmp_path), seed=True)
    return provider, snap, t, seen


@pytest.mark.parametrize("rc, output, timed_out, verdict", [
    (0, b"709988|OK  |       0B/s|C:/dl/Album/a.bin (1more)", False, "ok"),
    (1, b"f8a339|ERR |       0B/s|C:/dl/Album/a.bin (1more)", False, "changed"),
    (6, b"network problem", False, "unchecked"),
    (None, b"", True, "unchecked"),
], ids=["intact", "changed", "network", "timeout"])
def test_aria2c_seed_check_reads_the_hash_check_result(tmp_path, monkeypatch, rc, output,
                                                       timed_out, verdict):
    """Размеры совпали — отдельный запуск с --hash-check-only по локальному
    .torrent (ничего не скачивает и не перезаписывает); пустые файлы, которые
    aria2c создаёт на месте удалённых, и контрольный .aria2 убираются."""
    from managers.infra.process import ProcessResult
    root = tmp_path / "Album"

    def hash_check(argv):
        (root / "c.bin").write_bytes(b"")               # так aria2c ведёт себя на деле:
        (tmp_path / "Album.aria2").write_bytes(b"ctl")  # пустой файл и контрольный рядом
        return ProcessResult(rc, output, timed_out)

    provider, snap, t, seen = _seed_check_setup(tmp_path, monkeypatch, hash_check)
    check = asyncio.run(provider.check_seed_content(snap, str(root), t.btih))
    assert check.verdict == verdict
    argv, timeout = seen[-1]
    assert "--hash-check-only=true" in argv and "--check-integrity=true" in argv
    assert argv[-1] == check.torrent == str(tmp_path / "torrents" / f"{t.btih}.torrent")
    assert timeout == provider.SEED_CHECK_LOCAL_TIMEOUT + 8 / 10e6    # 10 МБ/с (R97)
    assert sorted(p.name for p in root.iterdir()) == ["a.bin", "b.bin"]
    assert not (tmp_path / "Album.aria2").exists()


def test_seed_check_refuses_a_size_mismatch_without_running_aria2c(tmp_path, monkeypatch):
    """Дописанное в конец файла aria2c обрезал бы и при проверке — расхождение
    размеров видно без него (R88)."""
    def hash_check(argv):
        raise AssertionError("aria2c не запускается")

    provider, snap, t, seen = _seed_check_setup(tmp_path, monkeypatch, hash_check)
    (tmp_path / "Album" / "b.bin").write_bytes(b"more+TAG")
    assert asyncio.run(provider.check_seed_content(snap, str(tmp_path / "Album"),
                                                   t.btih)).verdict == "changed"
    assert (tmp_path / "Album" / "b.bin").read_bytes() == b"more+TAG"


@pytest.mark.parametrize("error", [ValueError("option-like url"), OSError("cannot start")])
def test_seed_check_failure_is_reported_not_raised(tmp_path, monkeypatch, error):
    """Сбой самой проверки (старая запись со «ссылкой-опцией», exe не
    запускается) — исход «не удалось проверить», а не исключение в задаче
    экрана (ревью фазы 10)."""
    def hash_check(argv):
        raise error

    provider, snap, t, _ = _seed_check_setup(tmp_path, monkeypatch, hash_check)
    assert asyncio.run(provider.check_seed_content(snap, str(tmp_path / "Album"),
                                                   t.btih)).verdict == "unchecked"


def test_seed_check_never_removes_files_from_the_whole_download_folder(tmp_path, monkeypatch):
    """Результат из нескольких элементов — сама папка загрузки: новый пустой
    файл в ней может быть чужим (браузер начал загрузку) — не трогаем."""
    from managers.infra.process import ProcessResult

    def hash_check(argv):
        (tmp_path / "chrome-download.crdownload").write_bytes(b"")
        return ProcessResult(1, b"x|ERR |", False)

    provider, snap, t, _ = _seed_check_setup(tmp_path, monkeypatch, hash_check)
    asyncio.run(provider.check_seed_content(snap, str(tmp_path), t.btih))
    assert (tmp_path / "chrome-download.crdownload").exists()


def test_aria2c_show_files_output_is_parsed():
    from managers.providers import _parse_show_files
    text = ("Files:\nidx|path/length\n===+===\n  1|./Na%3Ame%3F/a.bin\n"
            "   |2.0MiB (2,097,152)\n---+---\n  2|./Na%3Ame%3F/empty.txt\n   |0B\n")
    assert _parse_show_files(text) == [("Na%3Ame%3F/a.bin", 2_097_152),
                                       ("Na%3Ame%3F/empty.txt", 0)]



# ── Прокси и торренты (план 6, шаг 14.5) ──────────────────────────────────────

@pytest.mark.parametrize("url, trackers_only", [
    ("magnet:?xt=urn:btih:abc", True),
    ("https://t.example/dl/film.torrent?passkey=1", True),
    ("https://ex.com/file.iso", False),
    ("https://ex.com/list.metalink", False),
])
def test_torrent_with_http_proxy_starts_with_a_trackers_only_warning(url, trackers_only):
    """R127: торрент с HTTP-прокси качается (трекеры — через прокси), но
    предупреждаем: пиры, DHT и UDP-трекеры — напрямую. http и metalink
    проксируются целиком — без предупреждения."""
    dm = FakeDM()
    orch, _ = make_orch(dm=dm, state=AppState(proxy_enabled=True,
                                              proxy_address="http://10.0.0.1:3128"))
    outcome = orch.submit(url, "aria2c")
    assert outcome.status == "started" and dm.added
    assert outcome.proxy_trackers_only is trackers_only
    msg = outcome.msg()
    assert (msg.key if msg else None) == ("proxy_trackers_only" if trackers_only else None)
    assert Locale.load("ru").proxy_trackers_only


def test_batch_with_a_torrent_through_a_proxy_reports_the_warning():
    dm = FakeDM()
    orch, _ = make_orch(dm=dm, state=AppState(proxy_enabled=True,
                                              proxy_address="http://10.0.0.1:3128"))
    outcome = orch.submit_batch(["magnet:?xt=urn:btih:abc", "https://ex.com/file.iso"],
                                "aria2c")
    assert outcome.started == 2 and outcome.proxy_trackers_only
    plain = orch.submit_batch(["https://ex.com/other.iso"], "aria2c")
    assert plain.started == 1 and not plain.proxy_trackers_only


def test_socks_refusal_for_a_torrent_does_not_advise_an_http_proxy():
    """Совет «укажите HTTP-прокси» для торрента вводил бы в заблуждение: пиры
    шли бы мимо него."""
    orch, _ = make_orch(dm=FakeDM(), state=AppState(proxy_enabled=True,
                                                    proxy_address="socks5://127.0.0.1:1080"))
    assert orch.submit("magnet:?xt=urn:btih:abc", "aria2c").msg().key == \
        "err_proxy_unsupported_torrent"
    assert orch.submit("https://ex.com/file.iso", "aria2c").msg().key == "err_proxy_unsupported"
    assert Locale.load("ru").fmt("err_proxy_unsupported_torrent", tool="aria2c")


def test_resumed_torrent_through_a_proxy_warns_about_peers():
    """Повтор торрента из истории с HTTP-прокси — то же предупреждение (R127);
    отказ при SOCKS — без совета «укажите HTTP-прокси»."""
    for proxy, key in (("http://10.0.0.1:3128", "proxy_trackers_only"),
                       ("socks5://127.0.0.1:1080", "err_proxy_unsupported_torrent")):
        bus = EventBus()
        messages = []
        bus.on(StatusMessageEvent, messages.append)
        orch, _ = make_orch(dm=FakeDM(), db=FakeDB(), bus=bus,
                            state=AppState(proxy_enabled=True, proxy_address=proxy))
        bus.emit(ResumeDownloadEvent(task_id="old", url="magnet:?xt=urn:btih:a",
                                     source="aria2c", params={}, title="Film"))
        assert [m.msg.key for m in messages] == [key]


# ── Прокси включён, но не отвечает ────────────────────────────────────────────

def test_silent_socks_proxy_does_not_hang_the_request():
    """Прокси принял соединение и молчит: httpx ждал бы рукопожатия SOCKS5
    вечно — «Проверить обновления» навсегда оставалась в «Проверка…»."""
    import httpx
    from managers.infra.http import get_ok, proxy_failed

    async def run():
        async def silent(reader, writer):
            await reader.read()
            writer.close()
        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        proxy = f"socks5://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        try:
            async with httpx.AsyncClient(proxy=proxy, timeout=0.2) as client:
                await asyncio.wait_for(get_ok(client, "https://example.com"), 10)
        except Exception as err:
            return err, proxy
        finally:
            server.close()

    started = time.monotonic()
    err, proxy = asyncio.run(run())
    assert time.monotonic() - started < 5
    assert proxy_failed(err, proxy) and not proxy_failed(err, None)


def test_server_answer_is_not_a_proxy_failure():
    import httpx
    from managers.infra.http import proxy_failed
    request = httpx.Request("GET", "https://h")
    limited = httpx.HTTPStatusError("403", request=request, response=httpx.Response(403))
    assert proxy_failed(httpx.ConnectError("refused"), "http://h:1")
    assert not proxy_failed(limited, "http://h:1")      # лимит GitHub через живой прокси


_REFUSED = "Failed to establish a new connection: [WinError 10061]"


@pytest.mark.parametrize("provider, output, proxied, reason", [
    (YtDlpProvider, "ERROR: [generic] v: Unable to download webpage: ('Unable to connect to proxy', "
                    "NewConnectionError()) (caused by ProxyError())", True, "proxy_unreachable"),
    (YtDlpProvider, f"ERROR: [youtube] x: SocksHTTPSConnection(host='h', port=443): {_REFUSED}",
     True, "proxy_unreachable"),
    (YtDlpProvider, f"WARNING: SocksHTTPSConnection(host='h', port=443): {_REFUSED}. Retrying\n"
                    "ERROR: [youtube] x: Video unavailable", True, ""),
    (YtDlpProvider, f"ERROR: HTTPSConnection(host='h', port=443): {_REFUSED}", False, ""),
    (Aria2cProvider, "errorCode=1 Network problem has occurred. cause:refused", True,
     "proxy_unreachable"),
    (Aria2cProvider, "errorCode=1 Network problem has occurred. cause:refused", False, ""),
    (Aria2cProvider, "errorCode=3 Resource not found", True, ""),
], ids=["http", "socks", "retried", "direct", "aria2", "aria2-direct", "aria2-404"])
def test_download_error_names_the_dead_proxy(tmp_path, provider, output, proxied, reason):
    from paths import AppPaths
    got = provider(AppPaths(app_dir=tmp_path)).failure_reason(output, proxied=proxied)
    assert got == reason


def test_dead_proxy_has_a_message_in_both_languages():
    from screens.messages import error_text
    for language in ("ru", "en"):
        s = Locale.load(language)
        assert s.err_proxy_unreachable
        assert error_text("Exit code 1 (proxy_unreachable)", s) == s.err_proxy_unreachable
