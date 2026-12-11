"""Один экземпляр: второй захват того же mutex сообщает, что экземпляр уже есть."""

import subprocess
import sys
import uuid

import pytest

import single_instance


@pytest.mark.skipif(sys.platform != "win32", reason="Windows mutex")
def test_second_process_sees_running_instance():
    name = f"Local\\SaveMedia-test-{uuid.uuid4().hex}"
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
