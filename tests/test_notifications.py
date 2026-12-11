"""Тесты уведомлений: сборка тоста (XML + PS) и маппинг видимости окна."""

import base64
import subprocess
import sys

import pytest

from controllers.notification_controller import NotificationController
from events import DownloadCompletedEvent, EventBus, WindowStateEvent
from managers.download_repository import DownloadRecord
from managers.notifiers import (
    PS_LOAD_TOAST_XML, PS_SHOW_TOAST, TOAST_XML_ENV, Notifier, build_toast_xml,
    encode_ps, osascript_argv, toast_process,
)
from state import AppState
from controllers.window_controller import window_event_visibility


def test_toast_xml_escapes_markup():
    xml = build_toast_xml("SaveMedia", 'Видео <best> & "клип"')
    assert "&lt;best&gt;" in xml and "&amp;" in xml
    assert "<text>SaveMedia</text>" in xml
    assert xml.startswith("<toast>") and xml.endswith("</toast>")
    assert "<image" not in xml                       # без иконки — без элемента


def test_toast_xml_embeds_icon():
    xml = build_toast_xml("SaveMedia", "done", "file:///C:/app/SaveMedia.png")
    assert 'placement="appLogoOverride"' in xml
    assert 'src="file:///C:/app/SaveMedia.png"' in xml


# Название видео приходит с сайта — это недоверенный ввод. PowerShell считает
# кавычками и типографские ‘’‚‛, поэтому текст не должен попадать в скрипт.
_PAYLOADS = [
    "файл д'Артаньяна",
    "x’+$(New-Item -ItemType File -Path $env:TEMP\\pwned)+’y",
    'He said "hi" `n $env:USERNAME',
]


@pytest.mark.parametrize("text", _PAYLOADS)
def test_toast_script_is_constant_and_text_goes_via_env(text):
    xml = build_toast_xml("", text)
    argv, env = toast_process(xml)

    script = base64.b64decode(argv[-1]).decode("utf-16-le")
    assert script == PS_SHOW_TOAST                      # от текста не зависит
    assert argv == toast_process(build_toast_xml("", "other"))[0]
    assert env[TOAST_XML_ENV] == xml


def test_toast_script_uses_registered_app_id_and_loads_winrt_types():
    """Тост идёт от ЗАРЕГИСТРИРОВАННОГО AppUserModelID (Windows 11 молча
    отбрасывает тосты незарегистрированных приложений). В Windows PowerShell
    каждый WinRT-тип грузится явно; без XmlDocument скрипт падает с
    «Cannot find type» (проверено живым запуском)."""
    assert "CreateToastNotifier('SaveMedia')" in PS_SHOW_TOAST
    assert f"LoadXml($env:{TOAST_XML_ENV})" in PS_SHOW_TOAST
    assert "Windows.UI.Notifications.ToastNotificationManager," in PS_SHOW_TOAST
    assert "Windows.UI.Notifications.ToastNotification," in PS_SHOW_TOAST
    assert "Windows.Data.Xml.Dom.XmlDocument," in PS_SHOW_TOAST


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell + WinRT")
def test_injection_payload_stays_data_in_real_powershell(tmp_path):
    """Живой PowerShell: XML из окружения загружается как есть, код из названия
    не выполняется (раньше `’+$(…)+’` закрывал строку и исполнялся)."""
    marker = tmp_path / "pwned"
    # Двойные кавычки: старое экранирование удваивало только прямые одинарные,
    # и с ними внедрённый код ломался синтаксически — тест не ловил бы дыру.
    # Эта нагрузка на старом коде (литерал в скрипте) создавала файл.
    text = f'x’+$(New-Item -ItemType File -Path "{marker}")+’y'
    xml = build_toast_xml("", text)
    _argv, env = toast_process(xml)
    script = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8\n"
              + PS_LOAD_TOAST_XML + "$x.GetXml()\n")

    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encode_ps(script)],
        env=env, capture_output=True, timeout=60,
    )

    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    assert not marker.exists()
    assert "New-Item" in out.stdout.decode("utf-8", "replace")


def test_osascript_gets_text_as_arguments():
    argv = osascript_argv("SaveMedia", 'Видео "клип" & \\')
    assert argv[-2:] == ['Видео "клип" & \\', "SaveMedia"]
    assert not any("клип" in a for a in argv[:-2])     # в сам скрипт текст не попадает


# ── Видимость окна по событиям (window.focused/minimized во Flet статичны) ────

@pytest.mark.parametrize("ev,expected", [
    ("windoweventtype.blur",       False),
    ("windoweventtype.minimize",   False),
    ("windoweventtype.hide",       False),
    ("windoweventtype.focus",      True),
    ("windoweventtype.restore",    True),
    ("windoweventtype.show",       True),
    ("windoweventtype.maximize",   True),
    ("windoweventtype.unmaximize", True),    # окно всё ещё видно
    ("windoweventtype.close",      None),    # не про видимость
    ("windoweventtype.resized",    None),
    ("windoweventtype.moved",      None),
])
def test_window_event_visibility(ev, expected):
    assert window_event_visibility(ev) is expected



# ── NotificationController: решение «показывать ли» (доставка — двойник) ──────

class FakeNotifier(Notifier):
    def __init__(self):
        self.shown = []

    def show(self, text):
        self.shown.append(text)


class FakeDb:
    def get(self, task_id):
        return DownloadRecord(task_id=task_id, url="https://ex.com/v",
                              meta='{"title": "Мой клип"}')


def _controller(**state_kw):
    bus, notifier = EventBus(), FakeNotifier()
    state = AppState(language="ru", **state_kw)
    NotificationController(bus, state, FakeDb(), notifier)
    return bus, notifier


def test_completed_download_notifies_with_title_when_window_hidden():
    bus, notifier = _controller()
    bus.emit(WindowStateEvent(in_view=False))
    bus.emit(DownloadCompletedEvent(task_id="t1", success=True, message=""))
    [text] = notifier.shown
    assert "Мой клип" in text


def test_no_notification_when_window_in_view_or_disabled():
    bus, notifier = _controller()
    bus.emit(WindowStateEvent(in_view=True))
    bus.emit(DownloadCompletedEvent(task_id="t1", success=True, message=""))

    bus2, notifier2 = _controller(notify_on_complete=False)
    bus2.emit(DownloadCompletedEvent(task_id="t1", success=True, message=""))

    assert notifier.shown == [] and notifier2.shown == []


def test_notifier_failure_does_not_break_event_handling():
    class Broken(Notifier):
        def show(self, text):
            raise FileNotFoundError("notify-send")

    bus = EventBus()
    NotificationController(bus, AppState(), FakeDb(), Broken())
    bus.emit(DownloadCompletedEvent(task_id="t1", success=False, message="x"))   # не бросает
