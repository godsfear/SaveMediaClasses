"""Перевод сообщений UI (events.Msg) — при отрисовке: слои ниже экранов
передают ключ и параметры, поэтому смена языка перерисовывает и уже
показанные сообщения."""

from __future__ import annotations

from config import Version, VersionError
from events import Msg
from i18n import Strings

_VERSION_ERROR_TEXT = {
    VersionError.MISSING:       "tool_status_missing",
    VersionError.CALL_ERROR:    "tool_status_call_error",
    VersionError.TIMEOUT:       "tool_status_timeout",
    VersionError.NEEDS_RUNTIME: "tool_status_needs_python",
    VersionError.REMOTE_ERROR:  "tool_status_error",
    VersionError.UNKNOWN:       "tool_status_error",
}


def resolve_version(version: Version, s: Strings) -> str:
    """Версия инструмента → отображаемая строка. Причины отсутствия версии
    (VersionError) языконезависимы — перевод здесь, на уровне UI."""
    if isinstance(version, VersionError):
        return getattr(s, _VERSION_ERROR_TEXT[version])
    return version


def msg_text(msg: Msg, s: Strings) -> str:
    """Текст сообщения: параметры-версии и вложенные Msg тоже переводятся."""
    params = {}
    for name, value in msg.params:
        if isinstance(value, Msg):
            value = msg_text(value, s)
        elif isinstance(value, VersionError):
            value = resolve_version(value, s)
        params[name] = value
    return s.fmt(msg.key, **params)
