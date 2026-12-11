"""ToolsController: обновление инструментов — защита загрузок и итог после ошибок."""

import asyncio
from types import SimpleNamespace

from events import EventBus, ToolProgressMessageEvent
from state import AppState
from controllers.tools_controller import ToolsController


class FakeTools:
    is_checking = False
    needs_update = False

    def __init__(self, had_errors=False):
        self.had_errors = had_errors
        self.calls = []

    async def update_all(self, specs, state, proxy, on_status, on_progress, on_done):
        self.calls.append("update")
        on_done(self.had_errors)

    async def check_all(self, *args, **kwargs):
        self.calls.append("check")


def _controller(tools, running=False):
    bus, messages = EventBus(), []
    bus.on(ToolProgressMessageEvent, lambda e: messages.append(e.key))
    svc = SimpleNamespace(
        tools=tools, tool_resolver=SimpleNamespace(managed_overrides=["ffmpeg"]),
        state=AppState(), bus=bus,
        downloads=SimpleNamespace(has_running_processes=lambda: running))
    return ToolsController(svc, task_runner=lambda *a: None), messages, svc


def test_update_refused_while_downloads_or_seeds_run():
    tools = FakeTools()
    ctrl, messages, _ = _controller(tools, running=True)
    asyncio.run(ctrl._update_tools())
    assert tools.calls == [] and messages == ["busy"]


def test_partial_failure_still_rechecks_and_keeps_error_summary():
    tools = FakeTools(had_errors=True)
    ctrl, messages, svc = _controller(tools)
    asyncio.run(ctrl._update_tools())
    assert tools.calls == ["update", "check"]           # перепроверка всегда
    assert messages[-1] == "done_errors"                # итог установки не затёрт
    assert svc.state.managed_overrides == ["ffmpeg"]    # выбор копий сохранён
