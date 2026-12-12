"""Проверка перед раздачей на настоящем aria2c (план 5, шаги 12.0 и 12.1).

Запуск: SAVEMEDIA_TEST_ARIA2C=<путь к aria2c.exe> pytest tests/test_seed_check_real.py
"""

import asyncio
import os

from tests.aria2_real import (
    aria2_provider, make_torrent, needs_aria2, seed_snapshot,
)

pytestmark = needs_aria2

ANNOUNCE = "http://127.0.0.1:9/announce"     # недоступный трекер: сеть не нужна


def _check(provider, snapshot, content_root):
    return asyncio.run(provider.check_seed_content(snapshot, content_root))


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
