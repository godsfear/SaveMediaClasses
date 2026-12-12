"""managers/infra: процессы, установка из zip, разбор релизов GitHub, троттлинг."""

import asyncio
import os
import sys
import zipfile

import pytest

from managers.infra.archive import install_members_from_zip
from managers.infra.github import parse_release
from managers.infra.process import run_process
from ui_utils import ProgressThrottle


# ── Процессы ──────────────────────────────────────────────────────────────────

def test_run_process_collects_output_and_code():
    result = asyncio.run(run_process(
        [sys.executable, "-c", "import sys; print('hi'); sys.exit(3)"],
        timeout=30, env=None))
    assert result.returncode == 3 and not result.ok and not result.timed_out
    assert result.text() == "hi"


def test_run_process_timeout_kills_the_process_tree(tmp_path):
    """Таймаут убивает и дочерний процесс (как yt-dlp → ffmpeg), не бросая его."""
    marker = tmp_path / "child_alive"
    child = (f"import time, pathlib; time.sleep(3); "
             f"pathlib.Path(r'{marker}').write_text('x')")
    parent = (f"import subprocess, sys, time; "
              f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)")

    result = asyncio.run(run_process([sys.executable, "-c", parent], timeout=1, env=None))

    assert result.timed_out and result.returncode is None
    asyncio.run(asyncio.sleep(4))
    assert not marker.exists()          # ребёнок убит вместе с родителем


# ── Установка из zip ──────────────────────────────────────────────────────────

def _zip(path, files: dict):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return str(path)


def test_install_takes_basenames_only_and_replaces_old(tmp_path):
    dest = tmp_path / "tools"
    dest.mkdir()
    (dest / "ffmpeg.exe").write_text("old")
    archive = _zip(tmp_path / "a.zip", {
        "ffmpeg-7.1/bin/ffmpeg.exe": "new-ffmpeg",
        "ffmpeg-7.1/bin/FFPROBE.EXE": "new-ffprobe",
        "../../evil/ffmpeg.exe": "evil",          # путь в архиве игнорируется
        "ffmpeg-7.1/doc/readme.txt": "doc",
    })

    installed = install_members_from_zip(archive, str(dest), {"ffmpeg.exe", "ffprobe.exe"})

    assert sorted(os.path.basename(p) for p in installed) == ["ffmpeg.exe", "ffprobe.exe"]
    assert (dest / "ffmpeg.exe").read_text() == "new-ffmpeg"
    assert sorted(p.name for p in dest.iterdir()) == ["ffmpeg.exe", "ffprobe.exe"]


def test_incomplete_archive_changes_nothing(tmp_path):
    dest = tmp_path / "tools"
    dest.mkdir()
    (dest / "ffmpeg.exe").write_text("old")
    archive = _zip(tmp_path / "a.zip", {"bin/ffmpeg.exe": "new"})

    with pytest.raises(RuntimeError, match="ffprobe.exe"):
        install_members_from_zip(archive, str(dest), {"ffmpeg.exe", "ffprobe.exe"})

    assert (dest / "ffmpeg.exe").read_text() == "old"
    assert [p.name for p in dest.iterdir()] == ["ffmpeg.exe"]


def test_failed_replacement_rolls_back_whole_set(tmp_path, monkeypatch):
    """Сбой на втором файле возвращает и первый — смешанного комплекта нет."""
    import managers.infra.archive as archive_module
    dest = tmp_path / "tools"
    dest.mkdir()
    (dest / "a.exe").write_text("old-a")
    (dest / "b.exe").write_text("old-b")
    archive = _zip(tmp_path / "a.zip", {"a.exe": "new-a", "b.exe": "new-b"})
    real_replace = os.replace

    def flaky_replace(src, dst):
        if str(dst).endswith("b.exe") and ".staging-" in str(src):
            raise PermissionError("b.exe is in use")
        return real_replace(src, dst)

    monkeypatch.setattr(archive_module.os, "replace", flaky_replace)
    with pytest.raises(PermissionError):
        install_members_from_zip(archive, str(dest), {"a.exe", "b.exe"})

    assert (dest / "a.exe").read_text() == "old-a"
    assert (dest / "b.exe").read_text() == "old-b"


# ── GitHub ────────────────────────────────────────────────────────────────────

def test_parse_release_maps_assets_and_skips_garbage():
    rel = parse_release({
        "tag_name": "v1.2.0", "html_url": "https://gh/r",
        "assets": [{"name": "SaveMedia_win64.zip", "browser_download_url": "https://gh/z"},
                   {"name": "broken"}, "junk"],
    })
    assert rel.tag == "v1.2.0" and rel.page_url == "https://gh/r"
    assert rel.asset_url("SaveMedia_win64.zip") == "https://gh/z"
    assert rel.find_asset_url(lambda n: n.endswith(".zip")) == "https://gh/z"
    assert parse_release({"message": "API rate limit exceeded"}) is None
    assert parse_release(["not", "a", "dict"]) is None


# ── Троттлинг прогресса ───────────────────────────────────────────────────────

def test_progress_throttle_passes_one_percent_steps_and_edges():
    t = ProgressThrottle()
    emitted = [p for p in (0.0, 0.001, 0.005, 0.011, 0.015, 0.03, 1.0) if t.should_emit(p)]
    assert emitted == [0.0, 0.011, 0.03, 1.0]
    assert t.should_emit(None)              # неопределённый — всегда
    t.reset()
    assert t.should_emit(0.5)


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object — Windows")
def test_spawned_processes_die_with_the_job(tmp_path):
    """Процессы из spawn() — в Job Object с KILL_ON_JOB_CLOSE: закрытие job
    (как при падении приложения) завершает их (план 2, шаг 5.6)."""
    from managers.infra import process

    async def run():
        proc = await process.spawn(
            [sys.executable, "-c", "import time; time.sleep(60)"], env=None)
        await asyncio.sleep(0.2)
        assert proc.returncode is None
        process._close_job()
        return await asyncio.wait_for(proc.wait(), timeout=10)

    try:
        assert asyncio.run(run()) is not None      # завершён, а не ждёт 60 с
    finally:
        process._close_job()


def test_remove_tree_retries_and_reports_a_locked_folder(tmp_path):
    """Папку держат ненадолго (антивирус) — повтор её удаляет; держат всё
    время — False, без исключения (её уберёт следующее обновление)."""
    from managers.infra.archive import remove_tree
    free = tmp_path / "free"
    (free / "sub").mkdir(parents=True)
    (free / "sub" / "a.exe").write_bytes(b"x")
    assert remove_tree(str(free)) and not free.exists()

    if sys.platform == "win32":
        locked = tmp_path / "locked"
        locked.mkdir()
        with open(locked / "a.exe", "wb"):         # открытый файл Windows не удалит
            assert remove_tree(str(locked), attempts=2, pause=0.01) is False
        assert remove_tree(str(locked)) is True
