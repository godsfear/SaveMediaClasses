"""Успешный путь запуска приложения на подставной странице (план 3, шаг 8.0).

Страница и окно — заглушки со стражем атрибутов по правилу conftest: поля
dataclass Flet и свойства класса допустимы, остальное — ошибка (так ловится
присваивание несуществующего свойства, как было с page.safe_area)."""

import asyncio
import dataclasses
import json

import pytest

import flet as ft

import app as app_module
from app import SaveMediaApp
from events import AppClosingEvent, ResumeDownloadEvent, SettingsChangedEvent
from paths import AppPaths


class _Guarded:
    _spec: type = object

    def __setattr__(self, name, value):
        if not name.startswith("_"):
            known = {f.name for f in dataclasses.fields(self._spec)}
            if name not in known and not hasattr(self._spec, name):
                raise AttributeError(f"{self._spec.__name__} has no property {name!r}")
        object.__setattr__(self, name, value)


class FakeWindow(_Guarded):
    _spec = ft.Window

    def __init__(self):
        for name in ("width", "height", "left", "top", "on_event"):
            object.__setattr__(self, name, None)
        object.__setattr__(self, "visible", False)
        object.__setattr__(self, "maximized", False)
        object.__setattr__(self, "minimized", False)
        object.__setattr__(self, "prevent_close", False)
        object.__setattr__(self, "destroyed", False)

    async def destroy(self):
        object.__setattr__(self, "destroyed", True)


class _Done:
    def done(self):
        return True

    def cancel(self):
        pass


class FakePage(_Guarded):
    _spec = ft.Page

    def __init__(self):
        object.__setattr__(self, "controls", [])
        object.__setattr__(self, "window", FakeWindow())
        object.__setattr__(self, "appbar", None)
        object.__setattr__(self, "bottom_appbar", None)
        object.__setattr__(self, "platform", ft.PagePlatform.WINDOWS)
        object.__setattr__(self, "dialogs", [])
        object.__setattr__(self, "tasks", [])

    def add(self, *controls):
        self.controls.extend(controls)

    def update(self):
        pass

    def run_task(self, fn, *args):
        self.tasks.append((fn, args))
        return _Done()

    def show_dialog(self, dialog):
        self.dialogs.append(dialog)

    def pop_dialog(self):
        return self.dialogs.pop() if self.dialogs else None


def _run_app(tmp_path, monkeypatch, update_ack=""):
    created = []
    real_create = app_module.Services.create

    def create(*args, **kwargs):
        svc = real_create(*args, **kwargs)
        created.append(svc)
        return svc

    monkeypatch.setattr(app_module.Services, "create", staticmethod(create))
    page = FakePage()
    paths = AppPaths(app_dir=tmp_path)
    asyncio.run(SaveMediaApp(paths, update_ack=update_ack)._run(
        page, app_module.get_logger("app")))
    return page, created[0], paths


def test_startup_builds_the_window_without_unknown_flet_properties(tmp_path, monkeypatch):
    page, svc, _paths = _run_app(tmp_path, monkeypatch)
    assert page.window.visible is True
    assert page.appbar is not None and page.bottom_appbar is not None
    assert len(page.controls) == 3                         # главный, настройки, история
    assert page.dialogs == []                              # без проблем старта


def test_resume_is_started_before_switching_to_the_main_screen(tmp_path, monkeypatch):
    """Порядок подписчиков ResumeDownloadEvent: оркестратор (запуск, карточка)
    раньше перехода на главный экран."""
    _page, svc, _paths = _run_app(tmp_path, monkeypatch)
    handlers = svc.bus._handlers[ResumeDownloadEvent]
    owners = [getattr(h, "__self__", None) for h in handlers]
    assert owners.index(svc.downloads) < len(owners) - 1   # навигация — после


def test_settings_change_is_written_on_close(tmp_path, monkeypatch):
    """Крестик: настройки записаны раньше AppClosingEvent (план 4, шаг 11.5)."""
    from types import SimpleNamespace
    page, svc, paths = _run_app(tmp_path, monkeypatch)
    svc.state.download_tool = "aria2c"
    svc.bus.emit(SettingsChangedEvent())
    saved_at_close = []
    svc.bus.on(AppClosingEvent, lambda e: saved_at_close.append(
        json.loads(paths.config_file.read_text(encoding="utf-8"))))
    asyncio.run(page.window.on_event(SimpleNamespace(type="close")))
    assert page.window.destroyed
    assert saved_at_close[0]["settings"]["download_tool"] == "aria2c"


@pytest.mark.parametrize("ago, due", [
    (10, False),
    (app_module.CHECK_INTERVAL_SECONDS, True),
    (-3600, True),               # время проверки из будущего (часы переводили)
], ids=["recent", "interval-passed", "future"])
def test_tool_check_is_due_after_the_interval_or_when_the_last_check_is_in_the_future(ago, due):
    """last_check_time из будущего отключал автопроверку до той даты
    (план 4, шаг 11.6; R71)."""
    now = 1_000_000.0
    assert app_module.tools_check_due(now - ago, now) is due


@pytest.mark.parametrize("folder_exists", [True, False])
def test_updated_version_reports_ready_after_its_window_is_shown(tmp_path, monkeypatch,
                                                                 folder_exists):
    """Вторая отметка после обновления («готова») — после показа окна; рабочей
    папки установщика 1.8.0 уже нет — без ошибки (план 5, шаг 12.2; R120)."""
    work = tmp_path / "work"
    if folder_exists:
        work.mkdir()
    ack = work / "alive"
    page, _svc, _paths = _run_app(tmp_path, monkeypatch, update_ack=str(ack))
    assert page.window.visible is True
    assert (work / "alive.ready").exists() is folder_exists


@pytest.mark.parametrize("field, key", [("data_conflict_with", "data_conflict"),
                                        ("data_foreign_from", "data_foreign_profile"),
                                        ("data_copy_failed", "data_copy_failed")])
def test_data_folder_notices_are_shown_at_startup(tmp_path, monkeypatch, field, key):
    """Конфликт копий данных и чужой профиль — сообщение с путями при старте
    (план 5, шаг 12.3; R91, R94)."""
    import dataclasses
    real = app_module.Services.create

    def create(paths, *args, **kwargs):
        paths = dataclasses.replace(paths, **{field: tmp_path / "other"})
        return real(paths, *args, **kwargs)

    monkeypatch.setattr(app_module.Services, "create", staticmethod(create))
    page = FakePage()
    asyncio.run(SaveMediaApp(AppPaths(app_dir=tmp_path))._run(page, app_module.get_logger("app")))
    texts = [getattr(d.content, "value", "") for d in page.dialogs]
    assert any(str(tmp_path / "other") in t for t in texts), texts


def test_profile_history_set_aside_during_the_copy_is_reported(tmp_path, monkeypatch):
    """Своя история профиля отложена перед копией (R126) — сообщение о копии
    называет и папку отложенного (план 6, шаг 14.4)."""
    import dataclasses
    real = app_module.Services.create
    aside = tmp_path / "user" / "backup" / "replaced-1"

    def create(paths, *args, **kwargs):
        paths = dataclasses.replace(paths, data_moved_from=tmp_path / "app",
                                    data_replaced_to=aside)
        return real(paths, *args, **kwargs)

    monkeypatch.setattr(app_module.Services, "create", staticmethod(create))
    page = FakePage()
    asyncio.run(SaveMediaApp(AppPaths(app_dir=tmp_path))._run(page, app_module.get_logger("app")))
    texts = [getattr(d.content, "value", "") for d in page.dialogs]
    assert any(str(aside) in t and str(tmp_path / "app") in t for t in texts), texts


@pytest.mark.parametrize("unchecked, advanced", [((), True), (("yt-dlp",), False)])
def test_incomplete_tool_check_does_not_postpone_the_next_one(tmp_path, monkeypatch,
                                                              unchecked, advanced):
    """Не все версии проверены (нет сети, лимит API) — время проверки не
    сдвигается: при следующем старте проверка повторится (R90)."""
    from events import ToolsCheckedEvent
    _page, svc, _paths = _run_app(tmp_path, monkeypatch)
    svc.cache.last_check_time = 123.0
    svc.cache.last_needs_update = True
    svc.bus.emit(ToolsCheckedEvent(needs_update=False, unchecked=unchecked))
    assert (svc.cache.last_check_time != 123.0) is advanced
    assert svc.cache.last_needs_update is (not advanced)


def test_flutter_locale_follows_the_interface_language(tmp_path, monkeypatch):
    """R140: стандартные надписи Flutter (меню «Вырезать / Копировать /
    Вставить» полей ввода) — на языке интерфейса, и после его смены;
    запасной язык — английский (план 6, шаг 15.5)."""
    from events import LanguageChangedEvent
    page, svc, _paths = _run_app(tmp_path, monkeypatch)
    config = page.locale_configuration
    assert config.supported_locales[0].language_code == "en"
    assert {loc.language_code for loc in config.supported_locales} >= {"en", "ru"}
    assert config.current_locale.language_code == svc.state.language
    svc.state.language = "en" if svc.state.language == "ru" else "ru"
    svc.bus.emit(LanguageChangedEvent())
    assert page.locale_configuration.current_locale.language_code == svc.state.language
