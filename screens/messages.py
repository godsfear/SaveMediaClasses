"""Перевод сообщений UI (events.Msg) — при отрисовке: слои ниже экранов
передают ключ и параметры, поэтому смена языка перерисовывает и уже
показанные сообщения."""

from __future__ import annotations

import re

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


# Технический текст ошибки в БД и событиях (DownloadManager): «Exit code N»,
# «Exit code N (вид сбоя)», «OS error: …» — так и у записей прежних версий.
_EXIT_CODE_RE = re.compile(r"^Exit code (-?\d+)(?: \((\w+)\))?$")
_OS_ERROR_RE = re.compile(r"^OS error: (.*)$", re.DOTALL)


# Вид сбоя (error_kind события и «Exit code N (вид)» в БД) → ключ перевода.
ERROR_KIND_KEYS = {
    "youtube_auth_required": "download_error_youtube_auth",
    "proxy_unreachable":     "err_proxy_unreachable",
}


def error_msg(message: str) -> Msg | None:
    """Технический текст ошибки → сообщение для перевода; None — иной текст."""
    m = _EXIT_CODE_RE.match(message)
    if m:
        if m.group(2) in ERROR_KIND_KEYS:
            return Msg.of(ERROR_KIND_KEYS[m.group(2)])
        return Msg.of("download_error_code", code=m.group(1))
    m = _OS_ERROR_RE.match(message)
    if m:
        return Msg.of("download_error_os", detail=m.group(1))
    return None


def error_text(message: str, s: Strings) -> str:
    """Строка ошибки на языке интерфейса; иной текст — как есть."""
    msg = error_msg(message)
    return msg_text(msg, s) if msg is not None else message
