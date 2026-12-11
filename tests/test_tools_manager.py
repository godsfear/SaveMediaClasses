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
    """Системный «бинарник» — текущий интерпретатор (или отсутствует)."""

    def __init__(self, path: str):
        self.path = path

    def configure(self, detectors) -> None:
        pass

    def resolve(self, filename: str) -> ToolLocation:
        return ToolLocation(path=self.path, origin=ToolOrigin.SYSTEM) if self.path else ToolLocation()

    def managed(self, filename: str) -> ToolLocation:
        return ToolLocation()

    def prefer_managed(self, filename: str, enabled: bool = True) -> None:
        pass

    def process_env(self) -> dict:
        return dict(os.environ)


def _check(tool: FakeTool, binary_path: str = sys.executable, tmp_path=None):
    manager = ToolsManager(AppPaths(app_dir=tmp_path), StubResolver(binary_path))
    local, remote = {}, {}
    asyncio.run(manager.check_all(
        [tool], AppState(), None,
        on_local_version=lambda b, v: local.__setitem__(b, v),
        on_remote_done=lambda b, loc, rem, st: remote.__setitem__(b, (loc, rem, st)),
    ))
    return manager, local, remote


def test_same_version_is_ok(tmp_path):
    manager, local, remote = _check(FakeTool(remote="1.2.3"), tmp_path=tmp_path)
    assert local == {"fake": "1.2.3"}
    assert remote == {"fake": ("1.2.3", "1.2.3", STATUS_OK)}
    assert manager.needs_update is False


def test_newer_remote_needs_update(tmp_path):
    manager, _, remote = _check(FakeTool(remote="1.10.0"), tmp_path=tmp_path)
    assert remote["fake"][2] == STATUS_OUTDATED
    assert manager.needs_update is True


def test_network_error_is_reported_not_raised(tmp_path):
    tool = FakeTool(remote=httpx.ConnectError("offline"))
    manager, _, remote = _check(tool, tmp_path=tmp_path)
    assert remote["fake"] == ("1.2.3", VersionError.REMOTE_ERROR, STATUS_ERROR)
    assert manager.needs_update is False      # без удалённой версии обновлять нечем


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
