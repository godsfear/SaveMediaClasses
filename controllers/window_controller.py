"""
WindowController — управление окном приложения.

Ответственность:
  - Применить сохранённую геометрию окна при старте.
  - Сохранить текущую геометрию + state в config.json.
  - Перехватить событие закрытия и корректно завершить приложение.
  - Реализовать принудительный выход (кнопка Exit).

Намеренно не знает про экраны и навигацию.
"""

from __future__ import annotations

import ctypes
import os
from dataclasses import replace
from typing import TYPE_CHECKING

import flet as ft

from app_logging import get_logger
from events import SettingsChangedEvent, AppClosingEvent, WindowStateEvent
from i18n import Locale

_log = get_logger("app")

if TYPE_CHECKING:
    from managers.config_persister import ConfigPersister
    from services import Services


def window_event_visibility(ev: str) -> "bool | None":
    """Видимость окна по имени события: True — на виду, False — скрыто/без
    фокуса, None — событие не про видимость (resize/move/close...).
    Скрывающие маркеры проверяются первыми: "unmaximize" содержит "maximize"."""
    if any(m in ev for m in ("blur", "minimize", "hide")):
        return False
    if any(m in ev for m in ("focus", "restore", "show", "maximize")):
        return True
    return None


_FALLBACK_AREA = (0, 0, 1920, 1080)


def monitor_work_area(geo) -> tuple[int, int, int, int] | None:
    """Рабочая область монитора, ближайшего к сохранённому окну (x, y, w, h);
    None — WinAPI недоступен (тогда окно не трогаем). Вне Windows мониторы
    не опрашиваем — консервативная область 1920×1080 от начала координат,
    чтобы окно с отключённого монитора не открылось за экраном."""
    if os.name != "nt":
        return _FALLBACK_AREA
    try:
        import ctypes
        from ctypes import wintypes

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        user32 = ctypes.windll.user32
        user32.MonitorFromRect.restype = ctypes.c_void_p
        user32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
        user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]
        rect = wintypes.RECT(geo.left, geo.top, geo.left + geo.width, geo.top + geo.height)
        monitor = user32.MonitorFromRect(ctypes.byref(rect), 2)   # MONITOR_DEFAULTTONEAREST
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        work = info.rcWork
        return work.left, work.top, work.right - work.left, work.bottom - work.top
    except (OSError, AttributeError, ctypes.ArgumentError):
        _log.debug("Monitor work area unavailable", exc_info=True)
        return None


# ── Win32: геометрия окна своего процесса ─────────────────────────────────────
# В сборке flet build окно Flutter живёт в этом же процессе (Python встроен в
# SaveMedia.exe). Его нормальный прямоугольник берём у Windows: клиент Flet не
# синхронизирует resize/move в Python, а у свёрнутого окна отдал бы -32000.

_FLUTTER_WINDOW_CLASS = "FLUTTER_RUNNER_WIN32_WINDOW"
_SW_HIDE, _SW_SHOWNORMAL, _SW_SHOWMAXIMIZED = 0, 1, 3
_WPF_RESTORETOMAXIMIZED = 0x0002


def _placement_struct():
    import ctypes
    from ctypes import wintypes

    class WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT),
                    ("showCmd", wintypes.UINT), ("ptMinPosition", wintypes.POINT),
                    ("ptMaxPosition", wintypes.POINT), ("rcNormalPosition", wintypes.RECT)]
    return WINDOWPLACEMENT


def own_window_handle() -> int | None:
    """HWND окна Flutter этого процесса; None — окно в другом процессе (запуск
    из исходников: окно рисует отдельный клиент Flet) или не Windows."""
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        pid, found = os.getpid(), []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(hwnd, _lparam):
            owner = wintypes.DWORD()
            # HWND — указатель: без обёртки ctypes передал бы его как int и
            # уронил большой дескриптор с ArgumentError.
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(owner))
            if owner.value == pid:
                name = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(wintypes.HWND(hwnd), name, 64)
                if name.value == _FLUTTER_WINDOW_CLASS:
                    found.append(hwnd)
                    return False
            return True

        user32.EnumWindows(visit, 0)
        return found[0] if found else None
    except (OSError, AttributeError, ctypes.ArgumentError):
        _log.debug("Own window handle unavailable", exc_info=True)
        return None


def get_window_placement(hwnd: int) -> "tuple[tuple[int, int, int, int], bool] | None":
    """(нормальный прямоугольник, развёрнуто) окна; None — не удалось."""
    try:
        from ctypes import wintypes
        wp = _placement_struct()()
        wp.length = ctypes.sizeof(wp)
        if not ctypes.windll.user32.GetWindowPlacement(wintypes.HWND(hwnd), ctypes.byref(wp)):
            return None
        r = wp.rcNormalPosition
        # Свёрнутое окно помнит, во что разворачиваться: WPF_RESTORETOMAXIMIZED.
        maximized = (wp.showCmd == _SW_SHOWMAXIMIZED
                     or bool(wp.flags & _WPF_RESTORETOMAXIMIZED))
        return (r.left, r.top, r.right, r.bottom), maximized
    except (OSError, AttributeError, ctypes.ArgumentError):
        _log.debug("GetWindowPlacement failed", exc_info=True)
        return None


def set_window_placement(hwnd: int, rect: tuple[int, int, int, int]) -> bool:
    """Поставить нормальный прямоугольник, не показывая скрытое окно. Окно,
    которое оказалось бы вне всех мониторов, Windows сама вернёт на видимый."""
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        wp = _placement_struct()()
        wp.length = ctypes.sizeof(wp)
        wp.showCmd = (_SW_SHOWNORMAL if user32.IsWindowVisible(wintypes.HWND(hwnd))
                      else _SW_HIDE)
        wp.rcNormalPosition = wintypes.RECT(*rect)
        return bool(user32.SetWindowPlacement(wintypes.HWND(hwnd), ctypes.byref(wp)))
    except (OSError, AttributeError, ctypes.ArgumentError):
        _log.debug("SetWindowPlacement failed", exc_info=True)
        return False


class WindowController:

    def __init__(
        self,
        page: ft.Page,
        svc: "Services",
    ) -> None:
        """
        page — Flet Page.
        svc  — DI-контейнер (через svc.bus публикуются SettingsChangedEvent/AppClosingEvent).
        """
        self._page = page
        self._svc  = svc
        self._log  = get_logger("app")
        self._exit_dialog_open = False
        # Запись конфига при выходе (wire_persistence в app.py); None — нечего писать.
        self.persister: "ConfigPersister | None" = None

    # ── Публичный API ─────────────────────────────────────────────────────────

    def apply_geometry(self) -> None:
        """Применить сохранённую геометрию окна (до показа)."""
        geo = self._svc.state.window
        page = self._page
        hwnd = own_window_handle()
        placed = bool(hwnd and geo.placement and set_window_placement(hwnd, geo.placement))
        if not placed:
            # Конфиг без placement (≤ 1.3.1) или запуск из исходников: логическая
            # геометрия Flet. Окно на втором мониторе (в т.ч. слева/сверху, с
            # отрицательными координатами) остаётся там; вне всех мониторов —
            # возвращается на ближайший.
            area = monitor_work_area(geo)
            if area is not None:
                geo = geo.clamped_to(area)
            page.window.width  = geo.width
            page.window.height = geo.height
            page.window.left   = geo.left
            page.window.top    = geo.top

        if page.platform in [
            ft.PagePlatform.WINDOWS,
            ft.PagePlatform.MACOS,
            ft.PagePlatform.LINUX,
        ]:
            page.window.min_width     = 500
            page.window.min_height    = 550
            page.window.prevent_close = True
            # Окно НЕ прячем: в flet build (нативный flutter) повторный показ
            # из main() не закрепляется и окно остаётся скрытым. Показываем сразу.

    def reveal(self) -> None:
        """Показать окно после page.add() — вызывать после финальной инициализации."""
        if self._page.platform in [
            ft.PagePlatform.WINDOWS,
            ft.PagePlatform.MACOS,
            ft.PagePlatform.LINUX,
        ]:
            self._page.window.visible = True
            if self._svc.state.window.maximized:
                self._page.window.maximized = True

    def register_close_handler(self) -> None:
        """Подписаться на событие закрытия окна."""
        self._page.window.on_event = self._handle_window_event

    def save(self) -> None:
        """Сохранить геометрию окна. В сборке — нормальный прямоугольник от
        Windows (верен у свёрнутого, развёрнутого и только что изменённого
        окна); иначе — логическая геометрия Flet, но свёрнутое или развёрнутое
        окно её не перезаписывает (размеры у них не «нормальные»)."""
        page, state = self._page, self._svc.state
        hwnd = own_window_handle()
        placement = get_window_placement(hwnd) if hwnd else None
        if placement is not None:
            rect, maximized = placement
            state.window = replace(state.window, placement=rect, maximized=maximized)
        else:
            minimized = bool(getattr(page.window, "minimized", False))
            maximized = bool(getattr(page.window, "maximized", False))
            if not minimized:
                state.window = replace(state.window, maximized=maximized)
            if not minimized and not maximized:
                w, h = page.window.width, page.window.height
                l, t = page.window.left,  page.window.top
                if w and w > 10:    state.window.width  = int(w)
                if h and h > 10:    state.window.height = int(h)
                if l is not None:   state.window.left   = int(l)
                if t is not None:   state.window.top    = int(t)
        self._svc.bus.emit(SettingsChangedEvent())

    # ── Обработчики ───────────────────────────────────────────────────────────

    async def request_exit(self, _=None) -> None:
        """Закрыть приложение по желанию пользователя (крестик, «Полный выход»).
        Идут загрузки, раздачи или обновление инструментов — сначала
        подтверждение с причиной: закрытие убивает их процессы (загрузку можно
        докачать из истории, а winget посреди установки оставил бы системный
        пакет недоустановленным)."""
        reason = self._svc.activity.busy_reason()
        if reason is None:
            await self.force_exit(None)
            return
        if self._exit_dialog_open:          # повторный крестик — не плодим диалоги
            return
        s = Locale.load(self._svc.state.language)

        def dismiss(_e=None) -> None:
            self._exit_dialog_open = False
            self._page.pop_dialog()

        async def close_anyway(_e) -> None:
            dismiss()
            await self.force_exit(None)

        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Text(s.close_confirm_tools_title if reason == "tools"
                          else s.close_confirm_title),
            content=ft.Text(s.close_confirm_tools if reason == "tools"
                            else s.close_confirm_text, width=380),
            actions=[
                ft.TextButton(s.btn_cancel, on_click=dismiss),
                ft.TextButton(s.btn_exit_anyway, on_click=close_anyway),
            ],
        )
        self._exit_dialog_open = True
        self._page.show_dialog(dlg)

    def save_now(self) -> bool:
        """Геометрия окна и настройки — на диск сейчас. False — config.json не
        записан (только для чтения, занят)."""
        try:
            self.save()
        except Exception:
            self._log.exception("Failed to save window geometry before exit")
        if self.persister is None:
            return True
        try:
            return self.persister.flush()
        except Exception:   # не OSError (сериализация) — окно всё равно должно закрываться
            self._log.exception("Failed to save config before exit")
            return False

    async def force_exit(self, _=None) -> None:
        """Сохранить и закрыть без вопросов о загрузках (после подтверждения).
        Настройки не записались — спросить, закрыть ли без сохранения."""
        await self._exit(cancellable=True)

    async def exit_for_install(self) -> None:
        """Закрыться ради установщика: он уже ждёт выхода — отменить нельзя,
        сбой сохранения только сообщается."""
        await self._exit(cancellable=False)

    async def _exit(self, cancellable: bool) -> None:
        if self._exit_dialog_open:
            if cancellable:                 # уже спрашиваем — повторный крестик
                return
            # Установщик ждёт выхода и через 60 с закроет приложение силой —
            # открытый вопрос о выходе снимается, выход продолжается.
            self._exit_dialog_open = False
            self._page.pop_dialog()
        # Запись — ДО AppClosingEvent: на нём останавливаются загрузки и
        # освобождаются экраны, после него «Отмена» вернула бы мёртвое окно.
        if self.save_now():
            await self._destroy()
            return
        s = Locale.load(self._svc.state.language)

        def dismiss(_e=None) -> None:
            self._exit_dialog_open = False
            self._page.pop_dialog()

        async def close_unsaved(_e) -> None:
            dismiss()
            await self._destroy()

        actions = [ft.TextButton(s.btn_close_unsaved, on_click=close_unsaved)]
        if cancellable:
            actions.insert(0, ft.TextButton(s.btn_cancel, on_click=dismiss))
        self._exit_dialog_open = True
        self._page.show_dialog(ft.AlertDialog(
            modal=True, title=ft.Text(s.config_issue_title),
            content=ft.Text(s.fmt("exit_save_failed",
                                  detail=str(self._svc.config_mgr.config_file)), width=380),
            actions=actions))

    async def _destroy(self) -> None:
        self._close()
        await self._page.window.destroy()

    async def _handle_window_event(self, e) -> None:
        """Перехватчик событий окна: закрытие (крестик / Alt+F4) + трансляция
        видимости в шину (WindowStateEvent — для подавления уведомлений)."""
        ev = str(getattr(e, "type", None) or getattr(e, "data", None)).lower()
        visibility = window_event_visibility(ev)
        if visibility is not None:
            self._svc.bus.emit(WindowStateEvent(in_view=visibility))
        if "close" in ev:
            await self.request_exit()

    def _close(self) -> None:
        """Снять блокировку закрытия и уведомить подписчиков (teardown через AppClosingEvent)."""
        self._page.window.prevent_close = False
        self._page.window.on_event      = None
        try:
            self._svc.bus.emit(AppClosingEvent())
        except Exception:
            self._log.exception("Teardown failed on window close")
        try:
            self._page.update()
        except Exception as exc:
            self._log.debug("page.update on close skipped: %s", exc)
