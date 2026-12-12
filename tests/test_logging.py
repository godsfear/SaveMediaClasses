"""Файловый лог: свои записи, сторонние библиотеки, ошибки фоновых задач Flet."""

import concurrent.futures
import logging

import pytest

from app_logging import configure_logging, get_logger


@pytest.fixture
def log_file(tmp_path):
    root, own = logging.getLogger(), logging.getLogger("savemedia")
    levels = root.level, own.level
    path = tmp_path / "logs" / "savemedia.log"
    handler = configure_logging(str(path))
    yield path
    root.removeHandler(handler)
    handler.close()
    root.setLevel(levels[0])
    own.setLevel(levels[1])


def _read(path) -> str:
    return path.read_text(encoding="utf-8")


def test_own_info_and_foreign_warnings_reach_file(log_file):
    get_logger("aria2c").info("own info")
    logging.getLogger("flet").info("foreign info")
    logging.getLogger("flet").warning("foreign warning")

    text = _read(log_file)
    assert "[INFO] [aria2c] own info" in text
    assert "foreign info" not in text
    assert "[WARNING] [flet] foreign warning" in text


def test_background_task_exception_is_logged(log_file):
    # Flet 0.86 page.run_task пробрасывает исключение задачи в done-callback
    # concurrent.futures — его пишет логгер concurrent.futures.
    future = concurrent.futures.Future()

    def boom(_f):
        raise RuntimeError("task exploded")

    future.add_done_callback(boom)
    future.set_result(None)

    text = _read(log_file)
    assert "[concurrent.futures]" in text
    assert "RuntimeError: task exploded" in text


def test_reconfigure_keeps_single_handler(log_file):
    configure_logging(str(log_file))
    ours = [h for h in logging.getLogger().handlers if getattr(h, "_savemedia", False)]
    assert len(ours) == 1


def test_proxy_credentials_are_masked_in_the_log(log_file):
    """Лог прикладывают к баг-репортам: логин и пароль прокси в нём не
    видны — ни в сообщении, ни в трассе исключения (план 3, шаг 7.6)."""
    log = get_logger("app")
    log.warning("Invalid proxy address in config: %r", "socks5://user:secret@10.0.0.1:1080")
    try:
        raise ValueError("cannot use http://bob:hunter2@proxy:3128")
    except ValueError:
        log.exception("Resume refused")
    text = _read(log_file)
    assert "secret" not in text and "hunter2" not in text
    assert "socks5://***@10.0.0.1:1080" in text and "http://***@proxy:3128" in text


def test_log_hides_a_passkey_and_cuts_a_huge_record(log_file):
    """R133, R144: passkey в записи лога маскируется; запись длиннее 64 КБ
    обрезается после маскировки (с пометкой) — пароль не обрезается
    наполовину."""
    get_logger("aria2c").info("failed: https://t/dl.php?id=1&passkey=SECRET")
    get_logger("aria2c").info("x" * 200_000 + " http://u:secret@h/")
    text = _read(log_file)
    assert "SECRET" not in text and "passkey=***" in text
    [line] = [ln for ln in text.splitlines() if "xxxx" in ln]
    assert len(line) < 70_000 and "secret" not in line
