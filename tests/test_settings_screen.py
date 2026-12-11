"""Настройки: поле прокси на настоящем flet.TextField (без страницы)."""

import flet as ft
import pytest

from i18n import Locale
from screens.settings.general_section import GeneralSettings
from state import AppState


def _screen_with_proxy_field(value: str, enabled: bool = True) -> GeneralSettings:
    # Только то, что нужно _validate_proxy_field: весь экран строится от
    # страницы и Services. Поле — настоящий TextField: так ловится и
    # несуществующее свойство (во Flet 0.86 error_text переименован в error).
    screen = GeneralSettings.__new__(GeneralSettings)
    screen.proxy_input = ft.TextField(value=value)
    screen._s = Locale.load("en")
    screen._safe_update = lambda: None
    screen._state = AppState(proxy_enabled=enabled)
    return screen


@pytest.mark.parametrize("value,expected", [
    ("socks5://127.0.0.1:1080", "socks5://127.0.0.1:1080"),
    ("10.0.0.1:3128", "http://10.0.0.1:3128"),
])
def test_valid_proxy_is_normalized_without_error(value, expected):
    screen = _screen_with_proxy_field(value)
    assert screen._validate_proxy_field() == expected
    assert screen.proxy_input.error is None


@pytest.mark.parametrize("value", ["ftp://h:1", "http://h:99999", "http://my proxy:1"])
def test_invalid_proxy_shows_error_and_is_not_committed(value):
    screen = _screen_with_proxy_field(value)
    assert screen._validate_proxy_field() is None
    assert screen.proxy_input.error


def test_empty_proxy_is_an_error_only_while_proxy_is_on():
    on = _screen_with_proxy_field("", enabled=True)
    assert on._validate_proxy_field() is None and on.proxy_input.error

    off = _screen_with_proxy_field("", enabled=False)     # адрес можно стереть
    assert off._validate_proxy_field() == "" and off.proxy_input.error is None
