"""SettingsScreen: поле прокси на настоящем flet.TextField (без страницы)."""

import flet as ft
import pytest

from i18n import Locale
from screens.settings_screen import SettingsScreen


def _screen_with_proxy_field(value: str) -> SettingsScreen:
    # Только то, что нужно _validate_proxy_field: весь экран строится от
    # страницы и Services. Поле — настоящий TextField: так ловится и
    # несуществующее свойство (во Flet 0.86 error_text переименован в error).
    screen = SettingsScreen.__new__(SettingsScreen)
    screen.proxy_input = ft.TextField(value=value)
    screen._s = Locale.load("en")
    screen._safe_update = lambda: None
    return screen


@pytest.mark.parametrize("value,expected", [
    ("socks5://127.0.0.1:1080", "socks5://127.0.0.1:1080"),
    ("10.0.0.1:3128", "http://10.0.0.1:3128"),
])
def test_valid_proxy_is_normalized_without_error(value, expected):
    screen = _screen_with_proxy_field(value)
    assert screen._validate_proxy_field() == expected
    assert screen.proxy_input.error is None


@pytest.mark.parametrize("value", ["socks4://h:1", "", "http://h:99999"])
def test_invalid_or_empty_proxy_shows_error_and_is_not_committed(value):
    screen = _screen_with_proxy_field(value)
    assert screen._validate_proxy_field() == ""
    assert screen.proxy_input.error
