"""
Системные уведомления: доставка по платформам за одной абстракцией.

Notifier.show(text) — единственный контракт. Решение «показывать ли и что
писать» принимает NotificationController; здесь только доставка:
  Windows — PowerShell + WinRT ToastNotification (фоновый процесс),
  macOS   — osascript display notification,
  Linux   — notify-send (если установлен).
Без новых зависимостей. Реализация выбирается в Services.create
(platform_notifier); в тестах подставляется двойник.

Безопасность: текст уведомления (название видео с сайта) — недоверенный ввод.
Он никогда не попадает в текст скрипта: PowerShell получает XML через
переменную окружения, osascript — через argv.
"""

from __future__ import annotations

import abc
import base64
import os
import shutil
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING
from xml.sax.saxutils import escape as xml_escape

from app_logging import get_logger
from managers.infra.process import powershell_exe

if TYPE_CHECKING:
    from paths import AppPaths

APP_TITLE = "SaveMedia"
# AppUserModelID для тостов. ВАЖНО: Windows 11 МОЛЧА отбрасывает тосты от
# незарегистрированных AppID — ID обязан существовать в реестре
# (HKCU\Software\Classes\AppUserModelId\<id>, без прав администратора).
# ID намеренно равен видимому имени: Windows кеширует атрибуцию и может
# показывать в шапке тоста САМ ID вместо DisplayName из реестра — пусть
# тогда показывает «SaveMedia», а не «SaveMedia.SaveMedia».
APP_ID = "SaveMedia"

_log = get_logger("app")


class Notifier(abc.ABC):
    """Показать системное уведомление с текстом (заголовок — имя приложения)."""

    @abc.abstractmethod
    def show(self, text: str) -> None:
        ...


# ── Windows ───────────────────────────────────────────────────────────────────

# Переменная окружения дочернего PowerShell с XML тоста. PowerShell считает
# кавычками и типографские ‘’‚‛, поэтому никакое экранирование внутри
# строкового литерала не надёжно — текст в скрипт не вставляется вовсе.
TOAST_XML_ENV = "SAVEMEDIA_TOAST_XML"

# Загрузка WinRT-типов и XML тоста из окружения. Каждый тип грузится явно
# (включая XmlDocument и ToastNotification — без этого New-Object падает
# с «Cannot find type» в Windows PowerShell 5.1).
PS_LOAD_TOAST_XML = (
    "[Windows.UI.Notifications.ToastNotificationManager, "
    "Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null\n"
    "[Windows.UI.Notifications.ToastNotification, "
    "Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null\n"
    "[Windows.Data.Xml.Dom.XmlDocument, "
    "Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] | Out-Null\n"
    "$x = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
    f"$x.LoadXml($env:{TOAST_XML_ENV})\n"
)

# Полный скрипт показа тоста — константа, от текста уведомления не зависит.
PS_SHOW_TOAST = PS_LOAD_TOAST_XML + (
    "$t = New-Object Windows.UI.Notifications.ToastNotification $x\n"
    "[Windows.UI.Notifications.ToastNotificationManager]::"
    f"CreateToastNotifier('{APP_ID}').Show($t)\n"
)


def build_toast_xml(title: str, body: str, icon_uri: str = "") -> str:
    """XML тоста WinRT; текст экранируется (XML-сущности).

    title оставлять пустым на Windows: шапку тоста система сама подписывает
    DisplayName зарегистрированного AppID — свой заголовок дублировал бы его.
    icon_uri — png/jpg для appLogoOverride (логотип слева); путь должен быть
    БЕЗ не-ASCII символов: кириллицу в src тосты не разрешают."""
    parts = [f"<text>{xml_escape(t)}</text>" for t in (title, body) if t]
    if icon_uri:
        parts.append(f'<image placement="appLogoOverride" hint-crop="circle" '
                     f'src="{xml_escape(icon_uri, {chr(34): "&quot;"})}"/>')
    return ("<toast><visual><binding template='ToastGeneric'>"
            + "".join(parts) + "</binding></visual></toast>")


def encode_ps(script: str) -> str:
    """Скрипт для powershell -EncodedCommand (base64 от UTF-16LE)."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def toast_process(toast_xml: str) -> tuple[list[str], dict[str, str]]:
    """argv и окружение процесса PowerShell, показывающего тост."""
    argv = [powershell_exe(), "-NoProfile", "-NonInteractive",
            "-EncodedCommand", encode_ps(PS_SHOW_TOAST)]
    env = {**os.environ, TOAST_XML_ENV: toast_xml}
    return argv, env


def register_win_app_id(display_name: str = APP_TITLE, icon_path: str = "") -> bool:
    """Зарегистрировать AppUserModelID в HKCU (идемпотентно). Без этого
    CreateToastNotifier(...).Show() на Windows 11 отрабатывает без ошибок,
    но уведомление не показывается. Возвращает успех."""
    if sys.platform != "win32":
        return False
    try:
        import winreg
        key = winreg.CreateKey(
            winreg.HKEY_CURRENT_USER,
            rf"Software\Classes\AppUserModelId\{APP_ID}",
        )
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, display_name)
        if icon_path and os.path.exists(icon_path):
            winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, icon_path)
        winreg.CloseKey(key)
        return True
    except Exception:
        _log.warning("Failed to register toast AppUserModelId", exc_info=True)
        return False


class WindowsToastNotifier(Notifier):
    """Тост WinRT через фоновый PowerShell.

    Регистрация AppID и копия логотипа — при первом показе (идемпотентно),
    а не при создании: сборка сервисов не должна трогать реестр и профиль."""

    def __init__(self, icon_ico: str, icon_png: str) -> None:
        self._icon_ico = icon_ico
        self._icon_png = icon_png
        self._toast_icon: str | None = None   # None — ещё не готовили

    def show(self, text: str) -> None:
        if self._toast_icon is None:
            # В реестр — .ico (крупный PNG Windows для атрибуции игнорирует),
            # фолбэк на .png.
            ico = self._icon_ico if os.path.exists(self._icon_ico) else self._icon_png
            register_win_app_id(icon_path=ico)
            self._toast_icon = self._prepare_toast_icon()
        # title не передаём: шапку подписывает DisplayName зарегистрированного
        # AppID — иначе «SaveMedia» показывалось бы дважды.
        argv, env = toast_process(build_toast_xml("", text, self._toast_icon))
        subprocess.Popen(
            argv, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def _prepare_toast_icon(self) -> str:
        """Логотип для тела тоста. Тосты не принимают пути с не-ASCII символами
        (папка приложения может лежать в «Мой диск» и т.п.) — копируем png в
        %LOCALAPPDATA%\\SaveMedia (обычно ASCII), иначе в temp."""
        try:
            if not os.path.exists(self._icon_png):
                return ""
            base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
            dst_dir = os.path.join(base, APP_TITLE)
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, "toast_icon.png")
            if (not os.path.exists(dst)
                    or os.path.getsize(dst) != os.path.getsize(self._icon_png)):
                shutil.copyfile(self._icon_png, dst)
            return dst if dst.isascii() else ""
        except OSError:
            _log.debug("Failed to prepare toast icon", exc_info=True)
            return ""


# ── macOS / Linux ─────────────────────────────────────────────────────────────

def osascript_argv(title: str, body: str) -> list[str]:
    """argv osascript: текст передаётся аргументами run-обработчика, а не
    вставляется в AppleScript-литерал (кавычка в названии ломала бы скрипт)."""
    return ["osascript",
            "-e", "on run argv",
            "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
            "-e", "end run",
            body, title]


class MacNotifier(Notifier):
    def show(self, text: str) -> None:
        subprocess.Popen(osascript_argv(APP_TITLE, text))


class LinuxNotifier(Notifier):
    def show(self, text: str) -> None:
        subprocess.Popen(["notify-send", APP_TITLE, text])


def platform_notifier(paths: "AppPaths") -> Notifier:
    """Реализация для текущей ОС (composition root — Services.create)."""
    if sys.platform == "win32":
        return WindowsToastNotifier(str(paths.icon_ico), str(paths.icon))
    if sys.platform == "darwin":
        return MacNotifier()
    return LinuxNotifier()
