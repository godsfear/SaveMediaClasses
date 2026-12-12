"""
Один экземпляр приложения (Windows).

Второй экземпляр помечал загрузки первого как прерванные (статусы в общей
БД), его установщик обновления ждал выхода только «своего» процесса, а
config.json писали оба. Поэтому до запуска Flet: именованный mutex; занят —
поднять окно первого экземпляра и выйти.
"""

from __future__ import annotations

import os

MUTEX_PREFIX = "Local\\SaveMedia-"
# Класс окна Flutter-раннера Windows: по одному заголовку можно было бы
# поднять, например, окно Проводника с папкой «SaveMedia».
_FLUTTER_WINDOW_CLASS = "FLUTTER_RUNNER_WIN32_WINDOW"
_ERROR_ALREADY_EXISTS = 183
_ERROR_ACCESS_DENIED  = 5

# Дескриптор держим до конца процесса: закрытый дескриптор освободил бы mutex.
_handle = None


def mutex_name(data_dir) -> str:
    """Имя mutex — по папке данных: защищать надо одну БД и один config.json,
    а копия из исходников (своя папка данных) рядом с установленной — законна."""
    import hashlib
    # realpath: subst, junction и короткое имя 8.3 — одна и та же папка.
    real = os.path.realpath(str(data_dir))
    digest = hashlib.sha1(real.casefold().encode("utf-8")).hexdigest()[:12]
    return MUTEX_PREFIX + digest


def acquire(name: str) -> bool:
    """Занять mutex экземпляра. False — его уже держит другой экземпляр.
    Не Windows — всегда True (защиты нет)."""
    global _handle
    if os.name != "nt":
        return True
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if not handle:
        # NULL: mutex есть, но открыть его нельзя — первый экземпляр запущен
        # «от имени администратора» (DACL повышенного токена). Это «уже
        # запущено», а не повод работать вторым экземпляром на той же базе.
        # Иная ошибка — запуск разрешён (как без защиты).
        return error not in (_ERROR_ACCESS_DENIED, _ERROR_ALREADY_EXISTS)
    if error == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return False
    _handle = handle
    return True


def activate_existing(title: str = "SaveMedia") -> bool:
    """Поднять окно уже запущенного экземпляра. False — окно не найдено."""
    if os.name != "nt":
        return False
    import ctypes
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    hwnd = user32.FindWindowW(_FLUTTER_WINDOW_CLASS, title)
    if not hwnd:
        return False
    if not user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
        return True          # первый экземпляр ещё стартует — окно покажет он сам
    # SW_RESTORE — только свёрнутому: развёрнутое он вернул бы к обычному
    # размеру (R139).
    if user32.IsIconic(ctypes.c_void_p(hwnd)):
        user32.ShowWindow(ctypes.c_void_p(hwnd), 9)
    user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
    return True


def show_message(text: str, title: str = "SaveMedia") -> None:
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)   # MB_ICONINFORMATION
