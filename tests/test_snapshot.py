"""Тесты DownloadSnapshot: общие поля + опции провайдера, формат params истории."""

import dataclasses
import json

import pytest

from managers.providers import Aria2Options, YtDlpOptions
from managers.snapshot import DownloadSnapshot, PARAMS_VERSION
from state import AppState


def test_from_state_takes_provider_options():
    st = AppState()
    snap = DownloadSnapshot.from_state(st, "https://youtu.be/x", YtDlpOptions)
    assert snap.url == "https://youtu.be/x"
    assert snap.download_path == st.download_path
    assert snap.options.playlist_flag_on == "--yes-playlist"
    assert snap.seed is False
    # Флаги aria2c протекают из конфига инструмента — в его опции, не в yt-dlp.
    aria = DownloadSnapshot.from_state(st, "magnet:?x", Aria2Options).options
    assert "--continue=true" in aria.aria2_args
    assert aria.aria2_part_dirname == ".part"


def test_from_state_resolves_quality_and_subtitles_args():
    st = AppState()
    assert YtDlpOptions.from_state(st).quality_args == ""        # best
    assert YtDlpOptions.from_state(st).subtitles_args == ""      # off
    st.ytdlp.parameters.quality.value = "1080p"
    st.ytdlp.parameters.subtitles.value = "auto"
    st.language = "ru"
    o = YtDlpOptions.from_state(st)
    assert "height<=1080" in o.quality_args
    assert "--write-auto-subs" in o.subtitles_args and "ru.*" in o.subtitles_args


def test_from_params_ignores_unknown_keys_and_fills_defaults():
    snap = DownloadSnapshot.from_params(
        "magnet:?xt=urn:btih:abc",
        {"download_path": "C:/dl", "bogus_key": 1, "url": "should-be-ignored"},
        YtDlpOptions)
    assert snap.url == "magnet:?xt=urn:btih:abc"   # url из аргумента, не из params
    assert snap.download_path == "C:/dl"
    assert snap.proxy_enabled is False
    assert snap.options == YtDlpOptions()          # cookies_browser="none" и т.д.
    assert DownloadSnapshot.from_params("https://x", None).download_path == ""


def test_snapshot_is_frozen():
    snap = DownloadSnapshot.from_params("https://x", {})
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.url = "other"     # type: ignore[misc]


@pytest.mark.parametrize("options_cls", [YtDlpOptions, Aria2Options])
def test_params_roundtrip_through_json(options_cls):
    """Как пишет и читает БД: to_params → JSON → from_params."""
    st = AppState()
    st.proxy_enabled, st.proxy_address = True, "http://p:1"
    original = DownloadSnapshot.from_state(st, "https://x", options_cls)
    params = json.loads(json.dumps(original.to_params()))
    assert params["v"] == PARAMS_VERSION
    assert DownloadSnapshot.from_params("https://x", params, options_cls) == original


def test_legacy_flat_params_read_like_new_format():
    """Записи ≤ 1.2.x (плоский asdict снимка) отображаются и возобновляются так
    же, как новые: те же опции, теги и папка результата."""
    legacy = {
        "download_path": "C:/dl", "proxy_enabled": True, "proxy_address": "http://p:1",
        "cookies_enabled": True, "cookies_browser": "firefox", "playlist_enabled": False,
        "embed_metadata": True, "audio_only": True, "yt_dlp_args": "", "clean_titles": False,
        "save_to_source": True, "aria2_args": "--continue=true", "aria2_seed_args": "",
        "aria2_part_dirname": ".part", "seed": False, "quality_args": "-f best",
    }
    old = DownloadSnapshot.from_params("https://youtu.be/x", legacy, YtDlpOptions)
    new = DownloadSnapshot.from_params(
        "https://youtu.be/x", json.loads(json.dumps(old.to_params())), YtDlpOptions)
    assert new == old
    assert old.options.audio_only and old.options.quality_args == "-f best"
    assert sorted(old.tags()) == ["tag_cookies", "tag_mp3", "tag_proxy"]
    assert old.result_folder("Youtube").replace("\\", "/") == "C:/dl/Youtube"
    # aria2c из той же плоской записи берёт только свои поля — без «mp3».
    aria = DownloadSnapshot.from_params("magnet:?x", legacy, Aria2Options)
    assert aria.options.aria2_args == "--continue=true"
    assert aria.tags() == ["tag_proxy_trackers"]          # торрент: прокси — только трекеры
    assert aria.result_folder("Youtube") == "C:/dl"


def test_with_live_takes_current_proxy_and_cookies_only():
    st = AppState()
    st.proxy_enabled, st.proxy_address = True, "http://new:1"
    st.ytdlp.parameters.cookies.state = True
    st.ytdlp.parameters.cookies.browser = "edge"
    old = DownloadSnapshot("https://x", proxy_enabled=False,
                           options=YtDlpOptions(audio_only=True))
    live = old.with_live(st)
    assert live.proxy_url == "http://new:1"
    assert (live.options.cookies_enabled, live.options.cookies_browser) == (True, "edge")
    assert live.options.audio_only is True


def test_cookies_are_active_only_with_a_browser():
    """«Куки активны» = включены и браузер выбран — правило домена, а не
    экрана (план 3, шаг 9.2): без браузера снимок их не берёт и тег не ставит."""
    st = AppState()
    c = st.ytdlp.parameters.cookies
    c.state, c.browser = True, "none"
    assert c.active is False
    options = YtDlpOptions.from_state(st)
    assert options.cookies_enabled is False and "tag_cookies" not in options.tags()
    assert YtDlpOptions().with_live(st).cookies_enabled is False
    c.browser = "firefox"
    assert c.active is True and YtDlpOptions.from_state(st).cookies_enabled is True


def test_history_params_never_store_the_proxy_password():
    """Повтор и раздача берут прокси из текущих настроек — пароль в каждой
    записи истории не нужен (план 4, шаг 10.5)."""
    snap = DownloadSnapshot("https://x", proxy_enabled=True,
                            proxy_address="http://user:s3cret@proxy:3128")
    params = snap.to_params()
    assert "s3cret" not in params["proxy_address"] and params["proxy_address"]
    assert "tag_proxy" in DownloadSnapshot.from_params("https://x", params).tags()


def test_http_download_through_aria2c_with_a_proxy_is_tagged_proxy():
    """Характеризация (план 6, шаг 14.0): http-загрузка aria2c с HTTP-прокси
    идёт через прокси целиком — тег «Прокси»."""
    from managers.providers import Aria2Options
    st = AppState()
    st.proxy_enabled, st.proxy_address = True, "http://p:1"
    for url in ("https://ex.com/file.iso", "https://ex.com/list.metalink"):
        assert DownloadSnapshot.from_state(st, url, Aria2Options).tags() == ["tag_proxy"]


@pytest.mark.parametrize("url", ["magnet:?xt=urn:btih:abc", "C:/dl/film.torrent",
                                 "https://t.example/dl/film.torrent?passkey=1",
                                 "https://t.example/film.TORRENT#x"])
def test_torrent_through_a_proxy_is_tagged_trackers_only(url):
    """R127: aria2c ведёт через прокси только HTTP (трекеры, веб-сиды), пиры и
    DHT — напрямую: у торрента тег «Прокси: только трекеры»."""
    from i18n import Locale
    st = AppState()
    st.proxy_enabled, st.proxy_address = True, "http://p:1"
    assert DownloadSnapshot.from_state(st, url, Aria2Options).tags() == ["tag_proxy_trackers"]
    assert Locale.load("ru").tag_proxy_trackers
