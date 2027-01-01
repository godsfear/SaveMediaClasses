"""AppUpdateController: состояние кнопки About без виджетов."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

import controllers.app_update_controller as module
from controllers.app_update_controller import AppUpdateController
from events import EventBus, StatusMessageEvent
from managers.app_updater import AppRelease
from state import AppState


def _controller(monkeypatch, latest, *, running=False, self_update=True):
    async def fetch(proxy, timeout):
        if isinstance(latest, Exception):
            raise latest
        return latest

    monkeypatch.setattr(module, "fetch_latest", fetch)
    monkeypatch.setattr(module, "current_version", lambda paths: "1.2.0")
    monkeypatch.setattr(module, "can_self_update", lambda paths: self_update)
    bus, statuses, views = EventBus(), [], []
    bus.on(StatusMessageEvent, statuses.append)
    exited = []

    async def exit_app():
        exited.append(True)

    ctrl = AppUpdateController(AppState(), SimpleNamespace(), bus,
                               SimpleNamespace(has_running_processes=lambda: running),
                               exit_app)
    ctrl.on_change = views.append
    return ctrl, views, statuses


def _release(version):
    return AppRelease(version=version, page_url="https://page", asset_url="https://asset.zip")


def test_startup_check_announces_newer_version(monkeypatch):
    ctrl, views, statuses = _controller(monkeypatch, _release("1.3.0"))
    asyncio.run(ctrl.check_on_startup())
    assert ctrl.view.action == "install" and ctrl.view.version == "1.3.0"
    assert statuses and statuses[0].msg.severity == "warning"


def test_check_reports_latest_or_failure(monkeypatch):
    ctrl, views, _ = _controller(monkeypatch, _release("1.2.0"))
    asyncio.run(ctrl.check())
    assert views[0].busy and views[-1].message.key == "update_latest"
    assert ctrl.view.action == "check"

    ctrl, views, _ = _controller(monkeypatch, OSError("offline"))
    asyncio.run(ctrl.check())
    assert views[-1].message.key == "update_check_failed" and not views[-1].busy


@pytest.mark.parametrize("enabled, check_key, install_key", [
    (True, "err_proxy_unreachable", "err_proxy_unreachable"),
    (False, "update_check_failed", "update_failed"),
])
def test_dead_proxy_is_named_in_the_update_messages(monkeypatch, enabled, check_key, install_key):
    """Прокси забыли выключить: «не удалось проверить» причины не называло."""
    error = httpx.ConnectError("All connection attempts failed")
    ctrl, views, _ = _controller(monkeypatch, error)
    ctrl._state.proxy_enabled, ctrl._state.proxy_address = enabled, "socks5://127.0.0.1:1080"
    asyncio.run(ctrl.check())
    assert views[-1].message.key == check_key and not views[-1].busy

    async def download(*args):
        raise error

    monkeypatch.setattr(module, "download_release", download)
    asyncio.run(ctrl.install())
    assert views[-1].message.key == install_key and not views[-1].progress_visible


def test_source_run_offers_release_page_instead_of_install(monkeypatch):
    ctrl, _, _ = _controller(monkeypatch, _release("1.3.0"), self_update=False)
    asyncio.run(ctrl.check())
    assert ctrl.view.action == "open_page" and ctrl.view.page_url == "https://page"


def _stub_install(monkeypatch, ctrl, *, hold=None):
    """download_release/start_install/exit_app — подставные; hold — Event,
    которого ждёт скачивание (имитация долгой загрузки)."""
    calls = {"download": 0, "installed": [], "exited": 0}

    async def download(*args):
        calls["download"] += 1
        if hold is not None:
            await hold.wait()
        return SimpleNamespace(app_dir="new-dir", ready=True, version=args[0].version)

    async def start_install(release, app_dir, marker):
        calls["installed"].append(str(release.app_dir))

    async def exit_app():
        calls["exited"] += 1

    monkeypatch.setattr(module, "download_release", download)
    monkeypatch.setattr(module, "start_install", start_install)
    ctrl._exit_app = exit_app
    ctrl._paths = SimpleNamespace(app_dir="app", update_marker="marker")
    return calls


def test_downloads_started_during_update_download_are_not_interrupted(monkeypatch):
    """Загрузку начали, пока скачивалось обновление: установка ждёт кнопки
    «Установить сейчас», приложение не закрывается."""
    running = {"value": False}
    ctrl, views, _ = _controller(monkeypatch, _release("1.3.0"))
    ctrl._downloads = SimpleNamespace(has_running_processes=lambda: running["value"])
    calls = _stub_install(monkeypatch, ctrl)
    running["value"] = True                       # загрузка началась во время скачивания
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())
    assert calls["installed"] == [] and calls["exited"] == 0
    assert ctrl.view.action == "ready" and views[-1].message.key == "update_ready_busy"
    assert ctrl.needs_confirmation

    asyncio.run(ctrl.install_now())               # пользователь подтвердил в UI
    assert calls["installed"] == ["new-dir"] and calls["exited"] == 1


def test_double_click_downloads_update_once(monkeypatch):
    ctrl, _views, _ = _controller(monkeypatch, _release("1.3.0"))

    async def scenario():
        hold = asyncio.Event()
        calls = _stub_install(monkeypatch, ctrl, hold=hold)
        first = asyncio.ensure_future(ctrl.install())
        await asyncio.sleep(0)
        await ctrl.install()                      # второй клик, пока идёт первый
        hold.set()
        await first
        return calls

    asyncio.run(ctrl.check())
    calls = asyncio.run(scenario())
    assert calls["download"] == 1 and calls["installed"] == ["new-dir"]


def test_install_downloads_shows_progress_and_exits(monkeypatch):
    ctrl, views, _ = _controller(monkeypatch, _release("1.3.0"))
    installed, exited = [], []

    async def download(rel, proxy, timeout, on_progress):
        on_progress(0.5)
        return SimpleNamespace(app_dir="new-dir", ready=True, version=rel.version)

    async def exit_app():
        exited.append(True)

    async def start_install(release, app_dir, marker):
        installed.append(release.app_dir)

    monkeypatch.setattr(module, "download_release", download)
    monkeypatch.setattr(module, "start_install", start_install)
    ctrl._exit_app = exit_app
    ctrl._paths = SimpleNamespace(app_dir="app", update_marker="marker")
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())
    assert any(v.progress_visible and v.progress == 0.5 for v in views)
    assert [str(d) for d in installed] == ["new-dir"] and exited == [True]


def test_failed_install_reports_error_and_hides_progress(monkeypatch):
    ctrl, views, _ = _controller(monkeypatch, _release("1.3.0"))

    async def download(*args):
        raise OSError("disk full")

    monkeypatch.setattr(module, "download_release", download)
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())
    assert views[-1].message.key == "update_failed" and not views[-1].progress_visible
    assert not views[-1].busy


def test_blocked_installer_keeps_app_open_with_message(monkeypatch):
    ctrl, views, _ = _controller(monkeypatch, _release("1.3.0"))
    exited = []

    async def download(*args):
        return SimpleNamespace(app_dir="new-dir", ready=True, version=args[0].version)

    async def blocked(*args):
        raise module.InstallerNotStarted("did not start")

    async def exit_app():
        exited.append(True)

    monkeypatch.setattr(module, "download_release", download)
    monkeypatch.setattr(module, "start_install", blocked)
    ctrl._exit_app = exit_app
    ctrl._paths = SimpleNamespace(app_dir="app", update_marker="marker")
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())
    assert views[-1].message.key == "update_installer_blocked" and exited == []


def test_app_folder_write_check_runs_once_per_session(monkeypatch):
    """Пробная запись в папку программы — при создании контроллера, а не на
    каждую отрисовку About (план 2, шаг 6.5)."""
    probes = []
    ctrl, views, _ = _controller(monkeypatch, _release("9.9.9"))
    monkeypatch.setattr(module, "can_self_update", lambda paths: probes.append(1) or True)
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.check())
    assert probes == [] and views[-1].action == "install"


def test_source_run_startup_check_announces_nothing(monkeypatch):
    ctrl, views, statuses = _controller(monkeypatch, _release("9.9.9"))
    monkeypatch.setattr(module, "current_version", lambda paths: "dev")
    ctrl.version = "dev"
    asyncio.run(ctrl.check_on_startup())
    assert statuses == [] and views[-1].action == "check"


def test_source_run_manual_check_names_the_latest_release(monkeypatch):
    """Из исходников «Установлена последняя версия» было бы неправдой."""
    ctrl, views, _ = _controller(monkeypatch, _release("9.9.9"))
    ctrl.version = "dev"
    asyncio.run(ctrl.check())
    assert views[-1].message.key == "update_dev_latest"
    assert dict(views[-1].message.params) == {"version": "9.9.9"}


def test_install_now_after_temp_cleanup_asks_to_download_again(monkeypatch):
    """Ждали окончания загрузок, а очистка %TEMP% удалила скачанное: установщик
    не запускается (он упал бы после закрытия приложения) — «скачайте заново»
    (план 3, шаг 7.10)."""
    ctrl, views, _ = _controller(monkeypatch, _release("1.3.0"), running=True)
    calls = _stub_install(monkeypatch, ctrl)
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())                       # скачано, ждёт загрузок
    assert views[-1].action == "ready"
    ctrl._ready = SimpleNamespace(app_dir="gone", ready=False)
    asyncio.run(ctrl.install_now())
    assert calls["installed"] == [] and calls["exited"] == 0
    assert views[-1].message.key == "update_redownload" and views[-1].action == "install"


def test_update_result_reaches_the_status_bar_when_about_is_closed(monkeypatch):
    """About закрыли, пока шло скачивание: итог виден в строке статуса окна."""
    ctrl, _views, statuses = _controller(monkeypatch, _release("1.3.0"))

    async def download(*args):
        raise OSError("disk full")

    monkeypatch.setattr(module, "download_release", download)
    ctrl.on_change = None
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())
    assert [(m.msg.key, m.msg.severity) for m in statuses] == [("update_failed", "error")]


def test_app_update_waits_for_tool_update(monkeypatch):
    """Установщик закрыл бы приложение посреди обновления инструментов."""
    from managers.app_activity import AppActivity
    ctrl, views, statuses = _controller(monkeypatch, _release("1.3.0"))
    calls = _stub_install(monkeypatch, ctrl)
    ctrl._activity = AppActivity(lambda: False)
    ctrl._activity.tools_updating = True
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())
    assert calls["download"] == 0 and calls["exited"] == 0
    assert statuses[-1].msg.key == "update_wait_tools"


def test_app_installing_flag_is_set_while_the_installer_starts(monkeypatch):
    from managers.app_activity import AppActivity
    ctrl, _views, _statuses = _controller(monkeypatch, _release("1.3.0"))
    seen = []
    calls = _stub_install(monkeypatch, ctrl)
    ctrl._activity = AppActivity(lambda: False)

    async def start_install(release, app_dir, marker):
        seen.append(ctrl._activity.app_installing)

    monkeypatch.setattr(module, "start_install", start_install)
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())
    assert seen == [True] and calls["exited"] == 1


def test_tool_update_started_during_the_download_delays_the_install(monkeypatch):
    """«Обновить инструменты» нажали, пока скачивался релиз: установщик не
    запускается, обновление ждёт кнопки «Установить сейчас» (ревью фазы 8)."""
    from managers.app_activity import AppActivity
    ctrl, _views, statuses = _controller(monkeypatch, _release("1.3.0"))
    hold = asyncio.Event()
    calls = _stub_install(monkeypatch, ctrl, hold=hold)
    ctrl._activity = AppActivity(lambda: False)

    async def scenario():
        await ctrl.check()
        task = asyncio.create_task(ctrl.install())
        await asyncio.sleep(0)
        ctrl._activity.tools_updating = True       # пока качается релиз
        hold.set()
        await task

    asyncio.run(scenario())
    assert calls["installed"] == [] and calls["exited"] == 0
    assert ctrl._ready is not None and statuses[-1].msg.key == "update_wait_tools"


@pytest.mark.parametrize("exit_fails", [False, True], ids=["exit-returned", "exit-raised"])
def test_app_stays_closing_once_the_installer_has_started(monkeypatch, exit_fails):
    """Установщик стартовал — он закроет приложение (через 60 с — силой), даже
    если наш выход не удался: новые загрузки не принимаются, пользователь
    предупреждён (план 4, шаг 10.3; раньше флаг снимался — R78)."""
    from managers.app_activity import AppActivity
    ctrl, _views, statuses = _controller(monkeypatch, _release("1.3.0"))
    _stub_install(monkeypatch, ctrl)
    ctrl._activity = AppActivity(lambda: False)

    async def broken_exit():
        raise RuntimeError("window is gone")

    if exit_fails:
        ctrl._exit_app = broken_exit
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())
    assert ctrl._activity.app_installing is True
    assert statuses[-1].msg.key == "update_closing"


def test_install_now_never_installs_an_older_download_than_shown(monkeypatch):
    """Повторная проверка нашла версию новее скачанной: «Установить сейчас»
    показывал бы её, а ставил прежнюю — скачанное отбрасывается (план 4, 10.4)."""
    ctrl, views, _statuses = _controller(monkeypatch, _release("1.3.0"))
    _stub_install(monkeypatch, ctrl)
    ctrl._downloads.has_running_processes = lambda: True   # скачано, ждёт загрузок
    asyncio.run(ctrl.check())
    asyncio.run(ctrl.install())
    assert ctrl._ready is not None and views[-1].action == "ready"
    newer = _release("1.4.0")

    async def fetch(*args):
        return newer

    monkeypatch.setattr(module, "fetch_latest", fetch)
    asyncio.run(ctrl.check())
    assert ctrl._ready is None and views[-1].action == "install"
    assert views[-1].version == "1.4.0"


def test_startup_check_finishing_during_the_update_download_changes_nothing(monkeypatch):
    """Стартовая проверка вернулась, пока скачивается обновление: ни версия,
    ни прогресс в «О программе» не меняются, скачивание ставит то, что
    показано (план 4, шаг 11.5; R68)."""
    ctrl, views, _ = _controller(monkeypatch, _release("1.3.0"))

    async def scenario():
        hold = asyncio.Event()
        calls = _stub_install(monkeypatch, ctrl, hold=hold)
        await ctrl.check()
        installing = asyncio.ensure_future(ctrl.install())
        await asyncio.sleep(0)
        shown = ctrl.view

        async def newer(*args):
            return _release("1.4.0")

        monkeypatch.setattr(module, "fetch_latest", newer)
        await ctrl.check_on_startup()
        assert ctrl.view == shown and ctrl._release.version == "1.3.0"
        hold.set()
        await installing
        return calls

    calls = asyncio.run(scenario())
    assert calls["installed"] == ["new-dir"]


def test_startup_check_answering_after_a_finished_manual_check_is_dropped(monkeypatch):
    """Ручная проверка началась и закончилась, пока шёл стартовый запрос:
    его (более старый) ответ не перекрывает её итог (ревью фазы 11)."""
    ctrl, views, _ = _controller(monkeypatch, _release("1.2.0"))

    async def scenario():
        gate = asyncio.Event()

        async def slow(*args):
            await gate.wait()
            return _release("1.3.0")

        monkeypatch.setattr(module, "fetch_latest", slow)
        startup = asyncio.ensure_future(ctrl.check_on_startup())
        await asyncio.sleep(0)

        async def latest(*args):
            return _release("1.2.0")

        monkeypatch.setattr(module, "fetch_latest", latest)
        await ctrl.check()
        shown = ctrl.view
        gate.set()
        await startup
        assert ctrl.view == shown and shown.message.key == "update_latest"

    asyncio.run(scenario())
