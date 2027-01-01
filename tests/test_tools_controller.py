"""ToolsController: единое состояние панели, защита загрузок, итог после ошибок."""

import asyncio
from types import SimpleNamespace

import pytest

from config import VersionState
from events import EventBus, ToolsPanelStateEvent, ToolsRestoredEvent
from managers.tools_manager import ToolsStatus
from state import AppState, RuntimeCache
from controllers.tools_controller import ToolsController


class FakeTools:
    is_checking = False
    managed_overrides = ["ffmpeg"]

    def __init__(self, had_errors=False, needs_update=False, has_results=True):
        self.had_errors = had_errors
        self.needs_update = needs_update
        self.has_results = has_results
        self.status = ToolsStatus()
        self.calls = []

    async def update_all(self, specs, state, proxy, on_status, on_progress, on_done,
                         busy=None):
        self.calls.append("update")
        on_status("ffmpeg", "error" if self.had_errors else "ok", "boom")
        on_done(self.had_errors)

    async def check_all(self, *args, **kwargs):
        self.calls.append("check")
        self.has_results = True


def _controller(tools, running=False):
    bus, panels = EventBus(), []
    bus.on(ToolsPanelStateEvent, lambda e: panels.append(e.state))
    svc = SimpleNamespace(
        tools=tools, state=AppState(), cache=RuntimeCache(), bus=bus,
        downloads=SimpleNamespace(has_running_processes=lambda: running))
    return ToolsController(svc, task_runner=lambda *a: None), panels, svc


def test_update_refused_while_downloads_or_seeds_run():
    tools = FakeTools()
    ctrl, panels, _ = _controller(tools, running=True)
    asyncio.run(ctrl._update_tools())
    assert tools.calls == [] and panels[-1].message.key == "update_busy"


def test_partial_failure_still_rechecks_and_keeps_error_summary():
    tools = FakeTools(had_errors=True)
    ctrl, panels, svc = _controller(tools)
    asyncio.run(ctrl._update_tools())
    assert tools.calls == ["update", "check"]                # перепроверка всегда
    assert panels[-1].message.key == "status_done_errors"     # итог установки не затёрт
    assert svc.cache.managed_overrides == ["ffmpeg"]          # выбор копий сохранён
    row = panels[-1].row("ffmpeg")
    assert row.msg.key == "tool_name_status" and row.token == "status_error_color"


def test_install_progress_is_throttled():
    class ChunkyTools(FakeTools):
        async def update_all(self, specs, state, proxy, on_status, on_progress, on_done,
                         busy=None):
            for i in range(1, 6001):                 # ~100 МБ чанками по 16 КБ
                on_progress(i / 6000)
            on_done(False)

    ctrl, panels, _ = _controller(ChunkyTools())
    asyncio.run(ctrl._update_tools())
    assert len(panels) < 130                         # ~100 шагов по 1% + края


def test_double_click_starts_one_operation():
    """busy ставится синхронно до первого await — второй клик игнорируется."""
    started = []

    class SlowTools(FakeTools):
        async def check_all(self, *args, **kwargs):
            started.append(1)
            await asyncio.sleep(0.05)

    ctrl, _panels, _ = _controller(SlowTools())

    async def scenario():
        await asyncio.gather(ctrl.handle_button_click(), ctrl.handle_button_click())

    asyncio.run(scenario())
    assert started == [1]


def test_restored_update_mode_checks_before_updating():
    """После перезапуска «Обновить» восстановлено из кэша: у движка нет
    результатов — сначала проверка, затем установка (раньше кнопка с надписью
    «Обновить» только проверяла, а установка не находила, что ставить)."""
    tools = FakeTools(needs_update=True, has_results=False)
    ctrl, panels, svc = _controller(tools)
    svc.bus.emit(ToolsRestoredEvent(
        needs_update=True, mins_until_check=30,
        versions={"ffmpeg": VersionState("7.0", "7.1", "outdated")}))
    assert panels[-1].mode == "update"

    asyncio.run(ctrl.handle_button_click())

    assert tools.calls == ["check", "update", "check"]


def test_install_status_shown_for_every_binary_of_the_tool():
    """ffmpeg и ffprobe ставятся одним архивом — статус в обеих строках."""
    tools = FakeTools()
    ctrl, panels, _ = _controller(tools)
    asyncio.run(ctrl._update_tools())
    install_rows = [p for p in panels
                    if p.row("ffprobe") and p.row("ffprobe").msg.key == "tool_name_status"]
    assert install_rows and install_rows[0].row("ffmpeg").msg.key == "tool_name_status"


def test_panel_rows_and_cache_come_from_tools_status():
    """Строки версий и кэш — из ToolsStatus движка: колбэк лишь сообщает,
    что бинарник готов, а бинарники, которых больше нет, уходят из кэша."""
    class StatusTools(FakeTools):
        async def check_all(self, specs, state, proxy, on_local_version, on_remote_done):
            self.status = ToolsStatus(
                versions={"ffmpeg": VersionState("7.0", "7.1", "outdated")},
                needs_update={"ffmpeg": True}, complete=True)
            on_remote_done("ffmpeg")

    tools = StatusTools(needs_update=True)
    ctrl, panels, svc = _controller(tools)
    svc.cache.tool_versions = {"ffplay": VersionState("6.0", "6.0", "ok")}
    asyncio.run(ctrl.check_tools())

    row = panels[-1].row("ffmpeg")
    assert row.msg.key == "tool_versions" and dict(row.msg.params)["loc"] == "7.0"
    assert row.token == "status_warning_color"          # цвет — по статусу из ToolsStatus
    assert svc.cache.tool_versions == tools.status.versions
    assert panels[-1].mode == "update"


def test_update_via_package_manager_hint_survives_the_recheck():
    """Сборка поставщика старее цели winget: подсказка — итог обновления,
    перепроверка её не затирает и не сменяет на «готово»."""
    class Tools(FakeTools):
        async def update_all(self, specs, state, proxy, on_status, on_progress, on_done,
                             busy=None):
            self.calls.append("update")
            on_status("ffmpeg", "package", "winget")
            on_done(False)

    ctrl, panels, _ = _controller(Tools())
    asyncio.run(ctrl._update_tools())
    message = panels[-1].message
    assert message.key == "tool_name_status" and message.severity == "warning"
    assert dict(dict(message.params)["status"].params) == {"hint": "winget"}


def test_tool_update_marks_the_app_busy_while_it_runs():
    from managers.app_activity import AppActivity
    seen = []

    class Tools(FakeTools):
        async def update_all(self, *args, **kwargs):
            seen.append(activity.tools_updating)
            await super().update_all(*args, **kwargs)

    activity = AppActivity(lambda: False)
    ctrl, _panels, _svc = _controller(Tools())
    ctrl._activity = activity
    asyncio.run(ctrl._update_tools())
    assert seen == [True] and activity.tools_updating is False


def test_tool_update_is_refused_while_the_app_update_installs():
    """Установщик SaveMedia вот-вот закроет приложение — winget оборвался бы
    посреди установки (ревью фазы 8)."""
    from managers.app_activity import AppActivity
    tools = FakeTools()
    ctrl, panels, _svc = _controller(tools)
    ctrl._activity = AppActivity(lambda: False)
    ctrl._activity.app_installing = True
    asyncio.run(ctrl._update_tools())
    assert tools.calls == [] and panels[-1].message.key == "err_app_installing"


@pytest.mark.parametrize("needs, key", [(False, "status_ok"), (True, "status_updates")])
def test_check_with_known_remote_versions_reports_and_records_the_result(needs, key):
    """Характеризация перед шагом 12.4: удалённые версии известны — итог
    («актуально» / «есть обновления») и запись времени проверки."""
    from events import ToolsCheckedEvent
    tools = FakeTools(needs_update=needs)
    tools.status.versions = {"yt-dlp": VersionState(current="2026.1.1", latest="2026.1.2")}
    tools.status.remote = {"yt-dlp": "2026.1.2"}
    ctrl, panels, svc = _controller(tools)
    checked = []
    svc.bus.on(ToolsCheckedEvent, checked.append)
    asyncio.run(ctrl.check_tools())
    assert panels[-1].message.key == key
    assert [e.needs_update for e in checked] == [needs]
    assert svc.cache.tool_versions["yt-dlp"].latest == "2026.1.2"


@pytest.mark.parametrize("remote", ["all", "part"])
def test_check_without_network_says_so_and_keeps_the_known_versions(remote):
    """Без сети или при лимите GitHub API удалённые версии — ошибка: панель
    предупреждает «не удалось проверить», время проверки не сдвигается, а
    известные раньше версии в кэше остаются (план 5, шаг 12.4; R90)."""
    from config import VersionError
    from events import ToolsCheckedEvent
    tools = FakeTools()
    tools.status.versions = {
        "yt-dlp": VersionState(current="2026.1.1", latest=VersionError.REMOTE_ERROR),
        "ffmpeg": VersionState(current="8.0", latest=VersionError.REMOTE_ERROR if remote == "all"
                               else "8.0")}
    tools.status.remote = {"yt-dlp": VersionError.REMOTE_ERROR,
                           "ffmpeg": VersionError.REMOTE_ERROR if remote == "all" else "8.0"}
    ctrl, panels, svc = _controller(tools)
    svc.cache.tool_versions = {"yt-dlp": VersionState(current="2026.1.1", latest="2026.1.5")}
    checked = []
    svc.bus.on(ToolsCheckedEvent, checked.append)
    asyncio.run(ctrl.check_tools())
    expected = ("ffmpeg", "yt-dlp") if remote == "all" else ("yt-dlp",)
    assert panels[-1].message.key == "status_tools_unchecked"
    assert dict(panels[-1].message.params)["names"] == ", ".join(expected)
    assert [e.unchecked for e in checked] == [expected]
    assert svc.cache.tool_versions["yt-dlp"].latest == "2026.1.5"


def test_dead_proxy_is_named_when_tools_cannot_be_checked():
    from config import VersionError
    from events import ToolsCheckedEvent
    tools = FakeTools()
    tools.status.remote = {"yt-dlp": VersionError.REMOTE_ERROR}
    tools.status.proxy_failed = True
    ctrl, panels, svc = _controller(tools)
    checked = []
    svc.bus.on(ToolsCheckedEvent, checked.append)
    asyncio.run(ctrl.check_tools())
    assert panels[-1].message.key == "err_proxy_unreachable"
    assert checked[-1].unchecked == ("yt-dlp",) and checked[-1].proxy_failed


def test_remote_version_without_a_version_is_not_a_failed_check():
    """UNKNOWN — ответ есть, но без версии (вывод winget не разобран, своя
    ссылка): это не временный сбой сети — время проверки сдвигается, иначе
    проверка шла бы при каждом запуске (ревью фазы 12)."""
    from config import VersionError
    from events import ToolsCheckedEvent
    tools = FakeTools()
    tools.status.versions = {"ffmpeg": VersionState(current="8.0", latest=VersionError.UNKNOWN)}
    tools.status.remote = {"ffmpeg": VersionError.UNKNOWN}
    ctrl, panels, svc = _controller(tools)
    checked = []
    svc.bus.on(ToolsCheckedEvent, checked.append)
    asyncio.run(ctrl.check_tools())
    assert [e.unchecked for e in checked] == [()]
    assert panels[-1].message.key == "status_ok"
