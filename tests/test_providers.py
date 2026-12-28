"""Тесты провайдеров: парсинг прогресса, сборка команд, реестр, торрент-утилиты."""

import asyncio
import dataclasses
import hashlib
import os
import sys
from types import SimpleNamespace

import pytest

import managers.providers as providers_module
from managers.providers import (
    DEFAULT_PROVIDER_CLASSES, Attempt, DownloadProvider,
    ProviderRegistry, YtDlpProvider, Aria2cProvider, Aria2Options,
    content_hash, torrent_name, torrent_infohash, _bdecode, _decode_cli_output,
)
from managers.snapshot import DownloadSnapshot
from managers.tool_resolver import ToolLocation, ToolOrigin
from state import AppState
from tests.fakes import FakeProvider


@pytest.fixture
def paths():
    return SimpleNamespace(tools_dir="C:/tools", app_dir="C:/app")


_REGISTRY = ProviderRegistry(None)
_COMMON = {f.name for f in dataclasses.fields(DownloadSnapshot)}


def snap(url: str, **overrides) -> DownloadSnapshot:
    """Снимок дефолтных настроек для провайдера, которому auto отдаст url;
    overrides — и общие поля, и опции провайдера."""
    options_cls = _REGISTRY.get(_REGISTRY.resolve_for_url(url)).Options
    base = DownloadSnapshot.from_state(AppState(), url, options_cls)
    common = {k: v for k, v in overrides.items() if k in _COMMON}
    options = {k: v for k, v in overrides.items() if k not in _COMMON}
    return dataclasses.replace(base, options=dataclasses.replace(base.options, **options),
                               **common)


# ── Реестр ────────────────────────────────────────────────────────────────────

def test_registry_keys_match_source_names(paths):
    registry = ProviderRegistry(paths)
    assert registry.keys == ("yt-dlp", "aria2c")
    assert registry.default == "yt-dlp"
    for key in registry.keys:
        assert registry.get(key).SOURCE_NAME == key
    assert registry.get("unknown") is YtDlpProvider        # запись старой версии
    a, b = registry.create("aria2c"), registry.create("aria2c")
    assert a is not b                       # один экземпляр = одна загрузка


@pytest.mark.parametrize("url,expected", [
    ("magnet:?xt=urn:btih:abc",        "aria2c"),
    ("https://ex.com/file.iso",        "aria2c"),
    ("https://ex.com/file.zip?sig=1",  "aria2c"),   # query отбрасывается
    ("C:/dir/file.torrent",            "aria2c"),
    ("https://youtube.com/watch?v=1",  "yt-dlp"),
    ("https://ex.com/page",            "yt-dlp"),
])
def test_resolve_provider_for_url(url, expected):
    assert _REGISTRY.resolve_for_url(url) == expected


# ── yt-dlp ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("line,expected", [
    ("[download]  37.5% of 10MiB at 2MiB/s",  0.375),
    ("[download] 100.0% of ~5MiB",            1.0),
    ("[Merger] Merging formats",              None),
    ("random text 50%",                       None),   # без [download]
    (r"[download] Destination: C:\dl\Top 10% tricks.mp4", None),        # % в имени файла
    (r"[download] C:\dl\100% legit.mp4 has already been downloaded", None),
    ("[download]  12.5% of ~ 100.00MiB at 1MiB/s ETA 01:00 (frag 3/30)", 0.125),
])
def test_ytdlp_parse_progress(line, expected):
    assert YtDlpProvider.parse_progress(None, line) == expected


def test_ytdlp_format_status_gives_parts_or_the_raw_line():
    """Части сводки yt-dlp — для перевода карточкой (R141); нераспознанная
    строка — как есть, без тега [download]."""
    from events import ProgressDetail
    assert YtDlpProvider.format_status("[download]  37.5% of 10MiB") == ProgressDetail(
        total="10MiB")
    assert YtDlpProvider.format_status(
        "[download]  37.5% of ~  1.23GiB at  2.00MiB/s ETA 01:02:03") == ProgressDetail(
        total="~1.23GiB", speed="2.00MiB", eta=3723)
    assert YtDlpProvider.format_status("[download] Unknown % at x") == ProgressDetail(
        raw="Unknown % at x")


def test_ytdlp_recognizes_youtube_authentication_failure(paths):
    output = (
        "ERROR: [youtube] x: Sign in to confirm you’re not a bot. "
        "Use --cookies-from-browser or --cookies for the authentication."
    )
    assert YtDlpProvider(paths).failure_reason(output) == "youtube_auth_required"


def test_ytdlp_recognizes_mojibake_authentication_failure(paths):
    output = "ERROR: Sign in to confirm you�re not a bot"
    assert YtDlpProvider(paths).failure_reason(output) == "youtube_auth_required"


def test_cli_output_falls_back_from_utf8_to_windows_codepage():
    assert _decode_cli_output(b"you\x92re") == "you’re"


def test_ytdlp_build_command_basic(paths):
    p = YtDlpProvider(paths)
    s = snap("https://youtu.be/x")
    cmd = p.build_command("yt-dlp.exe", s).argv
    assert cmd[0] == "yt-dlp.exe"
    assert cmd[-1] == "https://youtu.be/x"
    assert "--newline" in cmd
    assert "--no-playlist" in cmd           # плейлист выключен по умолчанию
    assert "--proxy" not in cmd             # прокси выключен


def test_ytdlp_build_command_proxy_cookies_audio(paths):
    p = YtDlpProvider(paths)
    s = snap("https://youtu.be/x",
             proxy_enabled=True, proxy_address="socks5://127.0.0.1:1080",
             cookies_enabled=True, cookies_browser="firefox",
             audio_only=True)
    cmd = p.build_command("yt-dlp.exe", s).argv
    assert ["--proxy", "socks5://127.0.0.1:1080"] == cmd[3:5]   # после --encoding utf-8
    assert "--cookies-from-browser" in cmd and "firefox" in cmd
    assert "-x" in cmd                       # audio_flags вместо extra_args
    assert "bestvideo+bestaudio/best" not in cmd


def test_ytdlp_quality_preset_appended_after_extra_args(paths):
    """Пресет качества идёт ПОСЛЕ extra_args — его -f переопределяет формат."""
    p = YtDlpProvider(paths)
    s = snap("https://youtu.be/x",
             yt_dlp_args="-f bestvideo+bestaudio/best --merge-output-format mp4",
             quality_args="-f bestvideo[height<=1080]+bestaudio/best[height<=1080]")
    cmd = p.build_command("yt-dlp.exe", s).argv
    f_positions = [i for i, a in enumerate(cmd) if a == "-f"]
    assert len(f_positions) == 2
    assert cmd[f_positions[-1] + 1].startswith("bestvideo[height<=1080]")  # последний -f — пресет
    assert "--merge-output-format" in cmd                                  # extra_args действуют


def test_ytdlp_best_preserves_custom_format(paths):
    """Пресет "best" (пустые args) не перебивает пользовательский -f из extra_args."""
    p = YtDlpProvider(paths)
    s = snap("https://youtu.be/x", yt_dlp_args="-f mycustom", quality_args="")
    cmd = p.build_command("yt-dlp.exe", s).argv
    assert cmd.count("-f") == 1
    assert cmd[cmd.index("-f") + 1] == "mycustom"


def test_ytdlp_default_command_has_single_format_source(paths):
    """С дефолтными настройками формат не задаётся вовсе (yt-dlp сам берёт best)."""
    p = YtDlpProvider(paths)
    cmd = p.build_command("yt-dlp.exe", snap("https://youtu.be/x")).argv
    assert "-f" not in cmd
    assert "--merge-output-format" in cmd


def test_ytdlp_field_arguments_override_the_video_container(paths):
    """Последний --merge-output-format действует: поле — после стандартного mp4;
    пустое поле mp4 не отменяет, в MP3 склеивать нечего."""
    def containers(**options):
        cmd = YtDlpProvider(paths).build_command("yt-dlp.exe", snap("https://youtu.be/x", **options)).argv
        return [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--merge-output-format"]
    assert containers(yt_dlp_args="") == ["mp4"]
    assert containers(yt_dlp_args="--merge-output-format mkv")[-1] == "mkv"
    assert containers(audio_only=True) == []


def test_ytdlp_quality_ignored_in_audio_mode(paths):
    p = YtDlpProvider(paths)
    s = snap("https://youtu.be/x", audio_only=True,
             quality_args="-f bestvideo[height<=1080]")
    cmd = p.build_command("yt-dlp.exe", s).argv
    assert not any("height<=1080" in a for a in cmd)
    assert "-x" in cmd


def test_ytdlp_subtitles_in_video_mode_only(paths):
    p = YtDlpProvider(paths)
    subs = "--embed-subs --sub-langs ru.*"
    cmd = p.build_command("yt-dlp.exe", snap("https://youtu.be/x", subtitles_args=subs)).argv
    assert "--embed-subs" in cmd and "ru.*" in cmd
    # В аудио-режиме субтитры не передаются
    cmd_audio = p.build_command(
        "yt-dlp.exe", snap("https://youtu.be/x", audio_only=True, subtitles_args=subs)).argv
    assert "--embed-subs" not in cmd_audio


def test_ytdlp_output_goes_home_and_temp_files_to_part(paths):
    """Готовый файл — в папку загрузки (-P home), временные (.part, .ytdl,
    фрагменты) — в <папка>/.part/<id> (-P temp): после отмены или сбоя
    «Загрузки» не засоряются, и ручная очистка их находит (план 3, 8.7)."""
    p = YtDlpProvider(paths)
    s = snap("https://youtu.be/x", download_path="C:/dl", clean_titles=True,
             yt_dlp_args="-P C:/elsewhere")
    cmd = p.build_command("yt-dlp.exe", s).argv
    temp = p.temp_dir_for(s)
    assert temp == os.path.join("C:/dl", ".part", temp[-16:]) and len(temp[-16:]) == 16
    assert cmd[cmd.index("-o") + 1] == "%(title)s.%(ext)s"            # относительный
    home, tmp = cmd.index("home:C:/dl"), cmd.index(f"temp:{temp}")
    assert cmd[home - 1] == cmd[tmp - 1] == "-P"
    assert cmd.index("C:/elsewhere") < home                         # наши -P — последние


def test_ytdlp_clean_temp_removes_inactive_job_dirs_only(tmp_path):
    active = tmp_path / ".part" / ("a" * 16)
    stale = tmp_path / ".part" / ("b" * 16)
    for d in (active, stale):
        d.mkdir(parents=True)
        (d / "video.mp4.part").write_bytes(b"12345")
    assert YtDlpProvider.clean_temp(str(tmp_path), {str(active)},
                                    YtDlpProvider.Options()) == (1, 5)
    assert active.exists() and not stale.exists()


def test_ytdlp_removes_its_empty_temp_dir_after_success(tmp_path, paths):
    p = YtDlpProvider(paths)
    s = snap("https://youtu.be/x", download_path=str(tmp_path))
    job = p.build_command("yt-dlp.exe", s)
    os.makedirs(job.temp_dir)
    p._remove_empty_temp(job.temp_dir)
    assert not (tmp_path / ".part").exists()


class FakeResolver:
    """resolve/system без файловой системы; managed — выбранные fallback-копии."""

    def __init__(self, managed=(), system=()):
        self._managed, self._system = set(managed), set(system)

    def resolve(self, name):
        if name in self._managed:
            return ToolLocation(f"C:/tools/{name}.exe", ToolOrigin.MANAGED)
        return self.system(name)

    def system(self, name):
        if name in self._system:
            return ToolLocation(f"C:/sys/{name}.exe", ToolOrigin.SYSTEM)
        return ToolLocation()

    def process_env(self):
        return {}


def test_ytdlp_passes_managed_fallbacks_shadowed_by_system_path(paths):
    """PATH нашёл бы устаревшие системные ffmpeg/deno — пути передаются явно."""
    resolver = FakeResolver(managed={"ffmpeg", "deno"}, system={"ffmpeg", "deno"})
    cmd = YtDlpProvider(paths, resolver).build_command("yt-dlp.exe", snap("https://youtu.be/x")).argv
    assert cmd[cmd.index("--ffmpeg-location") + 1] == "C:/tools/ffmpeg.exe"
    assert cmd[cmd.index("--js-runtimes") + 1] == "deno:C:/tools/deno.exe"


@pytest.mark.parametrize("resolver", [
    FakeResolver(system={"ffmpeg", "deno"}),    # системные актуальны
    FakeResolver(managed={"ffmpeg", "deno"}),   # системных нет — PATH найдёт tools
])
def test_ytdlp_leaves_tool_lookup_to_path_when_it_matches(paths, resolver):
    cmd = YtDlpProvider(paths, resolver).build_command("yt-dlp.exe", snap("https://youtu.be/x")).argv
    assert "--ffmpeg-location" not in cmd and "--js-runtimes" not in cmd


@pytest.mark.parametrize("audio_only", [False, True], ids=["video", "mp3"])
def test_ytdlp_may_fetch_the_youtube_challenge_solver(paths, audio_only):
    """yt-dlp из pip/uv без [default] не содержит скрипта JS-проверок YouTube:
    без него загрузка иногда падала с HTTP 403 — в любом режиме."""
    p = YtDlpProvider(paths, FakeResolver())
    s = snap("https://youtu.be/x", audio_only=audio_only)
    for argv in (p.build_command("yt-dlp.exe", s).argv, p._common_args(s)):
        assert argv[argv.index("--remote-components") + 1] == "ejs:github"


def test_ytdlp_metadata_request_uses_download_proxy_and_cookies(paths, monkeypatch):
    seen = []

    async def fake_exec(*argv, **kwargs):
        seen.append(argv)
        raise OSError("stop after argv")    # fetch_thumbnail сбой не пробрасывает

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    s = snap("https://youtu.be/x", proxy_enabled=True, proxy_address="http://proxy:3128",
             cookies_enabled=True, cookies_browser="firefox")

    result = asyncio.run(YtDlpProvider(paths, FakeResolver()).fetch_thumbnail("yt-dlp.exe", s))

    argv = seen[0]
    assert result == (b"", {})
    assert argv[argv.index("--proxy") + 1] == "http://proxy:3128"
    assert argv[argv.index("--cookies-from-browser") + 1] == "firefox"
    assert argv[-2:] == ("--", "https://youtu.be/x")     # URL не примут за опцию


def test_cancel_during_process_start_still_kills_process(paths, monkeypatch):
    """pause/cancel, пришедшие пока процесс создаётся (_proc ещё пуст), не теряются."""
    provider = YtDlpProvider(paths, FakeResolver())
    kills = []

    async def eof(_size):
        return b""

    class FakeProc:
        pid, returncode = 4242, None
        stdout = SimpleNamespace(read=eof)

        async def wait(self):
            self.returncode = 1

    async def fake_exec(*argv, **kwargs):
        provider.cancel()                   # убивать ещё нечего
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(providers_module, "request_kill_tree",
                        lambda pid: kills.append(pid) or True)

    asyncio.run(provider.run(Attempt(["yt-dlp.exe"]), lambda line: None, lambda rc: None))

    assert kills == [4242]


# ── aria2c ────────────────────────────────────────────────────────────────────

def test_aria2_parse_progress_plain(paths):
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("https://ex.com/f.zip", download_path="C:/dl"))
    assert p.parse_progress(job, "[#7d2e8c 4.5MiB/10MiB(45%) CN:5 DL:2.3MiB ETA:2s]") == 0.45
    assert p.parse_progress(job, "[#7d2e8c SEED(0.0) CN:2]") is None       # сидинг
    assert p.parse_progress(job, "plain notice line") is None              # не сводка


@pytest.fixture
def fixed_gid(monkeypatch):
    """GID первой фазы, который build_command передаёт aria2c (--gid)."""
    monkeypatch.setattr(providers_module, "_new_gid", lambda: "aaaa11" + "0" * 10)


@pytest.mark.parametrize("url", ["magnet:?xt=urn:btih:abc", "https://h/x.torrent",
                                 "https://h/x.metalink"])
def test_aria2_first_phase_progress_is_hidden_by_its_gid(paths, fixed_gid, url):
    """Двухфазные загрузки (метаданные magnet, скачивание .torrent/.metalink по
    ссылке): первая фаза узнаётся по GID, который мы задали (--gid), а не по
    порядку появления (план 4, шаг 11.1)."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap(url, download_path="C:/dl"))
    assert "--gid=aaaa110000000000" in job.argv
    assert p.parse_progress(job, "[#aaaa11 15KiB/15KiB(100%)]") is None
    assert p.parse_progress(job, "[#bbbb22 1MiB/10MiB(10%)]") == 0.10


def test_aria2_magnet_progress_shows_even_when_metadata_readouts_have_no_percent(
        paths, fixed_gid):
    """Типичный вывод aria2: фаза метаданных — «0B/0B» без процента, потом
    контент. Раньше GID метаданных не учитывался, контент считался «первой
    фазой», и прогресс не показывался до конца (R52)."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("magnet:?xt=urn:btih:abc", download_path="C:/dl"))
    lines = ["[#aaaa11 0B/0B CN:1 DL:0B]", "[#aaaa11 0B/0B CN:3 DL:0B]",
             "[#d4e5f6 12MiB/700MiB(1%) CN:5 DL:2MiB]", "[#d4e5f6 350MiB/700MiB(50%) CN:9 DL:3MiB]"]
    assert [p.parse_progress(job, line) for line in lines] == [None, None, 0.01, 0.5]


def test_aria2_remote_torrent_progress_shows_when_its_first_phase_was_not_seen(
        paths, fixed_gid):
    """.torrent по ссылке скачивается быстрее секунды — его сводки может не
    быть: первая же сводка контента показывает прогресс."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("https://h/x.torrent", download_path="C:/dl"))
    assert p.parse_progress(job, "[#c0ffee 1MiB/10MiB(10%)]") == 0.10


def test_aria2_single_phase_downloads_get_no_gid(paths):
    p = Aria2cProvider(paths)
    for url in ("https://ex.com/f.zip", "C:/films/movie.torrent"):
        assert not any(a.startswith("--gid") for a in
                       p.build_command("aria2c.exe", snap(url, download_path="C:/dl")).argv)


def test_aria2_build_command_uses_part_dir(paths):
    p = Aria2cProvider(paths)
    url = "https://ex.com/f.zip"
    s = snap(url, download_path="C:/dl")
    cmd = p.build_command("aria2c.exe", s).argv
    part_id = hashlib.sha256(url.encode()).hexdigest()[:16]
    assert p.temp_dir_for(s) == os.path.join("C:/dl", ".part", part_id)
    assert f"--dir={p.temp_dir_for(s)}" in cmd


@pytest.mark.parametrize("url,expected", [
    ("magnet:?xt=urn:btih:abc",      True),    # хеши кусков есть в метаданных
    ("C:/dir/file.torrent",          True),
    ("C:/dir/file.metalink",         True),
    ("https://ex.com/f.zip",         False),   # у http контрольных сумм нет
])
def test_aria2_check_integrity_only_for_hashed_content(paths, url, expected):
    """Брошенная торрент-загрузка без .aria2 сверяется по хешам, а не качается
    заново; http-ссылкам флаг не добавляется (он там не имеет эффекта)."""
    p = Aria2cProvider(paths)
    cmd = p.build_command("aria2c.exe", snap(url, download_path="C:/dl")).argv
    assert ("--check-integrity=true" in cmd) is expected


def test_aria2_seed_mode_no_part_dir(paths):
    p = Aria2cProvider(paths)
    s = snap("magnet:?xt=urn:btih:abc", download_path="C:/dl", seed=True)
    cmd = p.build_command("aria2c.exe", s).argv
    assert p.temp_dir_for(s) == ""                  # раздача идёт из самой папки
    assert "--dir=C:/dl" in cmd
    assert any("--check-integrity=true" in a for a in cmd)


def test_aria2_format_status():
    from events import ProgressDetail
    line = "[#7d2e8c 166MiB/378MiB(44%) CN:5 DL:2.3MiB ETA:2h3m4s]"
    assert Aria2cProvider.format_status(line) == ProgressDetail(
        done="166MiB", total="378MiB", speed="2.3MiB", eta=7384)
    assert Aria2cProvider.format_status("[#7d2e8c 0B/0B CN:1 DL:0B]").eta is None


@pytest.mark.parametrize("url,valid", [
    ("https://ex.com/f.zip", True),
    ("magnet:?xt=urn:btih:a", True),
    ("C:/dir/file.torrent",   True),
    ("not-a-url",             False),
])
def test_aria2_is_valid_url(url, valid):
    assert Aria2cProvider.is_valid_url(url) is valid


# ── Финальный путь файла ──────────────────────────────────────────────────────

def test_ytdlp_observe_line_tracks_final_path(paths):
    p = YtDlpProvider(paths)
    job = Attempt([])
    p.observe_line(job, r"[download] Destination: C:\dl\video.f137.mp4")
    p.observe_line(job, "[download]  45.0% of 10MiB")              # прогресс не путает
    p.observe_line(job, r'[Merger] Merging formats into "C:\dl\video.mp4"')
    assert job.final_path == r"C:\dl\video.mp4"               # последняя фаза побеждает


def test_ytdlp_merged_video_keeps_final_path_but_playlist_has_none(paths):
    """Склейка bv+ba печатает ДВЕ строки Destination — путь при этом один.
    У плейлиста файлов много — «итогового пути» нет (контракт final_path)."""
    single = YtDlpProvider(paths, FakeResolver())
    job = single.build_command("yt-dlp.exe", snap("https://youtu.be/x"))
    for line in (r"[download] Destination: C:\dl\v.f137.mp4",
                 r"[download] Destination: C:\dl\v.f140.m4a",
                 r'[Merger] Merging formats into "C:\dl\v.mp4"'):
        single.observe_line(job, line)
    assert job.final_path == r"C:\dl\v.mp4"

    playlist = YtDlpProvider(paths, FakeResolver())
    job = playlist.build_command("yt-dlp.exe", snap(
        "https://www.youtube.com/playlist?list=PL1", playlist_enabled=True))
    playlist.observe_line(job, r"[download] Destination: C:\dl\PL\02 - b.mp4")
    assert job.final_path == ""


def test_ytdlp_output_is_utf8_for_download_and_metadata(paths):
    """Без --encoding utf-8 yt-dlp пишет в pipe в cp1251 и теряет эмодзи/｜ из путей."""
    p = YtDlpProvider(paths, FakeResolver())
    cmd = p.build_command("yt-dlp.exe", snap("https://youtu.be/x")).argv
    assert cmd[1:3] == ["--encoding", "utf-8"]
    assert p._common_args(snap("https://youtu.be/x"))[:2] == \
        ["--encoding", "utf-8"]


def test_ytdlp_observe_line_audio_and_existing(paths):
    p, job, job2 = YtDlpProvider(paths), Attempt([]), Attempt([])
    p.observe_line(job, r"[ExtractAudio] Destination: C:\dl\song.mp3")
    assert job.final_path == r"C:\dl\song.mp3"
    p.observe_line(job2, r"[download] C:\dl\old.mp4 has already been downloaded")
    assert job2.final_path == r"C:\dl\old.mp4"


def test_aria2_move_to_final_sets_path(paths, tmp_path):
    p = Aria2cProvider(paths)
    part  = tmp_path / "part"; part.mkdir()
    final = tmp_path / "dl";   final.mkdir()
    (part / "movie.mkv").write_bytes(b"data")
    (part / "movie.mkv.aria2").write_bytes(b"ctrl")           # контрольный пропускается
    job = Attempt([], temp_dir=str(part), final_dir=str(final))
    p._move_to_final(job)
    assert job.final_path == str(final / "movie.mkv")
    assert (final / "movie.mkv").exists()
    assert not (final / "movie.mkv.aria2").exists()


def test_aria2_move_multiple_files_points_to_dir(paths, tmp_path):
    p = Aria2cProvider(paths)
    part  = tmp_path / "part"; part.mkdir()
    final = tmp_path / "dl";   final.mkdir()
    (part / "a.bin").write_bytes(b"1")
    (part / "b.bin").write_bytes(b"2")
    job = Attempt([], temp_dir=str(part), final_dir=str(final))
    p._move_to_final(job)
    assert job.final_path == str(final)                       # несколько → папка


@pytest.mark.parametrize("name,container", [
    ("Shared", "Shared (1)"),         # торрент с корневой папкой
    ("movie.mkv", "movie (1)"),       # однофайловый торрент
])
def test_aria2_name_conflict_keeps_user_data_and_seedable_layout(
    paths, tmp_path, name, container,
):
    """Занятое имя: чужие данные целы, результат — в «name (1)/» под исходным именем,
    и раздача (aria2 ищет контент по имени из торрента) смотрит именно туда."""
    part, final = tmp_path / "part", tmp_path / "dl"
    rel = name if "." in name else f"{name}/file.bin"
    for root, payload in ((final, b"user"), (part, b"torrent")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(payload)
    job = Attempt([], temp_dir=str(part), final_dir=str(final))

    Aria2cProvider._move_to_final(job)

    assert (final / rel).read_bytes() == b"user"
    assert (final / container / rel).read_bytes() == b"torrent"
    assert job.final_path == str(final / container / name)
    assert Aria2cProvider.seed_dir(str(final), job.final_path) == str(final / container)


def test_aria2_seed_dir_without_conflict_is_download_dir(tmp_path):
    final = str(tmp_path / "dl")
    assert Aria2cProvider.seed_dir(final, os.path.join(final, "movie.mkv")) == final
    assert Aria2cProvider.seed_dir(final, "") == final          # старые записи без file_path


@pytest.mark.parametrize("escape", ["..", "absolute"])
def test_aria2_clean_temp_never_leaves_download_dir(tmp_path, escape):
    """Имя служебной папки из конфига не уводит удаление за пределы <download>."""
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    sibling = tmp_path / "0123456789abcdef"     # имя как у задания, но вне папки
    sibling.mkdir()
    part_dirname = ".." if escape == ".." else str(tmp_path)

    assert Aria2cProvider.clean_temp(str(downloads), set(), Aria2Options(aria2_part_dirname=part_dirname)) == (0, 0)
    assert downloads.exists() and sibling.exists()


def test_aria2_clean_temp_removes_only_inactive_job_dirs(tmp_path):
    part = tmp_path / ".part"
    job, active, foreign = part / "0123456789abcdef", part / "fedcba9876543210", part / "notes"
    for folder in (job, active, foreign):
        folder.mkdir(parents=True)
    (job / "chunk.bin").write_bytes(b"12345")

    assert Aria2cProvider.clean_temp(str(tmp_path), {str(active)}, Aria2Options()) == (1, 5)
    assert not job.exists() and active.exists() and foreign.exists()


# ── Торрент-утилиты ───────────────────────────────────────────────────────────

def test_bdecode_roundtrip():
    data = b"d4:infod4:name3:foo6:lengthi42ee4:listl1:a1:bee"
    decoded, _ = _bdecode(data)
    assert decoded[b"info"][b"name"] == b"foo"
    assert decoded[b"info"][b"length"] == 42
    assert decoded[b"list"] == [b"a", b"b"]


def test_torrent_name_and_infohash(tmp_path):
    info = b"d4:name8:My Moviee"
    torrent = b"d4:info" + info + b"e"
    path = tmp_path / "x.torrent"
    path.write_bytes(torrent)
    assert torrent_name(str(path)) == "My Movie"
    assert torrent_infohash(str(path)) == hashlib.sha1(info).hexdigest()


def test_content_hash_dispatch(tmp_path):
    assert content_hash("magnet:?xt=urn:btih:DEAD") == "dead"
    assert content_hash("https://ex.com/page") == ""
    info = b"d4:name1:xe"
    path = tmp_path / "y.torrent"
    path.write_bytes(b"d4:info" + info + b"e")
    # btih локального .torrent совпадает с алгоритмом infohash
    assert content_hash(str(path)) == hashlib.sha1(info).hexdigest()


def test_queued_aria2_download_temp_dir_is_known_before_start(paths):
    """Очистка временных папок не трогает .part задачи, ждущей слота: папка
    известна по снимку ещё до build_command (раньше — только после него)."""
    p = Aria2cProvider(paths)
    s = snap("https://ex.com/big.iso", download_path="C:/dl")
    assert p.temp_dir_for(s) == Aria2cProvider.part_dir_for(s) != ""


def test_cancel_falls_back_to_terminate_when_kill_tree_cannot_start(paths, monkeypatch):
    provider = YtDlpProvider(paths, FakeResolver())
    terminated = []
    provider._proc = SimpleNamespace(pid=77, returncode=None,
                                     terminate=lambda: terminated.append(77))
    monkeypatch.setattr(providers_module, "request_kill_tree", lambda pid: False)
    provider.cancel()
    assert terminated == [77]


# ── Контракт: любой провайдер работает с ядром через базовый класс ────────────

@pytest.mark.parametrize("cls", [*DEFAULT_PROVIDER_CLASSES, FakeProvider],
                         ids=lambda c: c.__name__)
def test_provider_contract(cls, paths, tmp_path):
    assert issubclass(cls, DownloadProvider) and cls.SOURCE_NAME
    # Опции: все поля с дефолтами — старые/частичные записи истории читаются.
    assert dataclasses.is_dataclass(cls.Options)
    assert cls.Options.from_params({"unknown": 1}) == cls.Options()
    provider = cls(paths, FakeResolver())
    url = "https://ex.com/f.zip"
    snapshot = DownloadSnapshot.from_state(AppState(), url, cls.Options)
    job = provider.build_command("tool.exe", snapshot)
    assert isinstance(job, Attempt) and isinstance(job.argv, list)
    # Снимок чужого провайдера — дефолтные опции, а не AttributeError.
    assert isinstance(provider.build_command("tool.exe", DownloadSnapshot(url)).argv, list)
    assert provider.parse_progress(job, "not a progress line") is None
    provider.observe_line(job, "not a path line")
    from events import ProgressDetail
    assert isinstance(provider.format_status("line"), ProgressDetail)
    assert isinstance(provider.temp_dir_for(snapshot), str)
    assert job.final_path == ""
    assert isinstance(provider.failure_reason("output"), str)
    assert cls.supports_proxy(None) is True
    assert cls.display_name(url)
    assert cls.seed_dir("C:/dl", "") == "C:/dl"
    assert cls.clean_temp(str(tmp_path), set(), cls.Options()) == (0, 0)


# ── Ссылка не может быть опцией (план 2, шаг 4.2) ─────────────────────────────

OPTION_LIKE = ["--conf-path=\\\\host@SSL\\x\\a.torrent", "-x.torrent",
               "--exec calc", "  --config-locations=evil.conf"]


@pytest.mark.parametrize("cls", DEFAULT_PROVIDER_CLASSES, ids=lambda c: c.__name__)
@pytest.mark.parametrize("value", OPTION_LIKE)
def test_option_like_value_is_not_a_valid_url(cls, value):
    assert not cls.is_valid_url(value)
    assert not cls.is_link(value)


def test_clipboard_extraction_drops_option_like_lines():
    text = "\n".join([*OPTION_LIKE, "magnet:?xt=urn:btih:abc", "https://youtu.be/x"])
    assert ProviderRegistry(None).extract_urls(text) == [
        "magnet:?xt=urn:btih:abc", "https://youtu.be/x"]


@pytest.mark.parametrize("cls", DEFAULT_PROVIDER_CLASSES, ids=lambda c: c.__name__)
@pytest.mark.parametrize("value", OPTION_LIKE)
def test_option_like_url_never_reaches_argv(cls, value, paths):
    """Граница argv: запись истории со «ссылкой-опцией» (создана до проверки в
    валидаторах) при повторе и раздаче даёт сбой сборки команды — менеджер
    превращает его в видимую ошибку загрузки."""
    provider = cls(paths, FakeResolver())
    snapshot = DownloadSnapshot.from_state(AppState(), value, cls.Options)
    with pytest.raises(ValueError):
        provider.build_command("tool.exe", snapshot).argv
    with pytest.raises(ValueError):
        provider.build_command("tool.exe", dataclasses.replace(snapshot, seed=True)).argv


def test_ytdlp_download_url_follows_end_of_options(paths):
    cmd = YtDlpProvider(paths, FakeResolver()).build_command(
        "yt-dlp.exe", snap("https://youtu.be/x")).argv
    assert cmd[-2:] == ["--", "https://youtu.be/x"]


# ── Мелкие ошибки загрузок (план 2, шаг 5.2) ──────────────────────────────────

def test_metadata_request_uses_flat_playlist(paths, monkeypatch):
    """Без --flat-playlist ссылка на плейлист/канал разбиралась целиком → таймаут."""
    seen = []

    async def fake_exec(*argv, **kwargs):
        seen.append(argv)
        raise OSError("stop after argv")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    asyncio.run(YtDlpProvider(paths, FakeResolver()).fetch_thumbnail(
        "yt-dlp.exe", snap("https://www.youtube.com/playlist?list=PL1")))
    assert "--flat-playlist" in seen[0]


@pytest.mark.parametrize("status,ctype,body,expected", [
    (200, "image/jpeg", b"jpeg", b"jpeg"),
    (404, "image/jpeg", b"not found", b""),           # страница ошибки
    (200, "text/html", b"<html>", b""),               # не картинка
    (200, "image/png", "too-big", b""),               # слишком большая
    (200, "application/octet-stream", b"\xff\xd8\xff\xe0jpeg", b"\xff\xd8\xff\xe0jpeg"),  # S3
    (200, "binary/octet-stream", b"<html>", b""),     # octet-stream, но не картинка
], ids=["image", "http-404", "html", "too-big", "octet-jpeg", "octet-html"])
def test_thumbnail_is_stored_only_when_it_is_an_image(status, ctype, body, expected):
    import httpx
    from managers.providers import THUMBNAIL_MAX_BYTES, fetch_image
    if body == "too-big":
        body = b"x" * (THUMBNAIL_MAX_BYTES + 1)

    async def run():
        transport = httpx.MockTransport(
            lambda _req: httpx.Response(status, headers={"content-type": ctype}, content=body))
        async with httpx.AsyncClient(transport=transport) as client:
            return await fetch_image(client, "https://i.ytimg.com/vi/x/max.jpg")

    assert asyncio.run(run()) == expected


def test_aria2_keeps_downloaded_torrent_file_in_memory(paths):
    """http(s)-ссылка на .torrent: сам файл .torrent не остаётся рядом с результатом."""
    for seed in (False, True):
        cmd = Aria2cProvider(paths).build_command(
            "aria2c.exe", snap("https://ex.com/movie.torrent", download_path="C:/dl", seed=seed)).argv
        assert "--follow-torrent=mem" in cmd


def test_torrent_helpers_do_not_open_urls(caplog):
    caplog.set_level("WARNING")
    assert torrent_name("https://ex.com/movie.torrent") == ""
    assert torrent_infohash("https://ex.com/movie.torrent") == ""
    assert content_hash("https://ex.com/movie.torrent") == ""
    assert caplog.records == []          # раньше — три предупреждения с трассой


def test_content_key_belongs_to_the_provider():
    """Ключ контента считает провайдер (план 2, шаг 6.4): торрент — btih,
    у загрузчика страниц ключа нет."""
    from managers.providers import YtDlpProvider
    assert Aria2cProvider.content_key("magnet:?xt=urn:btih:DEAD") == "dead"
    assert YtDlpProvider.content_key("magnet:?xt=urn:btih:DEAD") == ""



def test_history_records_with_old_aria2_flags_get_current_ones():
    """Повтор и докачка записей ≤ 1.3.1: старый дефолт без --follow-torrent=mem
    заменяется текущим; свои флаги пользователя — как были."""
    from config import DEFAULT_ARIA2_ARGS, _LEGACY_ARIA2_ARGS
    from managers.providers import Aria2Options
    assert Aria2Options.from_params({"aria2_args": _LEGACY_ARIA2_ARGS}).aria2_args \
        == DEFAULT_ARIA2_ARGS
    assert Aria2Options.from_params({"aria2_args": "--my"}).aria2_args == "--my"


@pytest.mark.skipif(sys.platform != "win32", reason="правила командной строки Windows")
@pytest.mark.parametrize("raw, expected", [
    (r"--cookies C:\Users\me\c.txt -P C:\Video\Temp",
     ["--cookies", r"C:\Users\me\c.txt", "-P", r"C:\Video\Temp"]),
    (r'-P "C:\Video Temp" --embed-thumbnail', ["-P", r"C:\Video Temp", "--embed-thumbnail"]),
    (r'-o "%(title)s.%(ext)s"', ["-o", "%(title)s.%(ext)s"]),
    # \" — кавычка внутри аргумента (так разбирают командную строку yt-dlp и
    # aria2c); перед закрывающей кавычкой каталога нужно \\ (README).
    (r'-P "C:\dir\" --foo', ["-P", 'C:\\dir" --foo']),
    (r'-P "C:\dir\\" --foo', ["-P", "C:\\dir\\", "--foo"]),
    ("", []),
    ("   ", []),
], ids=["paths", "quoted-space", "template", "escaped-quote", "trailing-backslash",
        "empty", "blank"])
def test_extra_args_keep_windows_paths(raw, expected):
    """Пути Windows в доп. аргументах теряли «\\» (POSIX-разбор shlex):
    --cookies C:\\Users\\me\\c.txt превращался в C:Usersmec.txt (план 3, 8.2)."""
    from managers.providers import _split_args
    assert _split_args(raw) == expected


@pytest.mark.parametrize("thumbnails, expected", [
    ([{"url": "s", "width": 120}, {"url": "m", "width": 320}, {"url": "l", "width": 1280}], "m"),
    ([{"url": "a", "width": 168}, {"url": "b", "width": 120}], "a"),      # все меньше 192 — крупнейшее
    ([{"url": "x"}, {"url": "y"}], "y"),                                  # без размеров — последнее
    ([], "fallback"),
], ids=["smallest-enough", "all-small", "no-sizes", "empty"])
def test_history_thumbnail_is_small_but_sharp(thumbnails, expected):
    """Карточка рисует превью 96×54: 1280×720 гнало бы десятки МБ base64 на
    каждое обновление истории (план 3, шаг 8.6)."""
    from managers.providers import pick_thumbnail
    assert pick_thumbnail(thumbnails, "fallback") == expected


def test_ytdlp_and_aria2c_never_share_a_job_dir(paths):
    """Повтор упавшей в yt-dlp ссылки через aria2c не должен забрать хлам
    yt-dlp в папку загрузки (ревью фазы 8)."""
    s = snap("https://example.com/file.zip", download_path="C:/dl")
    assert YtDlpProvider(paths).temp_dir_for(s) != Aria2cProvider.part_dir_for(s)


# ── Характеризация полной попытки (план 3, шаг 9.1: до разбора состояния) ─────

def _fake_spawn(monkeypatch, output: bytes, rc: int = 0, on_spawn=None):
    """Подменить запуск процесса: вывод — одним куском, затем выход с rc."""
    chunks = [output]

    async def read(_size):
        return chunks.pop(0) if chunks else b""

    class FakeProc:
        pid, returncode = 4242, None
        stdout = SimpleNamespace(read=read)

        async def wait(self):
            self.returncode = rc

    async def spawn(argv, env=None):
        if on_spawn is not None:
            on_spawn(argv)
        return FakeProc()

    monkeypatch.setattr(providers_module, "spawn", spawn)


def _attempt(provider, snapshot, exe):
    """Попытка как у DownloadManager: команда → запуск → построчно наблюдение
    и прогресс → итоговый путь."""
    progress, codes = [], []
    job = provider.build_command(exe, snapshot)

    def on_line(line):
        provider.observe_line(job, line)
        progress.append(provider.parse_progress(job, line))

    asyncio.run(provider.run(job, on_line, codes.append))
    return progress, codes, job.final_path


def test_magnet_attempt_moves_the_result_and_hides_metadata_progress(paths, tmp_path,
                                                                      monkeypatch, fixed_gid):
    s = snap("magnet:?xt=urn:btih:abc", download_path=str(tmp_path))
    part = Aria2cProvider.part_dir_for(s)

    def write_result(_argv):
        os.makedirs(part, exist_ok=True)
        with open(os.path.join(part, "film.mkv"), "wb") as f:
            f.write(b"data")

    _fake_spawn(monkeypatch, b"[#aaaa11 15KiB/15KiB(100%)]\r[#bbbb22 1MiB/10MiB(10%)]\n"
                             b"[#bbbb22 10MiB/10MiB(100%)]\n", on_spawn=write_result)
    progress, codes, final = _attempt(Aria2cProvider(paths, FakeResolver()), s, "aria2c.exe")
    assert progress == [None, 0.10, 1.0]          # 100% метаданных magnet подавлен
    assert codes == [0]
    assert final == str(tmp_path / "film.mkv") and (tmp_path / "film.mkv").exists()
    assert not os.path.exists(os.path.dirname(part))   # .part убран


def test_aria2_attempt_resumed_twice_suppresses_metadata_each_time(paths, tmp_path,
                                                                    monkeypatch, fixed_gid):
    """Повтор попытки (пауза → продолжить) снова подавляет фазу метаданных."""
    s = snap("magnet:?xt=urn:btih:abc", download_path=str(tmp_path))
    provider = Aria2cProvider(paths, FakeResolver())
    for _ in range(2):
        _fake_spawn(monkeypatch, b"[#aaaa11 15KiB/15KiB(100%)]\n", rc=1)
        progress, codes, final = _attempt(provider, s, "aria2c.exe")
        assert progress == [None] and codes == [1] and final == ""


def test_ytdlp_attempt_takes_the_moved_file_and_drops_its_temp_dir(paths, tmp_path,
                                                                    monkeypatch):
    s = snap("https://youtu.be/x", download_path=str(tmp_path))
    provider = YtDlpProvider(paths, FakeResolver())
    temp = provider.temp_dir_for(s)
    os.makedirs(temp)
    final = tmp_path / "v.mp4"
    _fake_spawn(monkeypatch, (
        f"[download] Destination: {temp}\\v.mp4\n"
        "[download]  50.0% of 10MiB\n"
        f'[MoveFiles] Moving file "{temp}\\v.mp4" to "{final}"\n').encode())
    progress, codes, path = _attempt(provider, s, "yt-dlp.exe")
    assert progress == [None, 0.5, None] and codes == [0]
    assert path == str(final)
    assert not os.path.exists(os.path.dirname(temp))   # пустые <id> и .part убраны


@pytest.mark.parametrize("cls", DEFAULT_PROVIDER_CLASSES, ids=lambda c: c.__name__)
def test_build_command_leaves_no_attempt_state_on_the_provider(cls, paths):
    """Всё о попытке — в Attempt: экземпляр хранит только зависимости и
    процесс (план 3, шаг 9.1)."""
    provider = cls(paths, FakeResolver())
    before = set(vars(provider))
    provider.build_command("tool.exe", snap("magnet:?xt=urn:btih:abc", download_path="C:/dl"))
    assert set(vars(provider)) == before


# ── Конфиг инструментов — только из известного места (план 4, шаг 10.1) ──────

@pytest.mark.parametrize("audio_only", [False, True], ids=["video", "mp3"])
def test_ytdlp_never_reads_configs_from_the_download_folder(paths, tmp_path, monkeypatch,
                                                             audio_only):
    """yt-dlp.conf в папке загрузки (её наполняют торренты и браузер) не должен
    стать конфигом: --ignore-config во всех режимах и в запросе метаданных;
    общий конфиг пользователя — явным --config-locations."""
    appdata = tmp_path / "appdata"
    (appdata / "yt-dlp").mkdir(parents=True)
    (appdata / "yt-dlp" / "config").write_text("--no-mtime")
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "no-xdg"))
    p = YtDlpProvider(paths, FakeResolver())
    s = snap("https://youtu.be/x", download_path=str(tmp_path / "dl"), audio_only=audio_only)
    for argv in (p.build_command("yt-dlp.exe", s).argv, p._common_args(s)):
        assert "--ignore-config" in argv
        assert argv[argv.index("--config-locations") + 1] == str(appdata / "yt-dlp" / "config")


def test_ytdlp_without_a_user_config_only_ignores_configs(paths, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty"))
    monkeypatch.setattr(os.path, "expanduser", lambda path: str(tmp_path / "home"))
    argv = YtDlpProvider(paths, FakeResolver())._common_args(snap("https://youtu.be/x"))
    assert "--ignore-config" in argv and "--config-locations" not in argv


@pytest.mark.parametrize("seed", [False, True], ids=["download", "seed"])
def test_aria2c_never_reads_its_config_file(paths, seed):
    argv = Aria2cProvider(paths, FakeResolver()).build_command(
        "aria2c.exe", snap("magnet:?xt=urn:btih:abc", download_path="C:/dl", seed=seed)).argv
    assert "--no-conf=true" in argv


# ── Характеризация неизменного (план 4, шаг 11.0) ─────────────────────────────

@pytest.mark.parametrize("url", ["https://ex.com/f.zip", "C:/films/movie.torrent"],
                         ids=["http", "local-torrent"])
def test_single_phase_aria2_downloads_show_progress_from_the_first_readout(paths, url):
    """Обычная http-загрузка и локальный .torrent — одна фаза: прогресс виден
    с первой же сводки (это не должно измениться при правке фазы метаданных)."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap(url, download_path="C:/dl"))
    assert p.parse_progress(job, "[#aaaa11 1MiB/10MiB(10%) CN:1 DL:1MiB]") == 0.10
    assert p.parse_progress(job, "[#aaaa11 5MiB/10MiB(50%) CN:1 DL:1MiB]") == 0.50


# ── Повтор, очистка, перенос (план 4, шаг 11.2) ───────────────────────────────

V14_ARIA2_ARGS = ("--summary-interval=0 --console-log-level=warn "
                  "--continue=true --auto-file-renaming=false "
                  "--allow-overwrite=true --auto-save-interval=1 --seed-time=0 "
                  "--follow-torrent=mem")      # дефолт 1.4.0–1.7.1


def test_metalink_by_link_is_kept_in_memory():
    """.metalink по http(s) aria2c иначе кладёт рядом с результатом —
    «результат» становится папкой из двух элементов (R62)."""
    from config import DEFAULT_ARIA2_ARGS
    assert "--follow-metalink=mem" in DEFAULT_ARIA2_ARGS
    assert "--follow-torrent=mem" in DEFAULT_ARIA2_ARGS


@pytest.mark.parametrize("old", ["legacy-1.3", "1.4-1.7"])
def test_history_records_of_every_old_default_get_current_aria2_flags(old):
    from config import DEFAULT_ARIA2_ARGS, _LEGACY_ARIA2_ARGS
    from managers.providers import Aria2Options
    value = _LEGACY_ARIA2_ARGS if old == "legacy-1.3" else V14_ARIA2_ARGS
    assert Aria2Options.from_params({"aria2_args": value}).aria2_args == DEFAULT_ARIA2_ARGS


def test_temp_cleanup_compares_paths_case_insensitively_on_windows(tmp_path):
    """Снимок задачи хранит путь в другом регистре (старая запись, ручная
    правка) — её папка всё равно активна и не удаляется (R59)."""
    active = tmp_path / ".part" / ("a" * 16)
    active.mkdir(parents=True)
    (active / "x.part").write_bytes(b"12345")
    exclude = {str(active).upper()} if os.name == "nt" else {str(active)}
    assert Aria2cProvider.clean_temp(str(tmp_path), exclude, Aria2Options()) == (0, 0)
    assert active.exists()


def test_ytdlp_success_removes_nested_empty_temp_folders(tmp_path, paths):
    """Шаблон с подпапкой (по источнику, плейлист): yt-dlp создаёт
    <temp>/<Extractor>/ и не убирает её — после успеха в .part пусто (R57)."""
    p = YtDlpProvider(paths)
    job = p.build_command("yt-dlp.exe", snap("https://youtu.be/x", download_path=str(tmp_path),
                                            save_to_source=True))
    os.makedirs(os.path.join(job.temp_dir, "Youtube", "PL"))
    p._remove_empty_temp(job.temp_dir)
    assert not (tmp_path / ".part").exists()


# ── Цикл событий не ждёт диск и сеть (план 4, шаг 11.3) ───────────────────────

def test_aria2_moves_the_result_off_the_event_loop(paths, tmp_path, monkeypatch):
    """Перенос из .part (сетевая папка, гигабайты между дисками) — в потоке."""
    import threading
    threads = []
    monkeypatch.setattr(Aria2cProvider, "_move_to_final",
                        staticmethod(lambda job: threads.append(threading.current_thread())))
    monkeypatch.setattr(providers_module.os, "makedirs",
                        lambda *a, **k: threads.append(threading.current_thread()))
    _fake_spawn(monkeypatch, b"")
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("https://ex.com/f.zip", download_path=str(tmp_path)))
    asyncio.run(p.run(job, lambda line: None, lambda rc: None))
    assert len(threads) == 2 and threading.main_thread() not in threads


def test_metadata_survives_a_proxy_the_thumbnail_client_cannot_use(paths, monkeypatch):
    """socks4-прокси: httpx его не знает — превью нет, но метаданные (название,
    плейлист) уже получены и возвращаются (R60)."""
    async def fake_run(*args, **kwargs):
        return SimpleNamespace(ok=True, output=b'{"title": "T", "thumbnail": "https://i/x.jpg"}')

    monkeypatch.setattr(providers_module, "run_process", fake_run)
    s = snap("https://youtu.be/x", proxy_enabled=True, proxy_address="socks4://127.0.0.1:1080")
    raw, meta = asyncio.run(YtDlpProvider(paths, FakeResolver()).fetch_thumbnail("yt-dlp.exe", s))
    assert raw == b"" and meta["title"] == "T"


def test_system_programs_are_started_by_full_path(monkeypatch, tmp_path):
    """taskkill и powershell — из %SystemRoot%\\System32, не из PATH и не из
    текущей папки (R64)."""
    import subprocess
    from managers import app_updater, notifiers
    from managers.infra import process
    root = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **k: started.append(argv[0]))
    monkeypatch.setattr(process.os, "name", "nt")
    process.request_kill_tree(1234)
    assert started == [os.path.join(root, "taskkill.exe")]
    powershell = os.path.join(root, "WindowsPowerShell", "v1.0", "powershell.exe")
    assert notifiers.toast_process("<toast/>")[0][0] == powershell
    release = app_updater.DownloadedRelease(tmp_path, tmp_path / "app")
    launch = app_updater.prepare_install(release, tmp_path / "install", tmp_path / "m.txt")
    assert launch.argv[0] == powershell


def test_metalink4_by_link_is_two_phase_too(paths, fixed_gid):
    """.meta4 — стандартное расширение Metalink 4 (ревью фазы 11)."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("https://h/x.meta4", download_path="C:/dl"))
    assert job.first_phase_gid == "aaaa11"


def test_our_gid_wins_over_one_in_the_users_aria2_flags(paths, fixed_gid):
    """Свой --gid в флагах aria2c: последний побеждает — наш идёт после
    (ревью фазы 11)."""
    from config import DEFAULT_ARIA2_ARGS
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("magnet:?xt=urn:btih:abc", download_path="C:/dl",
                                            aria2_args=DEFAULT_ARIA2_ARGS + " --gid=ffffffffffffffff"))
    gids = [a for a in job.argv if a.startswith("--gid=")]
    assert gids[-1] == "--gid=aaaa110000000000"


def test_aria2_temp_folder_is_recreated_if_a_neighbour_removed_part(paths, tmp_path, monkeypatch):
    """Соседняя yt-dlp убрала пустой .part ровно между созданием .part и
    .part/<id> — повторная попытка (ревью фазы 11)."""
    real, calls = os.makedirs, []

    def flaky(path, exist_ok=False):
        calls.append(path)
        if len(calls) == 1:
            raise FileNotFoundError(path)
        real(path, exist_ok=exist_ok)

    monkeypatch.setattr(providers_module.os, "makedirs", flaky)
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("https://ex.com/f.zip", download_path=str(tmp_path)))
    asyncio.run(p._prepare(job))
    assert os.path.isdir(job.temp_dir) and calls.count(job.temp_dir) == 2


# ── Характеризация неизменного (план 5, шаг 13.0) ─────────────────────────────

def test_plain_http_download_command_is_unchanged(paths):
    """Обычная http-загрузка aria2c: флаги по умолчанию, временная папка и
    ссылка — без --gid, проверки хешей и сохранения метаданных."""
    from config import DEFAULT_ARIA2_ARGS
    p = Aria2cProvider(paths)
    url = "https://ex.com/f.zip"
    s = snap(url, download_path="C:/dl")
    job = p.build_command("aria2c.exe", s)
    assert job.argv == ["aria2c.exe", "--no-conf=true", *DEFAULT_ARIA2_ARGS.split(),
                        f"--dir={p.temp_dir_for(s)}", url]
    assert (job.first_phase_gid, job.keep_torrent) == ("", "")


def test_single_attempt_result_is_moved_whole(paths, tmp_path):
    """Итог одной попытки (файл и папка торрента) целиком уходит из .part в
    папку загрузки; временная папка убирается."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("C:/t/a.torrent", download_path=str(tmp_path)))
    os.makedirs(os.path.join(job.temp_dir, "Album"))
    open(os.path.join(job.temp_dir, "Album", "a.flac"), "wb").write(b"a")
    Aria2cProvider._move_to_final(job)
    assert sorted(os.listdir(tmp_path)) == ["Album"]
    assert job.final_path == os.path.join(str(tmp_path), "Album")


# ── Ядро загрузок (план 5, шаг 13.1) ──────────────────────────────────────────

@pytest.mark.parametrize("url", ["https://h/x.torrent?passkey=1", "https://h/x.meta4",
                                 "https://h/x.torrent#frag", "C:/t/a#1.torrent"])
def test_hashed_content_links_get_integrity_check(paths, url):
    """Ссылка на .torrent с ?passkey= (частные трекеры), .meta4 и локальный
    .torrent с «#» в имени — тоже контент с хешами (R98)."""
    job = Aria2cProvider(paths).build_command("aria2c.exe", snap(url, download_path="C:/dl"))
    assert "--check-integrity=true" in job.argv


def test_torrent_link_with_a_fragment_is_two_phase(paths):
    job = Aria2cProvider(paths).build_command(
        "aria2c.exe", snap("https://h/x.torrent#frag", download_path="C:/dl"))
    assert job.first_phase_gid


def _results_line(path, more=""):
    return f"e490e0|OK  |    34KiB/s|{path.replace(os.sep, '/')}{more}"


def test_only_what_aria2c_reports_is_moved_from_part(paths, tmp_path):
    """В .part/<id> остался файл прошлой попытки (имя по Content-Disposition
    сменилось): переносится только итог этой попытки из «Download Results»,
    остаток лежит в .part до ручной очистки (R100)."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("https://ex.com/get", download_path=str(tmp_path)))
    os.makedirs(job.temp_dir)
    for name in ("app-1.2.zip", "app-1.3.zip"):
        open(os.path.join(job.temp_dir, name), "wb").write(b"x")
    for line in ("Download Results:", "gid   |stat|avg speed  |path/URI",
                 _results_line(os.path.join(job.temp_dir, "app-1.3.zip"))):
        p.observe_line(job, line)
    Aria2cProvider._move_to_final(job)
    assert sorted(os.listdir(tmp_path)) == [".part", "app-1.3.zip"]
    assert os.listdir(job.temp_dir) == ["app-1.2.zip"]
    assert job.final_path == os.path.join(str(tmp_path), "app-1.3.zip")


def test_resumed_torrent_moves_files_finished_by_an_earlier_attempt(paths, tmp_path):
    """Докачка торрента: файл, готовый с прошлой попытки, не тронут ею, но это
    часть итога — aria2c сообщает корень «Альбом/a.flac (1more)» (R100)."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("C:/t/a.torrent", download_path=str(tmp_path)))
    os.makedirs(os.path.join(job.temp_dir, "Альбом"))
    for name in ("a.flac", "b.flac"):
        open(os.path.join(job.temp_dir, "Альбом", name), "wb").write(b"x")
    p.observe_line(job, "4b3be1|OK  |       0B/s|[MEMORY][METADATA]44d41f")
    p.observe_line(job, _results_line(os.path.join(job.temp_dir, "Альбом", "a.flac"), " (1more)"))
    Aria2cProvider._move_to_final(job)
    assert sorted(os.listdir(tmp_path / "Альбом")) == ["a.flac", "b.flac"]
    assert not os.path.exists(job.temp_dir)


@pytest.mark.parametrize("lines, final", [
    ([r"[download] Destination: C:\dl\v.f137.mp4", r'[Merger] Merging formats into "C:\dl\v.mp4"',
      r'[MoveFiles] Moving file "C:\dl\.part\x\v.mp4" to "C:\dl\v.mp4"'], r"C:\dl\v.mp4"),
    (["[download] Downloading item 1 of 3", r"[download] Destination: C:\dl\a.mp4",
      r'[MoveFiles] Moving file "C:\t\a.mp4" to "C:\dl\a.mp4"'], ""),
    ([r'[Merger] Merging formats into "C:\t\v.mp4"',
      r'[MoveFiles] Moving file "C:\t\v.mp4" to "C:\dl\v.mp4"',
      r'[MoveFiles] Moving file "C:\t\v.en.vtt" to "C:\dl\v.en.vtt"',
      r'[MoveFiles] Moving file "C:\t\v.webp" to "C:\dl\v.webp"'], r"C:\dl\v.mp4"),
], ids=["watch-with-list", "channel-items", "video-with-sidecar-files"])
def test_ytdlp_result_of_many_videos_has_no_single_file(paths, lines, final):
    """Канал или плейлист при выключенном «плейлисте» (--no-playlist на чистую
    ссылку плейлиста не действует): итог — много файлов, «Открыть файл»
    открыл бы одно видео (R101). Ролик из watch?v=…&list=… — один файл."""
    p = YtDlpProvider(paths, FakeResolver())
    job = p.build_command("yt-dlp.exe", snap("https://www.youtube.com/watch?v=x&list=PL1"))
    for line in lines:
        p.observe_line(job, line)
    assert job.final_path == final


# ── Характеризация фазы 14 (план 6, шаг 14.0) ─────────────────────────────────

def test_stashed_torrent_is_moved_or_copied_on_the_same_volume(tmp_path):
    """.torrent magnet из .part — переносится в torrents/; локальный .torrent —
    копируется, исходный остаётся; уже сохранённый — не перезаписывается."""
    part, kept = tmp_path / ".part", tmp_path / "data" / "torrents"
    part.mkdir()
    src = part / "aa.torrent"
    src.write_bytes(b"meta")
    providers_module._stash_torrent(str(src), str(kept / "aa.torrent"), True)
    assert not src.exists() and (kept / "aa.torrent").read_bytes() == b"meta"

    local = tmp_path / "film.torrent"
    local.write_bytes(b"local")
    providers_module._stash_torrent(str(local), str(kept / "bb.torrent"), False)
    assert local.read_bytes() == b"local" and (kept / "bb.torrent").read_bytes() == b"local"
    local.write_bytes(b"changed")
    providers_module._stash_torrent(str(local), str(kept / "bb.torrent"), False)
    assert (kept / "bb.torrent").read_bytes() == b"local"


@pytest.mark.parametrize("browser", ["chrome", "chrome:Profile 2", "firefox::none"])
def test_cookies_browser_value_is_passed_to_ytdlp_as_is(paths, browser):
    """Характеризация: значение браузера (с профилем и контейнером) уходит в
    --cookies-from-browser одним аргументом."""
    s = snap("https://youtu.be/x", cookies_enabled=True, cookies_browser=browser)
    cmd = YtDlpProvider(paths).build_command("yt-dlp.exe", s).argv
    assert cmd[cmd.index("--cookies-from-browser") + 1] == browser


# ── Сохранённые .torrent между дисками (план 6, шаг 14.1) ─────────────────────

def _cross_drive(monkeypatch, other_drive):
    """os.replace/os.rename между other_drive и остальным — ошибка «другой
    диск», как у Windows (WinError 17)."""
    real_replace, real_rename = os.replace, os.rename
    other = os.path.normcase(str(other_drive))

    def on_other(path):
        full = os.path.normcase(os.path.abspath(str(path)))
        return full == other or full.startswith(other + os.sep)

    def guard(real):
        def move(src, dst, *args, **kwargs):
            if on_other(src) != on_other(dst):
                raise OSError(18, "Системе не удается переместить файл на другой диск",
                              None, 17)
            return real(src, dst, *args, **kwargs)
        return move

    monkeypatch.setattr(os, "replace", guard(real_replace))
    monkeypatch.setattr(os, "rename", guard(real_rename))


def test_stashed_torrent_survives_a_move_to_another_drive(tmp_path, monkeypatch):
    """R124: .torrent magnet из .part (диск загрузок) → torrents/ (диск данных)."""
    _cross_drive(monkeypatch, tmp_path / "D")
    src = tmp_path / "dl" / ".part" / "aa.torrent"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"meta" * 1000)
    dst = tmp_path / "D" / "torrents" / "aa.torrent"
    providers_module._stash_torrent(str(src), str(dst), True)
    assert dst.read_bytes() == b"meta" * 1000
    assert not src.exists() and not os.path.exists(f"{dst}.tmp")


def test_failed_copy_to_another_drive_leaves_no_partial_torrent(tmp_path, monkeypatch):
    """Копия не удалась (нет места): ни .torrent, ни временного — недописанный
    не перезаписывался бы никогда; исходный из .part убран (иначе лёг бы в итог)."""
    import shutil
    _cross_drive(monkeypatch, tmp_path / "D")
    real_copyfile = shutil.copyfile

    def full_disk(src, dst, *args, **kwargs):
        with open(dst, "wb") as f:
            f.write(b"me")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copyfile", full_disk)
    src = tmp_path / "dl" / ".part" / "aa.torrent"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"meta")
    dst = tmp_path / "D" / "torrents" / "aa.torrent"
    providers_module._stash_torrent(str(src), str(dst), True)
    assert list(dst.parent.iterdir()) == [] and not src.exists()

    local = tmp_path / "film.torrent"            # копия локального .torrent
    local.write_bytes(b"local")
    providers_module._stash_torrent(str(local), str(dst), False)
    assert list(dst.parent.iterdir()) == [] and local.exists()
    monkeypatch.setattr(shutil, "copyfile", real_copyfile)
    providers_module._stash_torrent(str(local), str(dst), False)   # следующая попытка
    assert dst.read_bytes() == b"local"


def test_stashed_torrent_moves_to_a_real_second_volume(tmp_path):
    """Настоящий второй том — административный общий ресурс диска
    (\\\\localhost\\C$\\…): os.replace на него даёт WinError 17."""
    drive, rest = os.path.splitdrive(str(tmp_path))
    if sys.platform != "win32" or len(drive) != 2:
        pytest.skip("нужен путь Windows с буквой диска")
    unc = f"\\\\localhost\\{drive[0]}${rest}"
    if not os.path.isdir(unc):
        pytest.skip("административный общий ресурс недоступен")
    src = tmp_path / "aa.torrent"
    src.write_bytes(b"meta")
    dst = os.path.join(unc, "torrents", "aa.torrent")
    providers_module._stash_torrent(str(src), dst, True)
    assert (tmp_path / "torrents" / "aa.torrent").read_bytes() == b"meta"
    assert not src.exists()


def test_seed_check_keeps_metadata_fetched_on_another_drive(tmp_path, monkeypatch):
    """«Раздать» запись magnet без сохранённого .torrent: метаданные приходят
    во %TEMP% (диск C:), torrents/ — на другом диске → проверка идёт."""
    from managers.infra.process import ProcessResult
    from tests.aria2_real import make_torrent
    t = make_torrent(str(tmp_path / "dl"), "film.bin", {"film.bin": b"data"},
                     str(tmp_path / "src"), "http://127.0.0.1:9/a")
    infohash = torrent_infohash(t.path)
    _cross_drive(monkeypatch, tmp_path / "D")

    async def run_process(argv, *, timeout, env):
        work = next(a.split("=", 1)[1] for a in argv if a.startswith("--dir="))
        with open(t.path, "rb") as src, open(os.path.join(work, f"{infohash}.torrent"), "wb") as f:
            f.write(src.read())
        return ProcessResult(0, b"", False)

    monkeypatch.setattr(providers_module, "run_process", run_process)
    torrents = tmp_path / "D" / "torrents"
    provider = Aria2cProvider(SimpleNamespace(torrents_dir=str(torrents)), FakeResolver())
    s = DownloadSnapshot(f"magnet:?xt=urn:btih:{infohash}", download_path=str(tmp_path / "dl"),
                         seed=True)
    saved = asyncio.run(provider._seed_torrent("aria2c.exe", s, infohash))
    assert saved == str(torrents / f"{infohash}.torrent") and os.path.isfile(saved)


# ── Итог загрузки aria2c (план 6, шаг 14.2) ───────────────────────────────────

@pytest.mark.parametrize("reported, on_disk", [
    ("report.", "report"),
    ("report. ", "report"),
    (os.path.join("Name.", "file.bin"), "Name"),
], ids=["trailing-dot", "trailing-dot-space", "folder-with-dot"])
def test_reported_name_is_matched_the_way_windows_creates_it(paths, tmp_path, reported, on_disk):
    """R128: Windows снимает конечные точки и пробелы — сверка с отчётом тоже."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("https://ex.com/get", download_path=str(tmp_path)))
    os.makedirs(job.temp_dir)
    target = os.path.join(job.temp_dir, on_disk)
    if os.sep in reported:
        os.makedirs(target)
        open(os.path.join(target, "file.bin"), "wb").write(b"x")
    else:
        open(target, "wb").write(b"x")
    p.observe_line(job, _results_line(os.path.join(job.temp_dir, reported)))
    Aria2cProvider._move_to_final(job)
    assert sorted(os.listdir(tmp_path)) == [on_disk]
    assert job.final_path == os.path.join(str(tmp_path), on_disk)


def test_report_matching_nothing_moves_everything(paths, tmp_path):
    """Отчёт есть, но ни один путь не совпал — переносится всё (как без отчёта):
    итог не остаётся в .part «завершённым» без пути."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("https://ex.com/get", download_path=str(tmp_path)))
    os.makedirs(job.temp_dir)
    open(os.path.join(job.temp_dir, "real.bin"), "wb").write(b"x")
    p.observe_line(job, _results_line(os.path.join(job.temp_dir, "other.bin")))
    Aria2cProvider._move_to_final(job)
    assert sorted(os.listdir(tmp_path)) == ["real.bin"]
    assert job.final_path == os.path.join(str(tmp_path), "real.bin")


def test_locked_file_during_the_move_leaves_the_result_in_part(paths, tmp_path, monkeypatch):
    """R132: второй элемент не переносится (файл занят — WinError 32 на всех
    повторах): первый возвращается в .part, в папке загрузки нет следов,
    ошибка поднимается (в историю — «Ошибка ОС»), .part цел для повтора."""
    p = Aria2cProvider(paths)
    job = p.build_command("aria2c.exe", snap("https://ex.com/get", download_path=str(tmp_path)))
    os.makedirs(os.path.join(job.temp_dir, "Album"))
    open(os.path.join(job.temp_dir, "Album", "a.flac"), "wb").write(b"a")
    open(os.path.join(job.temp_dir, "cover.jpg"), "wb").write(b"c")
    real_replace = os.replace
    monkeypatch.setattr(providers_module.time, "sleep", lambda s: None, raising=False)

    def replace(src, dst, *args, **kwargs):
        if os.path.basename(str(src)) == "cover.jpg":
            raise PermissionError(13, "Процесс не может получить доступ к файлу", str(src),
                                  32)
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OSError):
        Aria2cProvider._move_to_final(job)
    assert sorted(os.listdir(tmp_path)) == [".part"]
    assert sorted(os.listdir(job.temp_dir)) == ["Album", "cover.jpg"]
    assert os.listdir(os.path.join(job.temp_dir, "Album")) == ["a.flac"]


def test_failed_move_is_raised_from_the_attempt_not_reported_as_exit_code(paths, tmp_path,
                                                                          monkeypatch):
    """R132: aria2c вышел с 0, перенос упал — исключение (DownloadManager пишет
    «OS error: …»), а не on_finish(1) с успешным выводом aria2c."""
    s = snap("https://ex.com/file.bin", download_path=str(tmp_path))
    job_dir = []

    def write_result(argv):
        part = next(a.split("=", 1)[1] for a in argv if a.startswith("--dir="))
        os.makedirs(part, exist_ok=True)
        open(os.path.join(part, "file.bin"), "wb").write(b"x")
        job_dir.append(part)

    def locked(_attempt):
        raise PermissionError(13, "Процесс не может получить доступ к файлу", "x", 32)

    _fake_spawn(monkeypatch, b"", on_spawn=write_result)
    monkeypatch.setattr(Aria2cProvider, "_move_to_final", staticmethod(locked))
    provider = Aria2cProvider(paths, FakeResolver())
    job = provider.build_command("aria2c.exe", s)
    codes = []
    with pytest.raises(OSError):
        asyncio.run(provider.run(job, lambda line: None, codes.append))
    assert codes == []


def test_busy_result_is_waited_for_seconds_not_a_blink(monkeypatch, tmp_path):
    """Ревью фазы 14: файл в папке торрента ненадолго занят (плеер, антивирус)
    — перенос ждёт секунды, а не 0,4 с, прежде чем сдаться."""
    pauses = []
    monkeypatch.setattr(providers_module.time, "sleep", pauses.append)
    real_replace = os.replace
    failures = {"left": 5}

    def replace(src, dst, *args, **kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise PermissionError(13, "Процесс не может получить доступ к файлу", str(src), 32)
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    (tmp_path / "a").write_bytes(b"x")
    providers_module._replace_retrying(str(tmp_path / "a"), str(tmp_path / "b"))
    assert (tmp_path / "b").exists() and sum(pauses) >= 3


# ── Характеризация фазы 15 (план 6, шаг 15.0) ─────────────────────────────────

def test_real_torrents_give_their_name_and_infohash(tmp_path):
    """Разбор настоящих .torrent: один файл, папка, имя в name.utf-8."""
    from tests.aria2_real import bencode, make_torrent
    single = make_torrent(str(tmp_path / "c1"), "clip.bin", {"clip.bin": b"x" * 40000},
                          str(tmp_path / "t1"), "http://127.0.0.1:9/a")
    assert torrent_name(single.path) == "clip.bin"
    assert torrent_infohash(single.path) == single.btih == content_hash(single.path)
    multi = make_torrent(str(tmp_path / "c2"), "Альбом", {"a.flac": b"a", "b/c.flac": b"bc"},
                         str(tmp_path / "t2"), "http://127.0.0.1:9/a")
    assert torrent_name(multi.path) == "Альбом" and torrent_infohash(multi.path) == multi.btih
    info = {b"name": b"latin", b"name.utf-8": "Юникод".encode(), b"length": 1,
            b"piece length": 16384, b"pieces": b"\0" * 20}
    utf8 = tmp_path / "utf8.torrent"
    utf8.write_bytes(bencode({b"announce": b"http://127.0.0.1:9/a", b"info": info}))
    assert torrent_name(str(utf8)) == "Юникод"
    assert torrent_infohash(str(utf8)) == hashlib.sha1(bencode(info)).hexdigest()


# ── Разбор .torrent и ссылок (план 6, шаг 15.1) ───────────────────────────────

@pytest.mark.parametrize("data", [b"d-3:", b"l-3:", b"d4:info999999999:x", b"d3:abc"],
                         ids=["negative-in-dict", "negative-in-list", "too-long", "truncated"])
def test_broken_torrent_is_rejected_quickly(tmp_path, data):
    """R130: «.torrent» из 4 байт (d-3:) вешал разбор навсегда — в потоке
    интерфейса после «Скачать». Испорченный файл — пустой ответ за миг."""
    import threading
    path = tmp_path / "bad.torrent"
    path.write_bytes(data)
    results = []

    def parse():
        results.extend([torrent_name(str(path)), torrent_infohash(str(path)),
                        content_hash(str(path))])

    thread = threading.Thread(target=parse, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and results == ["", "", ""]


@pytest.mark.parametrize("pasted, url", [
    ('"C:\\Users\\me\\film.torrent"', "C:\\Users\\me\\film.torrent"),
    ('  "https://ex.com/a b.iso"  ', "https://ex.com/a b.iso"),
    ('C:\\x\\"odd".torrent', 'C:\\x\\"odd".torrent'),
])
def test_quoted_path_from_copy_as_path_is_recognised(pasted, url):
    """R142: «Копировать как путь» в Проводнике даёт путь в кавычках —
    распознаётся (и в буфере обмена) как .torrent, а не уходит в yt-dlp."""
    from config import parse_url_lines
    assert parse_url_lines(pasted) == [url]
    registry = ProviderRegistry(None)
    if url.endswith(".torrent") and url.startswith("C:\\Users"):
        assert registry.resolve_for_url(parse_url_lines(pasted)[0]) == "aria2c"
        assert registry.extract_urls(pasted) == [url]
