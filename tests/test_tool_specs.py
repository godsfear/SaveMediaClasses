"""Тесты classify_version / status_needs_update — единый источник сравнения версий."""

import pytest

from config import VersionError, VersionState
from managers.tool_specs import (
    classify_version, remote_is_known, status_needs_update,
    STATUS_OK, STATUS_OUTDATED, STATUS_MISSING, STATUS_ERROR,
)

TOOL_VERSION_MISSING       = VersionError.MISSING
TOOL_VERSION_CALL_ERROR    = VersionError.CALL_ERROR
TOOL_VERSION_REMOTE_ERR    = VersionError.REMOTE_ERROR
TOOL_VERSION_UNKNOWN       = VersionError.UNKNOWN
TOOL_VERSION_NEEDS_RUNTIME = VersionError.NEEDS_RUNTIME


@pytest.mark.parametrize("local,remote,expected", [
    (TOOL_VERSION_MISSING,       "1.2",                 STATUS_MISSING),
    (TOOL_VERSION_CALL_ERROR,    "1.2",                 STATUS_ERROR),
    (TOOL_VERSION_NEEDS_RUNTIME, "1.2",                 STATUS_ERROR),
    (VersionError.TIMEOUT,       "1.2",                 STATUS_ERROR),
    ("1.2",                      TOOL_VERSION_REMOTE_ERR, STATUS_ERROR),
    ("1.2",                      TOOL_VERSION_UNKNOWN,  STATUS_ERROR),
    ("1.2",                      "",                    STATUS_ERROR),     # пустой ответ — версия неизвестна
    ("1.2",                      "1.2",                 STATUS_OK),
    ("7.1.1-full_build",         "7.1.1",               STATUS_OK),        # суффикс сборки не мешает
    ("7.1",                      "7.1.0",               STATUS_OK),        # недостающий компонент = 0
    ("7.1",                      "7.1.1",               STATUS_OUTDATED),
    ("2.9.4",                    "2.9.40",              STATUS_OUTDATED),  # не вхождение строки
    ("2.10.0",                   "2.9.4",               STATUS_OK),        # новее удалённой — не откатываем
    ("2025.07.01.123456",        "2025.06.30",          STATUS_OK),        # nightly новее stable
    ("2024.01.01",               "2025.06.01",          STATUS_OUTDATED),
])
def test_classify_version(local, remote, expected):
    assert classify_version(local, remote) == expected


def test_remote_is_known_only_for_real_versions():
    assert remote_is_known("1.0")
    assert not remote_is_known("")
    # Ни одна причина отсутствия версии не «известная версия» — в т.ч. локальная
    # ошибка, подставленная как remote (раньше "\x00CALL" проходил как версия).
    assert not any(remote_is_known(err) for err in VersionError)


@pytest.mark.parametrize("status,remote,expected", [
    (STATUS_MISSING,  "1.0",                  True),
    (STATUS_OUTDATED, "1.0",                  True),
    (STATUS_OK,       "1.0",                  False),
    (STATUS_ERROR,    "1.0",                  False),
    # Без валидной удалённой версии обновлять нечего
    (STATUS_MISSING,  TOOL_VERSION_REMOTE_ERR, False),
    (STATUS_OUTDATED, TOOL_VERSION_UNKNOWN,    False),
])
def test_status_needs_update(status, remote, expected):
    assert status_needs_update(status, remote) is expected


def test_non_runnable_binary_is_reinstalled_but_missing_runtime_is_not():
    assert status_needs_update(
        STATUS_ERROR, "1.0", TOOL_VERSION_CALL_ERROR,
    ) is True
    assert status_needs_update(
        STATUS_ERROR, "1.0", TOOL_VERSION_NEEDS_RUNTIME,
    ) is False


def test_timeout_is_not_treated_as_broken_binary():
    """Медленный старт (антивирус, launcher) — не повод заменять рабочий exe."""
    status = classify_version(VersionError.TIMEOUT, "1.0")
    assert status_needs_update(status, "1.0", VersionError.TIMEOUT) is False


@pytest.mark.parametrize("raw,expected", [
    ({"current": "2026.12.06", "latest": "2026.12.06", "status": "ok"},
     VersionState("2026.12.06", "2026.12.06", "ok")),
    # Старый формат: sentinel'ы и пустые строки
    ({"current": "\x00CALL", "latest": "\x00NET", "status": "error"},
     VersionState(VersionError.CALL_ERROR, VersionError.REMOTE_ERROR, "error")),
    ({"current": "", "latest": "", "status": "missing"},
     VersionState(VersionError.MISSING, VersionError.UNKNOWN, "missing")),
    ({"current": "!timeout", "latest": "!what", "status": "error"},
     VersionState(VersionError.TIMEOUT, VersionError.UNKNOWN, "error")),
])
def test_version_state_reads_old_and_new_format(raw, expected):
    assert VersionState.from_dict(raw) == expected


def test_version_state_roundtrip_and_has_version():
    for state in (VersionState("1.2.3", "1.2.4", "outdated"),
                  VersionState(VersionError.TIMEOUT, "1.0", "error")):
        assert VersionState.from_dict(state.to_dict()) == state
    assert VersionState("1.0").has_version
    assert not VersionState(VersionError.CALL_ERROR).has_version


@pytest.mark.parametrize("tool_name", ["yt-dlp", "ffmpeg", "deno", "aria2c"])
def test_cleared_tool_url_falls_back_to_the_default_right_away(tool_name):
    """Стёртый в настройках адрес — дефолт сразу, а не только после перезапуска
    (тогда его подставляет загрузка конфига) (план 3, шаг 8.8)."""
    from dataclasses import replace

    from managers.tool_registry import DEFAULT_TOOLS
    from state import AppState
    tool = next(t for t in DEFAULT_TOOLS if t.name == tool_name)
    default = tool.default_config()
    state = AppState()
    state.tools[tool_name] = replace(default, version_url="", download_url="", release_url="")
    assert tool.version_url(state) == (default.release_url or default.version_url) != ""
    assert tool.download_url(state) == (default.release_url or default.download_url) != ""
