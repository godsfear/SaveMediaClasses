"""Один экземпляр: второй захват того же mutex сообщает, что экземпляр уже есть."""

import subprocess
import sys
import uuid

import pytest

import single_instance


@pytest.mark.skipif(sys.platform != "win32", reason="Windows mutex")
def test_second_process_sees_running_instance():
    name = single_instance.mutex_name(f"test-{uuid.uuid4().hex}")
    assert single_instance.acquire(name) is True           # первый экземпляр

    probe = subprocess.run(
        [sys.executable, "-c",
         "import sys, single_instance; sys.exit(0 if single_instance.acquire(sys.argv[1]) else 7)",
         name],
        cwd=str(__import__("pathlib").Path(single_instance.__file__).parent),
        capture_output=True, timeout=30)

    assert probe.returncode == 7                            # второй — отказ


def test_non_windows_has_no_guard(monkeypatch):
    monkeypatch.setattr(single_instance.os, "name", "posix")
    assert single_instance.acquire("x") is True
    assert single_instance.activate_existing() is False


def test_mutex_is_per_data_folder():
    """Копия из исходников (своя папка данных) рядом с установленной — законна;
    одна папка данных (одна БД, один config) — один экземпляр."""
    a = single_instance.mutex_name("C:/Program Files/SaveMedia")
    assert a == single_instance.mutex_name("c:/program files/savemedia")
    assert a != single_instance.mutex_name("D:/src/savemedia")
    assert a.startswith("Local\\SaveMedia-")


@pytest.mark.parametrize("error, expected", [(5, False), (183, False), (87, True)],
                         ids=["access-denied", "already-exists", "other-error"])
def test_mutex_open_failure(monkeypatch, error, expected):
    """CreateMutexW вернул NULL: «нет доступа» (первый запущен от имени
    администратора) — это «уже запущено», а не второй экземпляр на той же
    базе (план 3, шаг 7.8). Иная ошибка — запуск разрешён, как без mutex."""
    import ctypes

    class Kernel32:
        class CreateMutexW:
            restype = None

            def __new__(cls, *args):
                return None                       # NULL

        @staticmethod
        def CloseHandle(handle):
            raise AssertionError("NULL не закрывают")

    monkeypatch.setattr(single_instance.os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: Kernel32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)
    assert single_instance.acquire("x") is expected


def test_mutex_is_the_same_for_every_spelling_of_one_folder(tmp_path, monkeypatch):
    """subst, junction, короткое имя 8.3 — одна папка данных, один mutex (R80)."""
    real = tmp_path / "data"
    real.mkdir()
    alias = tmp_path / "alias"
    monkeypatch.setattr(single_instance.os.path, "realpath",
                        lambda p: str(real) if str(p) == str(alias) else str(p))
    assert single_instance.mutex_name(alias) == single_instance.mutex_name(real)


class _User32:
    """Подменный user32: окно первого экземпляра в заданном состоянии."""

    def __init__(self, visible, iconic):
        self.calls = []
        self.FindWindowW = _Fn(lambda cls, title: 42)
        self.IsWindowVisible = lambda hwnd: visible
        self.IsIconic = lambda hwnd: iconic
        self.ShowWindow = lambda hwnd, cmd: self.calls.append(("show", cmd))
        self.SetForegroundWindow = lambda hwnd: self.calls.append(("front",))


class _Fn:
    def __init__(self, fn):
        self.fn, self.restype = fn, None

    def __call__(self, *args):
        return self.fn(*args)


@pytest.mark.skipif(sys.platform != "win32", reason="окна Windows")
@pytest.mark.parametrize("visible, iconic, calls", [
    (True, False, [("front",)]),                 # развёрнутое/обычное — размер не трогаем
    (True, True, [("show", 9), ("front",)]),     # свёрнутое — восстановить
    (False, False, []),                          # ещё стартует (окно скрыто) — не показывать
], ids=["shown", "minimized", "starting"])
def test_second_launch_keeps_the_window_state(monkeypatch, visible, iconic, calls):
    """R139: повторный запуск не возвращает развёрнутое окно к обычному
    размеру (SW_RESTORE) и не показывает окно стартующего экземпляра раньше
    времени (план 6, шаг 15.5)."""
    import ctypes
    user32 = _User32(visible, iconic)
    monkeypatch.setattr(ctypes, "windll", type("W", (), {"user32": user32})())
    assert single_instance.activate_existing() is True
    assert user32.calls == calls
