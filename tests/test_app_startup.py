"""Сбой при старте не оставляет невидимый процесс: окно показывает ошибку."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

import app as app_module
from app import SaveMediaApp
from paths import AppPaths


class _StubPage(SimpleNamespace):
    def __init__(self, update_error: Exception | None = None):
        # prevent_close=True и пустой on_event — как после apply_geometry(),
        # но до register_close_handler().
        super().__init__(controls=[],
                         window=SimpleNamespace(visible=False, prevent_close=True,
                                                on_event=None),
                         appbar=object(), bottom_appbar=object(), updated=0,
                         run_task=lambda *_a, **_k: None)
        self._update_error = update_error

    def add(self, *controls):
        self.controls.extend(controls)

    def update(self):
        if self._update_error is not None:
            raise self._update_error
        self.updated += 1


def _fail_services(monkeypatch, exc: Exception) -> None:
    def broken_create(*_args, **_kwargs):
        raise exc

    monkeypatch.setattr(app_module.Services, "create", staticmethod(broken_create))


def test_startup_failure_reveals_closable_window_with_error(tmp_path, monkeypatch, caplog):
    _fail_services(monkeypatch, RuntimeError("db is corrupt"))
    paths = AppPaths(app_dir=tmp_path)
    page = _StubPage()

    with caplog.at_level(logging.ERROR):
        asyncio.run(SaveMediaApp(paths).main(page))

    assert page.window.visible is True
    assert page.window.prevent_close is False      # крестик закрывает окно
    assert page.appbar is None and page.bottom_appbar is None
    [text] = page.controls
    assert "db is corrupt" in text.value
    assert str(paths.log_file) in text.value
    assert "Startup failed" in caplog.text


def test_window_closed_during_startup_is_not_logged_as_error(tmp_path, monkeypatch, caplog):
    closed = RuntimeError("Session closed")
    _fail_services(monkeypatch, closed)
    page = _StubPage(update_error=closed)

    with caplog.at_level(logging.DEBUG, logger="savemedia"):
        asyncio.run(SaveMediaApp(AppPaths(app_dir=tmp_path)).main(page))

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "Startup interrupted" in caplog.text


@pytest.mark.parametrize("message", ["I/O operation on closed file", "broken pipe in db"])
def test_real_failure_with_closed_in_message_is_still_an_error(
        tmp_path, monkeypatch, caplog, message):
    """Текст ошибки с «closed»/«pipe» не прячет настоящий сбой: окно живо,
    ошибка показана — значит, это сбой, а не закрытие окна."""
    _fail_services(monkeypatch, OSError(message))
    page = _StubPage()

    with caplog.at_level(logging.ERROR):
        asyncio.run(SaveMediaApp(AppPaths(app_dir=tmp_path)).main(page))

    assert page.window.visible is True
    assert "Startup failed" in caplog.text
