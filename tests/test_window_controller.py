"""WindowController: закрытие при живых загрузках — только с подтверждением."""

import asyncio
from types import SimpleNamespace

import flet as ft

from controllers.window_controller import WindowController
from events import AppClosingEvent, EventBus
from state import AppState


class _Window(SimpleNamespace):
    def __init__(self):
        super().__init__(width=600, height=700, left=10, top=10,
                         prevent_close=True, on_event=None, destroyed=False)

    async def destroy(self):
        self.destroyed = True


class _Page(SimpleNamespace):
    def __init__(self):
        super().__init__(window=_Window(), dialogs=[], platform=ft.PagePlatform.WINDOWS)

    def show_dialog(self, dlg):
        self.dialogs.append(dlg)

    def pop_dialog(self):
        self.dialogs.pop()

    def update(self):
        pass


def _controller(running: bool):
    bus, closing = EventBus(), []
    bus.on(AppClosingEvent, closing.append)
    svc = SimpleNamespace(state=AppState(), bus=bus,
                          downloads=SimpleNamespace(has_running_processes=lambda: running))
    page = _Page()
    return WindowController(page, svc), page, closing


def test_exit_without_downloads_closes_immediately():
    ctrl, page, closing = _controller(running=False)
    asyncio.run(ctrl.request_exit())
    assert page.window.destroyed and closing and page.dialogs == []


def test_exit_with_running_downloads_asks_first_and_cancel_keeps_window():
    ctrl, page, closing = _controller(running=True)
    asyncio.run(ctrl.request_exit())
    assert not page.window.destroyed and closing == []
    [dlg] = page.dialogs
    cancel, close_anyway = dlg.actions
    cancel.on_click(None)
    assert page.dialogs == [] and not page.window.destroyed

    asyncio.run(ctrl.request_exit())
    asyncio.run(page.dialogs[-1].actions[1].on_click(None))
    assert page.window.destroyed and closing


def test_repeated_close_shows_one_dialog():
    ctrl, page, _closing = _controller(running=True)
    asyncio.run(ctrl.request_exit())
    asyncio.run(ctrl.request_exit())
    assert len(page.dialogs) == 1
    page.dialogs[0].actions[0].on_click(None)             # «Отмена»
    asyncio.run(ctrl.request_exit())
    assert len(page.dialogs) == 1                          # снова можно спросить


def test_non_windows_uses_conservative_area(monkeypatch):
    import controllers.window_controller as wc
    from config import WindowConfig
    monkeypatch.setattr(wc.os, "name", "posix")
    area = wc.monitor_work_area(WindowConfig(left=2560, top=0))
    assert WindowConfig(left=2560, top=0).clamped_to(area).left == 1920 - 600
