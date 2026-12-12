"""Настоящий aria2c для тестов интеграции (план 5, раздел 2).

Путь к aria2c — переменная SAVEMEDIA_TEST_ARIA2C; без неё тесты пропускаются
(в CI aria2c нет). Всё офлайн: торрент, трекер и сидер — на 127.0.0.1, без
DHT/LPD/PEX, своим портам — свободные из ОС.
"""

from __future__ import annotations

import dataclasses
import hashlib
import http.server
import os
import socket
import subprocess
import threading
from types import SimpleNamespace

import pytest

ARIA2 = os.environ.get("SAVEMEDIA_TEST_ARIA2C", "")
needs_aria2 = pytest.mark.skipif(not (ARIA2 and os.path.isfile(ARIA2)),
                                 reason="SAVEMEDIA_TEST_ARIA2C не задан")

OFFLINE = ["--interface=127.0.0.1", "--disable-ipv6=true", "--enable-dht=false",
           "--enable-dht6=false", "--bt-enable-lpd=false", "--enable-peer-exchange=false"]


def bencode(x) -> bytes:
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode("utf-8")
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    items = sorted(((k.encode("utf-8") if isinstance(k, str) else k), v) for k, v in x.items())
    return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclasses.dataclass
class Torrent:
    path: str        # файл .torrent
    btih: str        # infohash (hex, строчные)
    name: str        # имя корня (файл или папка)
    announce: str


def make_torrent(content_dir: str, name: str, files: dict[str, bytes], torrent_dir: str,
                 announce: str, piece_length: int = 16384, disk_name: str = "") -> Torrent:
    """Записать контент в content_dir и .torrent для него. files: {относительный
    путь: данные}; один файл без «/» с тем же именем, что name, — однофайловый.
    disk_name — имя корня на диске, если aria2 его экранирует (`:` → %3A)."""
    single = list(files) == [name]
    blob = b""
    entries = []
    for rel, data in files.items():
        root = disk_name or name
        full = os.path.join(content_dir, root if single else os.path.join(root, rel))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)
        blob += data
        entries.append({"length": len(data), "path": rel.split("/")})
    pieces = b"".join(hashlib.sha1(blob[i:i + piece_length]).digest()
                      for i in range(0, len(blob), piece_length))
    info = {"name": name, "piece length": piece_length, "pieces": pieces}
    if single:
        info["length"] = len(blob)
    else:
        info["files"] = entries
    path = os.path.join(torrent_dir, f"{hashlib.sha1(name.encode()).hexdigest()[:8]}.torrent")
    os.makedirs(torrent_dir, exist_ok=True)
    with open(path, "wb") as f:
        f.write(bencode({"announce": announce, "info": info}))
    return Torrent(path, hashlib.sha1(bencode(info)).hexdigest(), name, announce)


class Swarm:
    """Трекер (HTTP) и сидер (aria2c) на 127.0.0.1 — для magnet и докачки."""

    def __init__(self) -> None:
        self.tracker_port = free_port()
        self.seed_port = free_port()
        self.announce = f"http://127.0.0.1:{self.tracker_port}/announce"
        self._server = None
        self._seeder = None
        self._seeder_announced = threading.Event()

    def __enter__(self) -> "Swarm":
        peer = socket.inet_aton("127.0.0.1") + self.seed_port.to_bytes(2, "big")
        seed_port, announced = self.seed_port, self._seeder_announced

        class Tracker(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                # Анонс сидера (его порт) — он проверил хеши и готов раздавать.
                if f"port={seed_port}" in self.path:
                    announced.set()
                body = bencode({"interval": 5, "peers": peer})
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", self.tracker_port), Tracker)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def seed(self, torrent: Torrent, content_dir: str) -> None:
        self._seeder = subprocess.Popen(
            [ARIA2, "--no-conf=true", *OFFLINE, f"--listen-port={self.seed_port}",
             "--seed-ratio=0.0", "--check-integrity=true", "--summary-interval=0",
             "-d", content_dir, torrent.path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Ждать анонса трекеру (проверка хешей, старт), а не фиксированную паузу.
        if not self._seeder_announced.wait(30):
            raise RuntimeError("сидер aria2c не анонсировался трекеру за 30 с")

    def __exit__(self, *exc) -> None:
        if self._seeder is not None:
            self._seeder.terminate()
            self._seeder.wait(10)
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


def aria2_provider(paths=None, torrents_dir: str = ""):
    """Aria2cProvider, запускающий настоящий aria2c; torrents_dir — папка
    сохранённых .torrent (как AppPaths.torrents_dir)."""
    from managers.providers import Aria2cProvider
    resolver = SimpleNamespace(resolve=lambda name: SimpleNamespace(path=ARIA2),
                               process_env=lambda: dict(os.environ))
    provider = Aria2cProvider(paths or SimpleNamespace(tools_dir="", app_dir="",
                                                        torrents_dir=torrents_dir), resolver)
    provider.resolve_exe = lambda: ARIA2
    return provider


def seed_snapshot(url: str, download_path: str, listen_port: int | None = None):
    """Снимок раздачи с дефолтными флагами плюс офлайн-флаги."""
    from managers.providers import Aria2Options
    from managers.snapshot import DownloadSnapshot
    from state import AppState
    base = DownloadSnapshot.from_state(AppState(), url, Aria2Options)
    extra = [*OFFLINE, f"--listen-port={listen_port or free_port()}"]
    options = dataclasses.replace(
        base.options,
        aria2_seed_args=f"{base.options.aria2_seed_args} {' '.join(extra)}",
        aria2_args=f"{base.options.aria2_args} {' '.join(extra)}")
    return dataclasses.replace(base, download_path=download_path, seed=True, options=options)
