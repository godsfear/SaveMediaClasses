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
    from managers.app_activity import AppActivity
    svc = SimpleNamespace(state=AppState(), bus=bus,
                          downloads=SimpleNamespace(has_running_processes=lambda: running),
                          activity=AppActivity(lambda: running))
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


# ── Геометрия окна (план 2, шаг 5.1) ──────────────────────────────────────────

import controllers.window_controller as window_module   # noqa: E402
from config import WindowConfig                          # noqa: E402


def _geometry_controller(monkeypatch, hwnd=None, placement=None):
    calls = []
    monkeypatch.setattr(window_module, "own_window_handle", lambda: hwnd)
    monkeypatch.setattr(window_module, "get_window_placement", lambda h: placement)
    monkeypatch.setattr(window_module, "set_window_placement",
                        lambda h, rect: calls.append((h, rect)) or True)
    monkeypatch.setattr(window_module, "monitor_work_area", lambda geo: None)
    ctrl, page, _closing = _controller(running=False)
    page.window.minimized = page.window.maximized = False
    return ctrl, page, calls


def test_built_app_saves_normal_rect_from_windows_even_when_maximized(monkeypatch):
    ctrl, page, _ = _geometry_controller(monkeypatch, hwnd=42,
                                         placement=((100, 50, 900, 750), True))
    ctrl.save()
    geo = ctrl._svc.state.window
    assert geo.placement == (100, 50, 900, 750) and geo.maximized is True


def test_minimized_or_maximized_window_does_not_overwrite_normal_geometry(monkeypatch):
    """Запуск из исходников: Flet отдаёт размеры свёрнутого (-32000) или
    развёрнутого окна — нормальную геометрию они не затирают."""
    ctrl, page, _ = _geometry_controller(monkeypatch)
    before = ctrl._svc.state.window
    page.window.minimized = True
    page.window.left, page.window.top, page.window.width = -32000, -32000, 160
    ctrl.save()
    assert ctrl._svc.state.window == before

    page.window.minimized, page.window.maximized = False, True
    page.window.width, page.window.height = 2560, 1400
    ctrl.save()
    geo = ctrl._svc.state.window
    assert geo.maximized is True and (geo.width, geo.height) == (before.width, before.height)


def test_saved_placement_is_applied_through_windows_and_maximized_restored(monkeypatch):
    ctrl, page, calls = _geometry_controller(monkeypatch, hwnd=42)
    ctrl._svc.state.window = WindowConfig(placement=(100, 50, 900, 750), maximized=True)
    page.window.left = "untouched"
    ctrl.apply_geometry()
    assert calls == [(42, (100, 50, 900, 750))]
    assert page.window.left == "untouched"     # Flet не двигает окно поверх Windows
    ctrl.reveal()
    assert page.window.visible is True and page.window.maximized is True


def test_without_placement_logical_geometry_is_used(monkeypatch):
    """Конфиг ≤ 1.3.1 или запуск из исходников — прежний путь через page.window."""
    ctrl, page, calls = _geometry_controller(monkeypatch, hwnd=None)
    ctrl._svc.state.window = WindowConfig(width=700, height=720, left=30, top=40,
                                          placement=(1, 2, 3, 4))
    ctrl.apply_geometry()
    assert calls == []
    assert (page.window.width, page.window.height, page.window.left, page.window.top) == \
        (700, 720, 30, 40)


def test_window_config_roundtrip_and_bad_placement_ignored():
    geo = WindowConfig(placement=(-1920, 0, -1000, 900), maximized=True)
    assert WindowConfig.from_dict(geo.to_dict()) == geo
    for bad in ([1, 2, 3], [10, 10, 5, 5], "x", [1, "a", 3, 4]):
        assert WindowConfig.from_dict({"placement": bad}).placement is None
    assert WindowConfig.from_dict({"maximized": "yes"}).maximized is False


def test_win32_helpers_do_not_fail_without_a_flutter_window():
    """В процессе тестов окна Flutter нет: функции честно отвечают «нет»."""
    assert window_module.own_window_handle() is None


def test_exit_during_tool_update_asks_with_the_reason():
    """Обновление инструментов идёт (winget может быть посреди установки):
    закрытие убило бы его — сначала подтверждение с этой причиной (план 3, 8.4)."""
    from i18n import Locale
    from managers.app_activity import AppActivity
    ctrl, page, closing = _controller(running=False)
    ctrl._svc.activity = AppActivity(lambda: False)
    ctrl._svc.activity.tools_updating = True
    asyncio.run(ctrl.request_exit())
    [dlg] = page.dialogs
    assert dlg.content.value == Locale.load(ctrl._svc.state.language).close_confirm_tools
    assert not page.window.destroyed and closing == []


# ── Сбой сохранения при выходе (план 4, шаг 11.5; R69) ────────────────────────

def _failing_save(ctrl, closing):
    """config.json не записывается; запись — до AppClosingEvent."""
    order = []
    ctrl._svc.config_mgr = SimpleNamespace(config_file="C:/ro/config.json")
    ctrl._svc.bus.on(AppClosingEvent, lambda e: order.append("closing"))
    ctrl.persister = SimpleNamespace(flush=lambda: order.append("save") or False)
    return order


def test_failed_save_on_exit_keeps_the_window_and_asks():
    """Сбой финальной записи: окно не закрывается, загрузки живы (нет
    AppClosingEvent), диалог «Закрыть без сохранения / Отмена»."""
    from i18n import Locale
    ctrl, page, closing = _controller(running=False)
    order = _failing_save(ctrl, closing)
    asyncio.run(ctrl.request_exit())
    assert not page.window.destroyed and closing == [] and order == ["save"]
    [dlg] = page.dialogs
    s = Locale.load(ctrl._svc.state.language)
    cancel, close = dlg.actions
    assert (cancel.content, close.content) == (s.btn_cancel, s.btn_close_unsaved)
    assert "C:/ro/config.json" in dlg.content.value
    asyncio.run(ctrl.request_exit())                      # повторный крестик
    assert len(page.dialogs) == 1
    cancel.on_click(None)
    assert page.dialogs == [] and not page.window.destroyed
    asyncio.run(ctrl.request_exit())
    asyncio.run(page.dialogs[-1].actions[1].on_click(None))
    assert page.window.destroyed and closing and order[-1] == "closing"


def test_saved_config_is_written_before_the_app_closes():
    ctrl, page, closing = _controller(running=False)
    order = []
    ctrl._svc.bus.on(AppClosingEvent, lambda e: order.append("closing"))
    ctrl.persister = SimpleNamespace(flush=lambda: order.append("save") or True)
    asyncio.run(ctrl.request_exit())
    assert order == ["save", "closing"] and page.window.destroyed


def test_exit_for_the_installer_offers_no_cancel_when_saving_fails():
    """Установщик уже ждёт выхода: отменить закрытие нельзя — только
    сообщить и закрыть без сохранения."""
    from i18n import Locale
    ctrl, page, closing = _controller(running=False)
    _failing_save(ctrl, closing)
    asyncio.run(ctrl.exit_for_install())
    [dlg] = page.dialogs
    assert [b.content for b in dlg.actions] == [
        Locale.load(ctrl._svc.state.language).btn_close_unsaved]
    asyncio.run(dlg.actions[0].on_click(None))
    assert page.window.destroyed and closing


def test_exit_for_the_installer_is_not_blocked_by_an_open_exit_dialog():
    """Открыт диалог «Идут загрузки», загрузки закончились, установщик
    запущен: выход ради него не ждёт ответа на диалог — иначе через 60 с
    установщик убьёт приложение без сохранения (ревью фазы 11)."""
    ctrl, page, closing = _controller(running=True)
    asyncio.run(ctrl.request_exit())
    assert len(page.dialogs) == 1
    asyncio.run(ctrl.exit_for_install())
    assert page.window.destroyed and closing and page.dialogs == []


def test_unexpected_save_error_still_lets_the_window_close():
    """Сбой записи не OSError (ошибка сериализации): окно не становится
    незакрываемым — предлагается закрыть без сохранения."""
    ctrl, page, closing = _controller(running=False)
    ctrl._svc.config_mgr = SimpleNamespace(config_file="C:/cfg/config.json")

    def boom():
        raise TypeError("not serializable")

    ctrl.persister = SimpleNamespace(flush=boom)
    asyncio.run(ctrl.request_exit())
    [dlg] = page.dialogs
    asyncio.run(dlg.actions[-1].on_click(None))
    assert page.window.destroyed and closing
