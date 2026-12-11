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
    """Запустить процесс по общей политике (вывод читает вызывающий)."""
    return await asyncio.create_subprocess_exec(
        *cmd, stdout=stdout, stderr=stderr, stdin=stdin,
        env=dict(env) if env is not None else None, **platform_kwargs())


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


def request_kill_tree(pid: int) -> bool:
    """Начать убийство дерева процессов, НЕ дожидаясь (для синхронных
    обработчиков UI: пауза/отмена не должны блокировать цикл событий).
    False — убийство даже не началось (taskkill не запустился): вызывающему
    нужен запасной путь."""
    try:
        if os.name == "nt":
            subprocess.Popen(["taskkill", "/F", "/T", "/PID", str(pid)],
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
