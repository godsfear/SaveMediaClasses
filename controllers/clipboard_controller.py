"""
ClipboardController — слежение за буфером обмена.

Ответственность:
  - Фоновый опрос буфера (page.clipboard), пока включён state.clipboard_watch.
  - Распознавание ссылок на загрузку (ProviderRegistry.extract_urls) и публикация
    ClipboardUrlEvent — поле URL пополняет сам MainScreen по подписке.
  - Windows: перехват СКОПИРОВАННЫХ ФАЙЛОВ (Ctrl+C в проводнике кладёт
    CF_HDROP-список путей, а не текст — Flet его не видит). Пути фильтруются
    тем же валидатором, что и текст: проходят только .torrent/.metalink.

Не знает про экраны и виджеты (только page для доступа к буферу и шина).
Кнопка-тумблер живёт в тулбаре NavigationController и лишь меняет state —
контроллер перечитывает флаг на каждом цикле, отдельных сигналов не нужно.

Важно: при ВКЛЮЧЕНИИ слежения текущее содержимое буфера принимается за
базовую точку и не трогается — событие вызывают только НОВЫЕ копирования.
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any

import flet as ft

from app_logging import get_logger
from config import CLIPBOARD_POLL_SECONDS, CLIPBOARD_MAX_CHARS, safe_str
from events import AppClosingEvent, ClipboardUrlEvent

if TYPE_CHECKING:
    from services import Services

_CF_HDROP = 15   # стандартный формат буфера Windows: список скопированных файлов
_CF_UNICODETEXT = 13


def clipboard_has_text() -> bool:
    """Есть ли в буфере текст. Пустой ответ при тексте в буфере — неудачное
    чтение (буфер на миг занят), а не «буфер опустел»."""
    if os.name != "nt":
        return False
    import ctypes
    return bool(ctypes.windll.user32.IsClipboardFormatAvailable(_CF_UNICODETEXT))


def clipboard_file_paths() -> list[str] | None:
    """Пути файлов из буфера обмена (копирование в проводнике Windows).

    Читает CF_HDROP напрямую через WinAPI (ctypes): OpenClipboard →
    GetClipboardData → DragQueryFileW. Файлов нет (и не-Windows) — пустой
    список; файлы есть, но буфер занят другим процессом или чтение
    сорвалось — None: это не «буфер опустел», опрос повторится на следующем
    тике.
    """
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    user32  = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    # restype/argtypes обязательны: на 64-битной Windows дефолтный c_int
    # обрезал бы HANDLE до 32 бит.
    user32.GetClipboardData.restype = ctypes.c_void_p
    shell32.DragQueryFileW.argtypes = [
        ctypes.c_void_p, wintypes.UINT, ctypes.c_wchar_p, wintypes.UINT,
    ]

    paths: list[str] = []
    try:
        if not user32.IsClipboardFormatAvailable(_CF_HDROP):
            return []
        if not user32.OpenClipboard(None):
            return None
        try:
            handle = user32.GetClipboardData(_CF_HDROP)
            if handle:
                count = shell32.DragQueryFileW(handle, 0xFFFFFFFF, None, 0)
                for i in range(count):
                    length = shell32.DragQueryFileW(handle, i, None, 0)
                    buf = ctypes.create_unicode_buffer(length + 1)
                    shell32.DragQueryFileW(handle, i, buf, length + 1)
                    if buf.value:
                        paths.append(buf.value)
        finally:
            user32.CloseClipboard()
    except Exception:
        get_logger("app").debug("CF_HDROP clipboard read failed", exc_info=True)
        return None
    return paths


class ClipboardController:

    def __init__(self, page: ft.Page, svc: "Services", clipboard: Any = None) -> None:
        """clipboard — сервис буфера обмена (в тестах — подставной); по
        умолчанию создаётся в run()."""
        self._page    = page
        self._svc     = svc
        self._log     = get_logger("app")
        self._stopped = False
        self._clipboard = clipboard
        self._poll_failed = False
        svc.bus.on(AppClosingEvent, lambda _e: self._stop())

    def _stop(self) -> None:
        self._stopped = True

    async def run(self) -> None:
        """Цикл опроса; запускается один раз (page.run_task в app.py) и живёт
        до закрытия приложения. Выключенное слежение = холостые тики.

        Текст и скопированные файлы отслеживаются раздельно (своя базовая
        точка у каждого): копирование файла в проводнике не меняет текстовый
        буфер и наоборот."""
        last_text:   str | None = None
        last_files:  tuple      = ()
        was_enabled: bool       = False
        if self._clipboard is None:
            # Один сервис на всё время работы: page.clipboard создавал новый на
            # каждый опрос (Flet снимает лишние лишь после UI-событий — в простое
            # они копились) и уйдёт во Flet 0.90. Создаётся здесь: run_task задаёт
            # контекст страницы, без него сервис молча не регистрируется.
            self._clipboard = ft.Clipboard()

        while not self._stopped:
            try:
                enabled = self._svc.state.clipboard_watch
                if enabled:
                    text  = safe_str(await self._clipboard.get())
                    read  = clipboard_file_paths()
                    # Не прочиталось (буфер на миг занят) — это не «опустел»:
                    # база остаётся, иначе то же самое предлагалось бы снова.
                    files = last_files if read is None else tuple(read)
                    if not text and was_enabled and clipboard_has_text():
                        text = last_text
                    if not was_enabled:
                        # Только что включили: запомнить как базу, не обрабатывать.
                        last_text, last_files = text, files
                    else:
                        # База — то, что в буфере сейчас, даже если это картинка
                        # (пустой текст): X → картинка → X предлагается дважды.
                        if files != last_files:
                            last_files = files
                            # Тот же валидатор, что и для текста: из скопированных
                            # файлов проходят только задания (.torrent/.metalink).
                            tasks = self._svc.providers.extract_urls("\n".join(files))
                            if tasks:
                                self._svc.bus.emit(ClipboardUrlEvent(urls=tuple(tasks)))
                        if text != last_text:
                            last_text = text
                            if text and len(text) <= CLIPBOARD_MAX_CHARS:
                                urls = self._svc.providers.extract_urls(text)
                                if urls:
                                    self._svc.bus.emit(ClipboardUrlEvent(urls=tuple(urls)))
                was_enabled = enabled
            except Exception:
                # Буфер бывает занят другим процессом / содержит не-текст —
                # это не ошибка приложения, просто пропускаем тик. Первый сбой —
                # warning: если сервис не работает вовсе, слежение не должно
                # умереть молча.
                if not self._poll_failed:
                    self._poll_failed = True
                    self._log.warning("Clipboard poll failed", exc_info=True)
                else:
                    self._log.debug("Clipboard poll failed", exc_info=True)
            await asyncio.sleep(CLIPBOARD_POLL_SECONDS)
