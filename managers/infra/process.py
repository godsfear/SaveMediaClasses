"""
Запуск внешних CLI-процессов — одна политика для всего приложения.

  * без консольного окна на Windows (CREATE_NO_WINDOW + скрытый STARTUPINFO):
    оконная сборка иначе мигала бы консолью на каждом вызове;
  * отдельная группа процессов на POSIX — чтобы убить процесс вместе с детьми;
  * убийство ДЕРЕВА (yt-dlp → ffmpeg/deno): дети иначе переживают родителя
    и продолжают качать;
  * таймаут убивает дерево и дожидается выхода, а не бросает процесс.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from app_logging import get_logger

_log = get_logger("app")


# Встроенный Python Flet/Serious Python выставляет эти переменные process-wide.
# Передавать их внешнему Python/PyPI launcher (например, yt-dlp.exe) или
# перезапущенному SaveMedia нельзя: тот начнёт искать stdlib и пакеты внутри
# bundle приложения.
EMBEDDED_PYTHON_ENV = frozenset({
    "PYTHONHOME", "PYTHONPATH", "PYTHONNOUSERSITE", "PYTHONINSPECT",
    "PYTHONEXECUTABLE", "PYTHONSAFEPATH", "__PYVENV_LAUNCHER__", "VIRTUAL_ENV",
})


def without_embedded_python(env: Mapping[str, str]) -> dict[str, str]:
    """Копия окружения без переменных встроенного Python. Ключи окружения
    Windows регистронезависимы — сравнение по casefold."""
    embedded = {name.casefold() for name in EMBEDDED_PYTHON_ENV}
    return {name: value for name, value in env.items() if name.casefold() not in embedded}


@dataclass(frozen=True)
class ProcessResult:
    returncode: int | None   # None — процесс убит по таймауту
    output:     bytes        # stdout (и stderr, если слит в него)
    timed_out:  bool

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def text(self) -> str:
        return self.output.decode("utf-8", errors="replace").strip()


def platform_kwargs() -> dict[str, Any]:
    """Аргументы создания процесса: без консоли (Windows) / своя группа (POSIX)."""
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW   # wShowWindow=0 → скрыто
        return {"startupinfo": startup,
                "creationflags": subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


async def spawn(cmd: Sequence[str], *, env: Mapping[str, str] | None,
                stdout: int = asyncio.subprocess.PIPE,
                stderr: int = subprocess.STDOUT,
                stdin: int = subprocess.DEVNULL) -> asyncio.subprocess.Process:
    """Запустить процесс по общей политике (вывод читает вызывающий). На
    Windows процесс (и всё, что он запустит) попадает в Job Object
    приложения — умирает вместе с ним, даже при падении или снятии задачи."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=stdout, stderr=stderr, stdin=stdin,
        env=dict(env) if env is not None else None, **platform_kwargs())
    _assign_to_job(proc.pid)
    return proc


# ── Job Object: дочерние процессы не переживают приложение ────────────────────
# В job попадают только процессы из spawn() (загрузчики, проверки версий). Сам
# процесс приложения — нет: плеер, Блокнот или браузер, открытые из SaveMedia,
# и установщик обновления должны жить после её закрытия.

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_SET_QUOTA, _PROCESS_TERMINATE = 0x0100, 0x0001
_job_handle: int | None = None   # 0 — создать не удалось (не пытаться снова)


def _job() -> int | None:
    global _job_handle
    if os.name != "nt":
        return None
    if _job_handle is None:
        _job_handle = _create_kill_on_close_job() or 0
    return _job_handle or None


def _create_kill_on_close_job() -> int | None:
    try:
        import ctypes
        from ctypes import wintypes

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC),
                        ("IoInfo", ctypes.c_uint64 * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW")
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
                wintypes.HANDLE(job), _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(wintypes.HANDLE(job))
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject")
        return job
    except (OSError, AttributeError):
        _log.warning("Job Object unavailable: child processes may outlive the app",
                     exc_info=True)
        return None


def _assign_to_job(pid: int) -> None:
    """Включить процесс в job приложения; не вышло — работаем как раньше.
    ponytail: процесс назначается сразу после старта, а не из CREATE_SUSPENDED
    (asyncio его не умеет) — дети, запущенные в первые миллисекунды, мимо job;
    наши загрузчики запускают ffmpeg много позже."""
    job = _job()
    if not job:
        return
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not handle:
            return    # процесс уже вышел
        try:
            if not kernel32.AssignProcessToJobObject(wintypes.HANDLE(job),
                                                     wintypes.HANDLE(handle)):
                _log.debug("AssignProcessToJobObject failed for %s: %s",
                           pid, ctypes.get_last_error())
        finally:
            kernel32.CloseHandle(wintypes.HANDLE(handle))
    except (OSError, AttributeError):
        _log.debug("Failed to assign %s to the job", pid, exc_info=True)


def _close_job() -> None:
    """Закрыть job (все его процессы завершаются) — для тестов; приложение
    закрывает его, просто завершаясь."""
    global _job_handle
    if _job_handle:
        import ctypes
        from ctypes import wintypes
        ctypes.WinDLL("kernel32").CloseHandle(wintypes.HANDLE(_job_handle))
    _job_handle = None


async def run_process(cmd: Sequence[str], *, timeout: float,
                      env: Mapping[str, str] | None,
                      stderr: int = subprocess.STDOUT) -> ProcessResult:
    """Запустить и дождаться. Таймаут или отмена — дерево процесса убивается."""
    proc = await spawn(cmd, env=env, stderr=stderr)
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await kill_tree(proc)
        return ProcessResult(None, b"", True)
    except BaseException:          # отмена задачи (закрытие приложения) — не бросаем детей
        await kill_tree(proc)
        raise
    return ProcessResult(proc.returncode, output or b"", False)


def system_exe(*parts: str) -> str:
    """Системная программа Windows по полному пути (%SystemRoot%\\System32\\…):
    не из PATH и не из текущей папки, где её могли подменить."""
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", *parts)


def powershell_exe() -> str:
    return system_exe("WindowsPowerShell", "v1.0", "powershell.exe")


def request_kill_tree(pid: int) -> bool:
    """Начать убийство дерева процессов, НЕ дожидаясь (для синхронных
    обработчиков UI: пауза/отмена не должны блокировать цикл событий).
    False — убийство даже не началось (taskkill не запустился): вызывающему
    нужен запасной путь."""
    try:
        if os.name == "nt":
            subprocess.Popen([system_exe("taskkill.exe"), "/F", "/T", "/PID", str(pid)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, **platform_kwargs())
        else:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        return True
    except (OSError, ProcessLookupError):
        _log.warning("Failed to kill process tree %s", pid, exc_info=True)
        return False


async def kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Убить процесс с детьми и дождаться его выхода."""
    if proc.returncode is not None:
        return
    request_kill_tree(proc.pid)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        try:
            proc.kill()            # дерево не убилось — хотя бы сам процесс
        except ProcessLookupError:
            pass                   # успел выйти сам
        await proc.wait()
