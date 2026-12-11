"""Сбой при старте не оставляет невидимый процесс: окно показывает ошибку."""

import asyncio
from types import SimpleNamespace

import app as app_module
from app import SaveMediaApp
from paths import AppPaths


class _StubPage(SimpleNamespace):
    def __init__(self):
        super().__init__(controls=[], window=SimpleNamespace(visible=False),
                         appbar=object(), bottom_appbar=object(), updated=0,
                         run_task=lambda *_a, **_k: None)

    def add(self, *controls):
        self.controls.extend(controls)

    def update(self):
        self.updated += 1


def test_startup_failure_reveals_window_with_error(tmp_path, monkeypatch):
    def broken_create(*_args, **_kwargs):
        raise RuntimeError("db is corrupt")

    monkeypatch.setattr(app_module.Services, "create", staticmethod(broken_create))
    paths = AppPaths(app_dir=tmp_path)
    page = _StubPage()

    asyncio.run(SaveMediaApp(paths).main(page))

    assert page.window.visible is True
    assert page.appbar is None and page.bottom_appbar is None
    [text] = page.controls
    assert "db is corrupt" in text.value
    assert str(paths.log_file) in text.value
