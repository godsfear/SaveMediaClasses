"""Общая настройка тестов: корень проекта в sys.path + сконфигурированная Locale."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from i18n import Locale          # noqa: E402
from paths import AppPaths       # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _configure_locale():
    """Locale нужна ConfigManager.load (resolve_language) — конфигурируем один раз."""
    Locale.configure(AppPaths.detect())


@pytest.fixture(autouse=True)
def _flet_attribute_guard(monkeypatch):
    """Опечатка в имени свойства Flet-контрола (Icon.name вместо .icon,
    error_text после переименования в error) молча создаёт новый атрибут —
    на экране ничего не меняется. В тестах такое присваивание — ошибка:
    допустимы поля dataclass контрола и служебные имена с «_»."""
    import dataclasses

    import flet as ft

    base = ft.BaseControl
    original = base.__setattr__
    known: dict[type, frozenset[str]] = {}

    def guarded(self, name, value):
        if not name.startswith("_"):
            names = known.get(type(self))
            if names is None:
                names = known[type(self)] = frozenset(
                    f.name for f in dataclasses.fields(self))
            if name not in names and not hasattr(type(self), name):
                raise AttributeError(f"{type(self).__name__} has no Flet property {name!r}")
        original(self, name, value)

    monkeypatch.setattr(base, "__setattr__", guarded)
