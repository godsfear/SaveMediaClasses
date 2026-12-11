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

import os
from typing import TYPE_CHECKING

import flet as ft

from app_logging import get_logger
from events import SettingsChangedEvent, AppClosingEvent, WindowStateEvent
from i18n import Locale

_log = get_logger("app")

if TYPE_CHECKING:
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
    except (OSError, AttributeError):
        _log.debug("Monitor work area unavailable", exc_info=True)
        return None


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

    # ── Публичный API ─────────────────────────────────────────────────────────

    def apply_geometry(self) -> None:
        """Применить сохранённую геометрию окна и показать его."""
        geo = self._svc.state.window
        area = monitor_work_area(geo)
        if area is not None:
            # Окно на втором мониторе (в т.ч. слева/сверху от основного, с
            # отрицательными координатами) остаётся там; вне всех мониторов —
            # возвращается на ближайший.
            geo = geo.clamped_to(area)
        page = self._page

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

    def register_close_handler(self) -> None:
        """Подписаться на событие закрытия окна."""
        self._page.window.on_event = self._handle_window_event

    def save(self) -> None:
        """Сохранить текущую геометрию окна и state."""
        page = self._page
        w, h = page.window.width, page.window.height
        l, t = page.window.left,  page.window.top
        state = self._svc.state
        if w and w > 10:    state.window.width  = int(w)
        if h and h > 10:    state.window.height = int(h)
        if l is not None:   state.window.left   = int(l)
        if t is not None:   state.window.top    = int(t)
        self._svc.bus.emit(SettingsChangedEvent())

    # ── Обработчики ───────────────────────────────────────────────────────────

    async def request_exit(self, _=None) -> None:
        """Закрыть приложение по желанию пользователя (крестик, «Полный выход»).
        Идут загрузки или раздачи — сначала подтверждение: закрытие убивает
        их процессы (докачать можно из истории, но молча это делать нельзя)."""
        if not self._svc.downloads.has_running_processes():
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
            title=ft.Text(s.close_confirm_title),
            content=ft.Text(s.close_confirm_text, width=380),
            actions=[
                ft.TextButton(s.btn_cancel, on_click=dismiss),
                ft.TextButton(s.btn_exit_anyway, on_click=close_anyway),
            ],
        )
        self._exit_dialog_open = True
        self._page.show_dialog(dlg)

    async def force_exit(self, _) -> None:
        """Сохранить и уничтожить окно без вопросов (после подтверждения,
        перед установкой обновления)."""
        try:
            self.save()
        except Exception:
            self._log.exception("Failed to save config before exit")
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
