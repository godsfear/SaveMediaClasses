"""Проверка перед раздачей на настоящем aria2c (план 5, шаги 12.0 и 12.1).

Запуск: SAVEMEDIA_TEST_ARIA2C=<путь к aria2c.exe> pytest tests/test_seed_check_real.py
"""

import asyncio
import dataclasses
import hashlib
import os
import shutil

from tests.aria2_real import (
    Swarm, aria2_provider, make_torrent, needs_aria2, seed_snapshot,
)

pytestmark = needs_aria2

ANNOUNCE = "http://127.0.0.1:9/announce"     # недоступный трекер: сеть не нужна


def _check(provider, snapshot, content_root, content_hash=""):
    return asyncio.run(provider.check_seed_content(snapshot, content_root, content_hash)).verdict


def _digest(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


# ── Характеризация неизменного (шаг 12.0) ─────────────────────────────────────

def test_local_torrent_with_intact_content_passes(tmp_path):
    dl = tmp_path / "dl"
    t = make_torrent(str(dl), "song.mp3", {"song.mp3": os.urandom(70_000)},
                     str(tmp_path / "t"), ANNOUNCE)
    assert _check(aria2_provider(), seed_snapshot(t.path, str(dl)), str(dl / "song.mp3")) == "ok"


def test_local_torrent_with_a_deleted_file_is_refused_and_nothing_is_left(tmp_path):
    dl = tmp_path / "dl"
    t = make_torrent(str(dl), "Album", {"a.flac": os.urandom(40_000), "b.flac": os.urandom(50_000)},
                     str(tmp_path / "t"), ANNOUNCE)
    os.remove(dl / "Album" / "b.flac")
    assert _check(aria2_provider(), seed_snapshot(t.path, str(dl)), str(dl / "Album")) == "changed"
    assert sorted(os.listdir(dl / "Album")) == ["a.flac"]
    assert sorted(os.listdir(dl)) == ["Album"]              # без Album.aria2


# ── Проверка перед раздачей (шаг 12.1) ────────────────────────────────────────

def test_magnet_record_with_intact_content_is_checked_from_fetched_metadata(tmp_path):
    """R87: у magnet без метаданных aria2c с --hash-check-only сразу отвечал
    ERR. Метаданные берутся у пира, .torrent сохраняется в torrents/ — второй
    раз пир не нужен, раздача стартует с него."""
    dl, seed_dir, torrents = tmp_path / "dl", tmp_path / "seed", tmp_path / "torrents"
    with Swarm() as swarm:
        t = make_torrent(str(seed_dir), "clip.bin", {"clip.bin": os.urandom(200_000)},
                         str(tmp_path / "t"), swarm.announce)
        swarm.seed(t, str(seed_dir))
        dl.mkdir()
        shutil.copy(seed_dir / "clip.bin", dl / "clip.bin")
        magnet = f"magnet:?xt=urn:btih:{t.btih}&tr={swarm.announce}"
        provider = aria2_provider(torrents_dir=str(torrents))
        check = asyncio.run(provider.check_seed_content(
            seed_snapshot(magnet, str(dl)), str(dl / "clip.bin"), t.btih))
    assert check.verdict == "ok"
    assert check.torrent == str(torrents / f"{t.btih}.torrent") and os.path.isfile(check.torrent)
    # Без пиров — из torrents/:
    again = asyncio.run(provider.check_seed_content(
        seed_snapshot(magnet, str(dl)), str(dl / "clip.bin"), t.btih))
    assert again.verdict == "ok"
    assert sorted(os.listdir(dl)) == ["clip.bin"]


def test_magnet_record_without_peers_or_saved_metadata_is_unchecked(tmp_path):
    dl = tmp_path / "dl"
    t = make_torrent(str(dl), "clip.bin", {"clip.bin": os.urandom(50_000)},
                     str(tmp_path / "t"), ANNOUNCE)
    provider = aria2_provider(torrents_dir=str(tmp_path / "torrents"))
    provider.SEED_CHECK_METADATA_TIMEOUT = 3
    magnet = f"magnet:?xt=urn:btih:{t.btih}&tr={ANNOUNCE}"
    assert _check(provider, seed_snapshot(magnet, str(dl)), str(dl / "clip.bin"),
                  t.btih) == "unchecked"


def test_data_appended_to_a_file_is_refused_and_left_untouched(tmp_path):
    """R88: дописанный тег (ID3v1) — отказ, и файл не обрезан."""
    dl = tmp_path / "dl"
    t = make_torrent(str(dl), "song.mp3", {"song.mp3": os.urandom(70_000)},
                     str(tmp_path / "t"), ANNOUNCE)
    song = dl / "song.mp3"
    with open(song, "ab") as f:
        f.write(b"TAG" + b"x" * 125)
    before = _digest(song)
    assert _check(aria2_provider(), seed_snapshot(t.path, str(dl)), str(song)) == "changed"
    assert _digest(song) == before and song.stat().st_size == 70_128


def test_missing_empty_file_does_not_block_seeding(tmp_path):
    """Файл нулевой длины aria2c воссоздаёт сам и отвечает «OK»."""
    dl = tmp_path / "dl"
    t = make_torrent(str(dl), "Pack", {"a.bin": os.urandom(30_000), "empty.txt": b""},
                     str(tmp_path / "t"), ANNOUNCE)
    os.remove(dl / "Pack" / "empty.txt")
    assert _check(aria2_provider(), seed_snapshot(t.path, str(dl)), str(dl / "Pack")) == "ok"


def test_names_aria2_escapes_on_disk_are_found(tmp_path):
    """`:` и `?` в имени aria2 пишет как %3A и %3F — сверка размеров идёт по
    его путям (aria2c -S), а не по имени из торрента."""
    dl = tmp_path / "dl"
    t = make_torrent(str(dl), "Na:me?.bin", {"Na:me?.bin": os.urandom(40_000)},
                     str(tmp_path / "t"), ANNOUNCE, disk_name="Na%3Ame%3F.bin")
    root = dl / "Na%3Ame%3F.bin"
    assert _check(aria2_provider(), seed_snapshot(t.path, str(dl)), str(root)) == "ok"


def test_torrent_of_other_content_is_not_used(tmp_path):
    """Локальный .torrent заменили другим: его infohash не совпадает с
    записью — проверять по нему нельзя."""
    dl = tmp_path / "dl"
    t = make_torrent(str(dl), "a.bin", {"a.bin": os.urandom(20_000)},
                     str(tmp_path / "t"), ANNOUNCE)
    provider = aria2_provider(torrents_dir=str(tmp_path / "torrents"))
    provider.SEED_CHECK_METADATA_TIMEOUT = 3
    assert _check(provider, seed_snapshot(t.path, str(dl)), str(dl / "a.bin"),
                  "0" * 40) == "unchecked"


def test_magnet_download_keeps_its_metadata_out_of_the_result(tmp_path):
    """--bt-save-metadata кладёт <btih>.torrent рядом с контентом в .part —
    в итог он не попадает, а сохраняется в torrents/."""
    seed_dir, dl, torrents = tmp_path / "seed", tmp_path / "dl", tmp_path / "torrents"
    with Swarm() as swarm:
        t = make_torrent(str(seed_dir), "clip.bin", {"clip.bin": os.urandom(100_000)},
                         str(tmp_path / "t"), swarm.announce)
        swarm.seed(t, str(seed_dir))
        provider = aria2_provider(torrents_dir=str(torrents))
        snap = seed_snapshot(f"magnet:?xt=urn:btih:{t.btih}&tr={swarm.announce}", str(dl))
        snap = dataclasses.replace(snap, seed=False)
        job = provider.build_command(provider.resolve_exe(), snap)
        codes = []
        # Как DownloadManager: каждая строка — в observe_line (итог по отчёту aria2c).
        asyncio.run(provider.run(job, lambda line: provider.observe_line(job, line),
                                 codes.append))
    assert codes == [0] and job.results          # «Download Results» разобран
    assert sorted(os.listdir(dl)) == ["clip.bin"]
    assert os.path.isfile(torrents / f"{t.btih}.torrent")


def test_http_file_whose_name_ends_with_a_dot_reaches_the_download_folder(tmp_path):
    """R128 (план 6, шаг 14.2): aria2c сообщает путь «report.», Windows
    создаёт «report» — файл переносится из .part, итог — он."""
    import http.server
    import threading

    body = os.urandom(5000)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", 'attachment; filename="report."')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        dl = tmp_path / "dl"
        provider = aria2_provider(torrents_dir=str(tmp_path / "torrents"))
        snap = seed_snapshot(f"http://127.0.0.1:{server.server_port}/get", str(dl))
        snap = dataclasses.replace(snap, seed=False)
        job = provider.build_command(provider.resolve_exe(), snap)
        codes = []
        asyncio.run(provider.run(job, lambda line: provider.observe_line(job, line),
                                 codes.append))
    finally:
        server.shutdown()
        server.server_close()
    assert codes == [0] and job.results
    assert sorted(os.listdir(dl)) == ["report"]
    assert job.final_path == str(dl / "report")
    with open(dl / "report", "rb") as f:
        assert f.read() == body
