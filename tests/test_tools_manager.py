"""ToolsManager.check_all: характеризация проверки локальной и удалённой версии.

Инструмент-заглушка запускает настоящий процесс (интерпретатор Python печатает
«версию»), поэтому проверяется весь путь: резолвер → процесс → разбор → сеть →
классификация → needs_update."""

import asyncio
import os
import re
import sys

import httpx
import pytest

from config import BinaryDef, CommandSpec, ToolConfig, VersionError
from managers.tool_resolver import ToolLocation, ToolOrigin
from managers.tool_specs import (
    STATUS_ERROR, STATUS_MISSING, STATUS_OK, STATUS_OUTDATED, BaseTool,
)
from managers.tool_registry import YtDlpTool
from managers.tools_manager import ToolsManager
from paths import AppPaths
from state import AppState


class FakeTool(BaseTool):
    name = "fake"

    def __init__(self, remote="1.2.3", printed="fake version 1.2.3"):
        self.remote = remote
        self.printed = printed

    def default_config(self) -> ToolConfig:
        probe = CommandSpec(args=("-c", f"print({self.printed!r})"))
        return ToolConfig(binaries={
            "fake": BinaryDef(filename="fake", version_probe=probe, is_primary=True),
        })

    def parse_version(self, binary, output: str) -> str:
        m = re.search(r"\d+(?:\.\d+)+", output)
        return m.group(0) if m else ""

    async def fetch_remote_version(self, client, url: str) -> str:
        if isinstance(self.remote, Exception):
            raise self.remote
        return self.remote

    async def install(self, ctx) -> None:
        raise NotImplementedError


class StubResolver:
    """Системный «бинарник» — текущий интерпретатор (или отсутствует);
    управляемая копия — по желанию теста."""

    def __init__(self, path: str, managed_path: str = ""):
        self.path = path
        self.managed_path = managed_path
        self.overrides: set[str] = set()

    def configure(self, detectors) -> None:
        pass

    def executable(self, name: str) -> str:
        """Менеджер пакетов — по абсолютному пути (как ToolResolver.executable)."""
        return f"C:/Windows/managers/{name}.exe"

    def system(self, filename: str) -> ToolLocation:
        return ToolLocation(path=self.path, origin=ToolOrigin.SYSTEM) if self.path else ToolLocation()

    def resolve(self, filename: str) -> ToolLocation:
        return self.system(filename)

    def managed(self, filename: str) -> ToolLocation:
        return (ToolLocation(path=self.managed_path, origin=ToolOrigin.MANAGED)
                if self.managed_path else ToolLocation())

    def prefer_managed(self, filename: str, enabled: bool = True) -> None:
        (self.overrides.add if enabled else self.overrides.discard)(filename)

    def process_env(self) -> dict:
        return dict(os.environ)


def _check(tool: FakeTool, binary_path: str = sys.executable, tmp_path=None):
    manager = ToolsManager(AppPaths(app_dir=tmp_path), StubResolver(binary_path))
    local, done = {}, []
    asyncio.run(manager.check_all(
        [tool], AppState(), None,
        on_local_version=lambda b, v: local.__setitem__(b, v),
        on_remote_done=done.append,
    ))
    # Итог — в ToolsStatus; колбэк лишь сообщает, какой бинарник готов.
    versions = manager.status.versions
    assert done == list(versions)
    remote = {b: (v.current, v.latest, v.status) for b, v in versions.items()}
    return manager, local, remote


def test_same_version_is_ok(tmp_path):
    manager, local, remote = _check(FakeTool(remote="1.2.3"), tmp_path=tmp_path)
    assert local == {"fake": "1.2.3"}
    assert remote == {"fake": ("1.2.3", "1.2.3", STATUS_OK)}
    assert manager.needs_update is False
    # Итог проверки — у менеджера (ToolsStatus): из него кэш и панель.
    assert manager.has_results
    assert manager.status.versions["fake"].status == STATUS_OK


def test_newer_remote_needs_update(tmp_path):
    manager, _, remote = _check(FakeTool(remote="1.10.0"), tmp_path=tmp_path)
    assert remote["fake"][2] == STATUS_OUTDATED
    assert manager.needs_update is True


def test_network_error_is_reported_not_raised(tmp_path):
    tool = FakeTool(remote=httpx.ConnectError("offline"))
    manager, _, remote = _check(tool, tmp_path=tmp_path)
    assert remote["fake"] == ("1.2.3", VersionError.REMOTE_ERROR, STATUS_ERROR)
    assert manager.needs_update is False      # без удалённой версии обновлять нечем


@pytest.mark.parametrize("enabled", [True, False])
def test_failed_check_remembers_that_the_proxy_did_not_answer(tmp_path, enabled):
    manager = ToolsManager(AppPaths(app_dir=tmp_path), StubResolver(sys.executable))
    state = AppState(proxy_enabled=enabled, proxy_address="http://127.0.0.1:1")
    asyncio.run(manager.check_all([FakeTool(remote=httpx.ConnectError("refused"))], state,
                                  state.effective_proxy(), on_local_version=lambda *a: None,
                                  on_remote_done=lambda *a: None))
    assert manager.status.proxy_failed is enabled


def test_missing_binary_needs_install(tmp_path):
    manager, local, remote = _check(FakeTool(), binary_path="", tmp_path=tmp_path)
    assert local == {"fake": VersionError.MISSING}
    assert remote["fake"][2] == STATUS_MISSING
    assert manager.needs_update is True


@pytest.mark.parametrize("bad_output", ["", "no digits here"])
def test_unparsable_local_version_is_call_error_and_reinstalled(tmp_path, bad_output):
    manager, local, remote = _check(FakeTool(printed=bad_output), tmp_path=tmp_path)
    assert local == {"fake": VersionError.CALL_ERROR}
    assert remote["fake"][2] == STATUS_ERROR
    assert manager.needs_update is True


def test_slow_binary_times_out_without_reinstall(tmp_path):
    """Не ответил за version_probe — TIMEOUT, не «сломан»: не переустанавливаем."""
    tool = FakeTool()
    tool.default_config = lambda: ToolConfig(binaries={"fake": BinaryDef(
        filename="fake", is_primary=True,
        version_probe=CommandSpec(args=("-c", "import time; time.sleep(30)")))})
    state = AppState()
    state.timeouts.version_probe = 1.0
    manager = ToolsManager(AppPaths(app_dir=tmp_path), StubResolver(sys.executable))
    local = {}
    asyncio.run(manager.check_all(
        [tool], state, None,
        on_local_version=lambda b, v: local.__setitem__(b, v),
        on_remote_done=lambda *a: None))
    assert local == {"fake": VersionError.TIMEOUT}
    assert manager.needs_update is False


# ── Выбор между системной и управляемой копией ────────────────────────────────

from managers.tools_manager import prefer_managed_copy   # noqa: E402


@pytest.mark.parametrize("system,managed,expected", [
    ("1.0", "1.1", True),                         # управляемая новее
    ("1.1", "1.1", False),                        # равные — система первой
    ("1.2", "1.1", False),
    (VersionError.CALL_ERROR, "1.0", True),       # система сломана
    ("1.0", VersionError.CALL_ERROR, False),      # управляемая сломана
    (VersionError.TIMEOUT, VersionError.CALL_ERROR, False),
])
def test_prefer_managed_copy(system, managed, expected):
    assert prefer_managed_copy(system, managed) is expected


def _check_with(tmp_path, tool, resolver):
    manager = ToolsManager(AppPaths(app_dir=tmp_path), resolver)
    asyncio.run(manager.check_all([tool], AppState(), None,
                                  on_local_version=lambda *a: None,
                                  on_remote_done=lambda *a: None))


def test_updated_system_copy_takes_over_from_managed(tmp_path):
    """Систему обновили (winget) — управляемая копия больше не нужна."""
    resolver = StubResolver(sys.executable, managed_path=sys.executable)
    resolver.overrides.add("fake")
    _check_with(tmp_path, FakeTool(remote="1.2.3"), resolver)
    assert resolver.overrides == set()


def test_offline_check_keeps_newer_managed_copy(tmp_path):
    """Без сети удалённая версия неизвестна — выбор не «прыгает» на старую систему."""
    resolver = StubResolver(sys.executable, managed_path=str(tmp_path / "fake.exe"))
    resolver.overrides.add("fake")
    manager = ToolsManager(AppPaths(app_dir=tmp_path), resolver)

    async def probe(spec, binary, timeout, location=None):
        managed = location is not None and location.origin == ToolOrigin.MANAGED
        return "2.0" if managed else "1.0"

    manager._probe_local_version = probe
    asyncio.run(manager.check_all([FakeTool(remote=httpx.ConnectError("offline"))],
                                  AppState(), None,
                                  on_local_version=lambda *a: None,
                                  on_remote_done=lambda *a: None))
    assert resolver.overrides == {"fake"}


def test_parser_crash_is_one_binarys_call_error_not_whole_check(tmp_path):
    class CrashingParser(FakeTool):
        def parse_version(self, binary, output):
            raise IndexError("unexpected output")

    manager, local, remote = _check(CrashingParser(), tmp_path=tmp_path)
    assert local == {"fake": VersionError.CALL_ERROR}
    assert "fake" in remote                          # проверка дошла до конца


def test_update_installs_missing_tool_and_prefers_its_managed_copies(tmp_path):
    """Установленный приложением инструмент запускается из tools (а не
    отсутствующей системной копией) — для каждого его бинарника."""
    installed = []

    class TwoBinaryTool(FakeTool):
        def default_config(self) -> ToolConfig:
            cfg = super().default_config()
            cfg.binaries["fake-probe"] = BinaryDef(filename="fake-probe")
            return cfg

        async def install(self, ctx) -> None:
            installed.append(ctx.download_url)

    tool = TwoBinaryTool(remote="1.2.3")
    resolver = StubResolver("")                       # в системе нет
    manager = ToolsManager(AppPaths(app_dir=tmp_path), resolver)
    asyncio.run(manager.check_all([tool], AppState(), None,
                                  on_local_version=lambda *a: None,
                                  on_remote_done=lambda *a: None))
    assert manager.needs_update
    statuses, done = [], []
    asyncio.run(manager.update_all([tool], AppState(), None,
                                   on_status=lambda *a: statuses.append(a[1]),
                                   on_progress=lambda pct: None,
                                   on_done=lambda *a, **kw: done.append(a)))
    assert installed == [""] and statuses == ["downloading", "ok"]
    assert resolver.overrides == {"fake", "fake-probe"}


def test_tool_replacement_waits_while_downloads_run(tmp_path):
    """Загрузку начали, пока ставились предыдущие инструменты: замену
    следующего откладываем (статус "busy"), а не ломаем работающий процесс."""
    installed = []

    class Tool(FakeTool):
        def __init__(self, name):
            super().__init__(remote="1.2.3")
            self.name = name

        def default_config(self) -> ToolConfig:
            return ToolConfig(binaries={self.name: BinaryDef(filename=self.name,
                                                             is_primary=True)})

        async def install(self, ctx) -> None:
            installed.append(self.name)

    first, second = Tool("first"), Tool("second")
    manager = ToolsManager(AppPaths(app_dir=tmp_path), StubResolver(""))
    state = AppState(tools={t.name: t.default_config() for t in (first, second)})
    asyncio.run(manager.check_all([first, second], state, None,
                                  on_local_version=lambda *a: None,
                                  on_remote_done=lambda *a: None))
    statuses = []
    asyncio.run(manager.update_all([first, second], state, None,
                                   on_status=lambda name, code, _d: statuses.append((name, code)),
                                   on_progress=lambda pct: None,
                                   on_done=lambda *a, **kw: None,
                                   busy=lambda: bool(installed)))   # «загрузка» после первого
    assert installed == ["first"]
    assert ("second", "busy") in statuses and ("second", "downloading") not in statuses


# ── Один путь установки бинарника (план 2, шаг 5.3) ───────────────────────────

def _install_ctx(tmp_path, body, verify, sums=None):
    """Релиз yt-dlp: сам exe и SHA2-256SUMS того же релиза (по умолчанию —
    с верным хешем body)."""
    import hashlib

    from managers.tool_specs import InstallContext

    if sums is None:
        sums = f"{hashlib.sha256(body).hexdigest()}  yt-dlp.exe\n"

    def respond(request):
        if request.url.path.endswith("/SHA2-256SUMS"):
            return httpx.Response(200, text=sums)
        return httpx.Response(200, content=body)

    transport = httpx.MockTransport(respond)
    client = httpx.AsyncClient(transport=transport)
    state = AppState(tools={"yt-dlp": YtDlpTool().default_config()})
    ctx = InstallContext(client=client, tools_dir=str(tmp_path / "tools"),
                         ext=".exe" if os.name == "nt" else "", download_url="https://x/yt-dlp.exe",
                         on_progress=lambda pct: None, state=state, verify=verify)
    return ctx, client


@pytest.mark.skipif(sys.platform != "win32", reason="занятый exe — поведение Windows")
def test_ytdlp_update_replaces_a_running_exe(tmp_path):
    """yt-dlp.exe занят (идёт запрос превью): прямую перезапись Windows не даёт
    (WinError 5) — замена через .bak проходит, процесс продолжает работать."""
    import shutil
    import subprocess
    system32 = os.path.join(os.environ["SystemRoot"], "System32")
    tools = tmp_path / "tools"
    tools.mkdir()
    shutil.copy(os.path.join(system32, "PING.EXE"), tools / "yt-dlp.exe")
    running = subprocess.Popen([str(tools / "yt-dlp.exe"), "-n", "30", "127.0.0.1"],
                               stdout=subprocess.DEVNULL)
    new_exe = open(os.path.join(system32, "whoami.exe"), "rb").read()

    async def verify(binary, path):
        return True

    async def run():
        ctx, client = _install_ctx(tmp_path, new_exe, verify)
        async with client:
            return await YtDlpTool().install(ctx)

    try:
        asyncio.run(run())
        assert (tools / "yt-dlp.exe").read_bytes() == new_exe, "новый exe не встал на место"
        assert running.poll() is None, "прежний процесс завершился"
        assert not list(tools.glob(".staging-*")), _staging_report(tools)
    finally:
        running.kill()


def _staging_report(tools):
    """Что осталось от staging — чтобы редкое падение (антивирус) было понятно."""
    return f"staging остался: {[str(p) for p in tools.rglob('*') if '.staging-' in str(p)]}"


def test_html_instead_of_binary_is_rejected_and_old_copy_kept(tmp_path):
    """Провайдер вернул HTML (капча, страница входа) — проверка запуском его
    отвергает, установленный бинарник не тронут."""
    tools = tmp_path / "tools"
    tools.mkdir()
    exe = tools / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp")
    exe.write_bytes(b"working build")
    manager = ToolsManager(AppPaths(app_dir=tmp_path), StubResolver(""))
    tool = YtDlpTool()

    async def verify(binary, path):
        return await manager._verify_download(tool, binary, path, timeout=5)

    async def run():
        ctx, client = _install_ctx(tmp_path, b"<html>captcha</html>", verify)
        async with client:
            await tool.install(ctx)

    with pytest.raises(RuntimeError):
        asyncio.run(run())
    assert exe.read_bytes() == b"working build", "рабочая копия затёрта"
    assert not list(tools.glob(".staging-*")), _staging_report(tools)


# ── Пакетные менеджеры (план 2, шаг 5.4) ──────────────────────────────────────

import managers.tools_manager as tools_module            # noqa: E402
from managers.infra.process import ProcessResult        # noqa: E402

_WINGET_TABLE = """Name  Id  Version  Available  Source
-----------------------------------------------------
Fake  Vendor.Fake  1.0.0  {available}  winget
"""


class WingetResolver(StubResolver):
    """Системный «fake» установлен через winget (Vendor.Fake)."""

    def system(self, filename: str) -> ToolLocation:
        return ToolLocation(path=self.path, origin=ToolOrigin.SYSTEM,
                            manager="winget", package_id="Vendor.Fake")


def _with_winget(monkeypatch, check, upgrade=None):
    """winget — подставной (check/upgrade: ProcessResult или исключение),
    остальные процессы (version_probe) — настоящие. Возвращает вызовы winget."""
    real, calls = tools_module.run_process, []

    async def fake(cmd, **kwargs):
        # И голое имя: подставка не должна пропустить настоящий winget.
        if cmd and os.path.splitext(os.path.basename(cmd[0]))[0].lower() == "winget":
            calls.append(list(cmd))
            result = check if cmd[1] == "list" else upgrade
            if isinstance(result, Exception):
                raise result
            return result
        return await real(cmd, **kwargs)

    monkeypatch.setattr(tools_module, "run_process", fake)
    return calls


def _ok(text):
    return ProcessResult(0, text.encode(), False)


def _check_winget(tmp_path, tool):
    manager = ToolsManager(AppPaths(app_dir=tmp_path), WingetResolver(sys.executable))
    remote = {}
    asyncio.run(manager.check_all(
        [tool], AppState(tools={"fake": tool.default_config()}), None,
        on_local_version=lambda *a: None,
        on_remote_done=lambda b: remote.update({b: manager.status.versions[b].latest})))
    return manager, remote


def test_winget_target_version_is_used_when_table_lists_an_update(tmp_path, monkeypatch):
    _with_winget(monkeypatch, _ok(_WINGET_TABLE.format(available="2.0.0")))
    manager, remote = _check_winget(tmp_path, FakeTool(remote="9.9.9"))
    assert remote == {"fake": "2.0.0"}                       # не HTTP-источник
    assert manager.status.remote_manager == {"fake": "winget"}


def test_package_known_without_update_means_installed_version_is_latest(tmp_path, monkeypatch):
    _with_winget(monkeypatch, _ok(_WINGET_TABLE.format(available="2.0.0").replace(
        "Vendor.Fake", "Other.Package")))
    _manager, remote = _check_winget(tmp_path, FakeTool(remote="9.9.9"))
    assert remote == {"fake": "1.2.3"}                       # == локальная (FakeTool печатает 1.2.3)


def test_failed_or_unrecognized_winget_check(tmp_path, monkeypatch):
    """Сбой проверки winget — HTTP-источник; нераспознанный вывод — «неизвестно»."""
    _with_winget(monkeypatch, ProcessResult(1, b"error", False))
    _manager, remote = _check_winget(tmp_path, FakeTool(remote="9.9.9"))
    assert remote == {"fake": "9.9.9"}

    _with_winget(monkeypatch, _ok("Fake Vendor.Fake 1.0.0 -> 2.0.0"))
    _manager, remote = _check_winget(tmp_path, FakeTool(remote="9.9.9"))
    assert remote == {"fake": VersionError.UNKNOWN}


def test_system_upgrade_command_choice(tmp_path, monkeypatch):
    calls = _with_winget(monkeypatch, None, upgrade=_ok(""))
    manager = ToolsManager(AppPaths(app_dir=tmp_path), StubResolver(sys.executable))
    tool = FakeTool()
    state = AppState(tools={"fake": tool.default_config()})
    assert asyncio.run(manager._try_system_upgrade(
        tool, state, "C:/x/fake.exe", 5, None, "winget", "Vendor.Fake"))
    assert calls[-1][:4] == ["C:/Windows/managers/winget.exe", "upgrade", "--id", "Vendor.Fake"]
    # Без менеджера и без self-update — обновлять системную копию нечем.
    assert not asyncio.run(manager._try_system_upgrade(tool, state, "C:/x/fake.exe", 5, None))


@pytest.mark.parametrize("receipt,upgrade,expected", [
    ('requirements = [{ name = "yt-dlp" }]', None,
     ["tool", "install", "--upgrade", "yt-dlp[curl-cffi,default]"]),
    ('requirements = [{ name = "yt-dlp" }, { name = "plugin" }]', None,
     ["tool", "upgrade", "yt-dlp"]),
    (None, None, ["tool", "upgrade", "yt-dlp"]),                       # записи uv нет
    ('requirements = [{ name = "yt-dlp" }]', ("tool", "upgrade", "--quiet", "{package_id}"),
     ["tool", "upgrade", "--quiet", "yt-dlp"]),                        # своя команда
], ids=["plain", "plugin", "no-receipt", "custom-command"])
def test_uv_copy_of_ytdlp_is_updated_with_its_extras(tmp_path, monkeypatch, receipt,
                                                    upgrade, expected):
    if receipt:
        (tmp_path / "yt-dlp").mkdir()
        (tmp_path / "yt-dlp" / "uv-receipt.toml").write_text(f"[tool]\n{receipt}\n")
    calls = []

    async def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _ok(str(tmp_path) if cmd[1:] == ["tool", "dir"] else "")

    monkeypatch.setattr("managers.tools_manager.run_process", fake_run)
    tool = YtDlpTool()
    state = AppState(tools={"yt-dlp": tool.default_config()})
    if upgrade:
        state.tooling.package_managers["uv"].upgrade = CommandSpec(upgrade)
    manager = ToolsManager(AppPaths(app_dir=tmp_path), StubResolver(sys.executable))
    assert asyncio.run(manager._try_system_upgrade(
        tool, state, "C:/x/yt-dlp.exe", 5, None, "uv", "yt-dlp"))
    assert calls[-1] == ["C:/Windows/managers/uv.exe", *expected]


def _update_winget_tool(tmp_path, monkeypatch, vendor, upgrade):
    installed, statuses = [], []

    class Tool(FakeTool):
        async def install(self, ctx):
            installed.append(True)

    tool = Tool(remote=vendor)
    _with_winget(monkeypatch, _ok(_WINGET_TABLE.format(available="2.0.0")), upgrade=upgrade)
    manager, _remote = _check_winget(tmp_path, tool)
    asyncio.run(manager.update_all([tool], AppState(tools={"fake": tool.default_config()}),
                                   None, on_status=lambda n, code, d: statuses.append(code),
                                   on_progress=lambda pct: None,
                                   on_done=lambda *a, **kw: None))
    return installed, statuses


def test_vendor_build_older_than_winget_target_is_not_downloaded(tmp_path, monkeypatch):
    """winget предлагает 2.0.0, upgrade не удался, сборка поставщика — 1.5:
    перекачка ничего не дала бы — статус «обновите через winget»."""
    installed, statuses = _update_winget_tool(tmp_path, monkeypatch, vendor="1.5",
                                              upgrade=ProcessResult(1, b"denied", False))
    assert installed == [] and statuses[-1] == "package"


@pytest.mark.parametrize("upgrade", [ProcessResult(1, b"denied", False), _ok("")],
                         ids=["upgrade-failed", "upgraded-but-still-old"])
def test_system_upgrade_falls_back_to_managed_copy_when_vendor_is_new(tmp_path, monkeypatch,
                                                                      upgrade):
    """winget не смог обновить или «обновил», а версия та же — управляемая
    копия от поставщика, раз она дотягивает до цели."""
    installed, statuses = _update_winget_tool(tmp_path, monkeypatch, vendor="2.1",
                                              upgrade=upgrade)
    assert installed == [True] and statuses[-1] == "ok"


def test_update_removes_staging_left_by_an_interrupted_install(tmp_path):
    stale = tmp_path / "tools" / ".staging-abc"
    stale.mkdir(parents=True)
    (stale / "yt-dlp.exe").write_bytes(b"half")
    manager = ToolsManager(AppPaths(app_dir=tmp_path), StubResolver(""))
    asyncio.run(manager.update_all([], AppState(), None, on_status=lambda *a: None,
                                   on_progress=lambda pct: None,
                                   on_done=lambda *a, **kw: None))
    assert not stale.exists()


@pytest.mark.parametrize("sums", [
    "0" * 64 + "  yt-dlp.exe\n",                 # хеш не тот (подмена, битая загрузка)
    "",                                           # файла нет в списке
], ids=["mismatch", "not-listed"])
def test_ytdlp_with_a_wrong_checksum_is_not_run_or_installed(tmp_path, sums):
    """Скачанный yt-dlp сверяется с SHA2-256SUMS того же релиза ДО пробного
    запуска: несовпадение — отказ, ничего не запускалось и не заменено
    (план 3, шаг 9.6)."""
    tools = tmp_path / "tools"
    tools.mkdir()
    exe = tools / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp")
    exe.write_bytes(b"working build")
    ran = []

    async def verify(binary, path):
        ran.append(path)
        return True

    async def run():
        ctx, client = _install_ctx(tmp_path, b"tampered build", verify, sums=sums)
        async with client:
            await YtDlpTool().install(ctx)

    with pytest.raises(RuntimeError, match="checksum"):
        asyncio.run(run())
    assert ran == [] and exe.read_bytes() == b"working build"
    assert not list(tools.glob(".staging-*")), _staging_report(tools)


def test_ytdlp_checksum_list_is_found_for_a_link_with_a_query(tmp_path):
    """Ссылка вида …/yt-dlp.exe?dl=1: имя в списке — yt-dlp.exe, список —
    в той же папке без query."""
    seen = []
    tools = tmp_path / "tools"

    async def verify(binary, path):
        return True

    async def run():
        ctx, client = _install_ctx(tmp_path, b"build", verify)
        ctx.download_url = "https://x/dl/yt-dlp.exe?dl=1"
        real_get = client.get

        async def get(url, **kw):
            seen.append(str(url))
            return await real_get(url, **kw)

        client.get = get
        async with client:
            await YtDlpTool().install(ctx)

    asyncio.run(run())
    assert seen[0] == "https://x/dl/SHA2-256SUMS"
    assert (tools / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp")).read_bytes() == b"build"


def test_package_manager_that_is_not_found_is_not_run(tmp_path, monkeypatch):
    """winget нет в системных папках PATH — не запускается по голому имени
    (иначе Windows взяла бы одноимённый exe из папки программы; R104)."""
    calls = _with_winget(monkeypatch, None, upgrade=_ok(""))
    resolver = StubResolver(sys.executable)
    resolver.executable = lambda name: ""
    manager = ToolsManager(AppPaths(app_dir=tmp_path), resolver)
    tool = FakeTool()
    state = AppState(tools={"fake": tool.default_config()})
    assert not asyncio.run(manager._try_system_upgrade(
        tool, state, "C:/x/fake.exe", 5, None, "winget", "Vendor.Fake"))
    assert calls == []


def test_yt_dlp_checks_and_updates_ignore_config_files():
    """yt-dlp.conf рабочей папки не действует на проверку версии и
    самообновление (--update-to чужого форка; класс R49 — R105)."""
    from managers.tool_registry import YtDlpTool
    tool = YtDlpTool()
    state = AppState()
    assert tool.self_update_command(state, "C:/x/yt-dlp.exe")[:3] == [
        "C:/x/yt-dlp.exe", "--ignore-config", "-U"]
    binary = tool.cfg(state).binaries["yt-dlp"]
    assert tool.version_command(binary, "C:/x/yt-dlp.exe") == [
        "C:/x/yt-dlp.exe", "--ignore-config", "--version"]
