"""Тесты чистой логики пакета config: миграции from_dict, утилиты, severity."""

import pytest

from config import (
    ThemeConfig, NamedTheme, WindowConfig, TimeoutsConfig,
    ParamQuality, ParamSubtitles, ParamExtraArgs, DEFAULT_QUALITY_PRESETS,
    DEFAULT_VIDEO_ARGS, _LEGACY_YT_DLP_ARGS, ParamVideo,
    hex_to_flet, is_valid_hex, severity_color, SEVERITY_TOKENS,
    safe_str, safe_int, get_fallback_bool,
    download_display_name, magnet_btih,
)


# ── ThemeConfig ───────────────────────────────────────────────────────────────

def test_theme_defaults_are_dark():
    assert ThemeConfig() == ThemeConfig.dark_default()
    assert ThemeConfig.light_default().bg_color == "FAFAFA"


def test_theme_from_dict_soft_migration():
    t = ThemeConfig.from_dict({"accent_color": "112233"})
    assert t.accent_color == "112233"
    # Отсутствующие ключи берутся из тёмных дефолтов
    assert t.bg_color == ThemeConfig().bg_color


@pytest.mark.parametrize("raw", [None, [], "x", 42])
def test_theme_from_dict_garbage_input(raw):
    assert ThemeConfig.from_dict(raw) == ThemeConfig()


def test_theme_from_dict_empty_values_fall_back():
    t = ThemeConfig.from_dict({"accent_color": "", "text_color": None})
    assert t.accent_color == ThemeConfig().accent_color
    assert t.text_color == ThemeConfig().text_color


def test_named_theme_from_dict():
    nt = NamedTheme.from_dict({"mode": "light", "colors": {"bg_color": "ABCDEF"}})
    assert nt.mode == "light"
    assert nt.config.bg_color == "ABCDEF"
    # Неизвестный режим откатывается на dark
    assert NamedTheme.from_dict({"mode": "weird"}).mode == "dark"
    assert NamedTheme.from_dict("garbage").mode == "dark"


# ── WindowConfig ──────────────────────────────────────────────────────────────

PRIMARY = (0, 0, 1920, 1040)           # рабочая область основного монитора
LEFT    = (-1680, 0, 1680, 1010)       # монитор СЛЕВА от основного


def test_window_keeps_negative_position_on_left_monitor():
    """Окно на мониторе слева (x < 0) остаётся там, а не прыгает на основной."""
    w = WindowConfig.from_dict({"left": -1500, "top": 50, "width": 600, "height": 650})
    assert (w.left, w.top) == (-1500, 50)                     # данные — как сохранены
    assert w.clamped_to(LEFT) == WindowConfig(600, 650, -1500, 50)


def test_window_clamped_into_work_area():
    w = WindowConfig(width=5000, height=5000, left=5000, top=5000).clamped_to(PRIMARY)
    assert (w.width, w.height) == (1920, 1040)
    assert (w.left, w.top) == (0, 0)
    w = WindowConfig(width=600, height=650, left=1800, top=-20).clamped_to(PRIMARY)
    assert (w.left, w.top) == (1920 - 600, 0)                 # целиком внутри


def test_window_defaults_on_garbage():
    w = WindowConfig.from_dict({"width": "abc", "height": None})
    d = WindowConfig()
    assert (w.width, w.height) == (d.width, d.height)
    assert WindowConfig.from_dict({"width": -5}).width == d.width


# ── TimeoutsConfig ────────────────────────────────────────────────────────────

def test_timeouts_roundtrip():
    t = TimeoutsConfig(connect=1.5, thumbnail_meta=33.0, card_fade=0.0)
    restored = TimeoutsConfig.from_dict(t.to_dict())
    assert restored == t


def test_timeouts_rejects_nonpositive_except_card_fade():
    t = TimeoutsConfig.from_dict({"connect": 0, "read": -1, "card_fade": 0})
    d = TimeoutsConfig()
    assert t.connect == d.connect          # 0 недопустим → дефолт
    assert t.read == d.read                # отрицательное → дефолт
    assert t.card_fade == 0.0              # 0 допустим (карточка уходит сразу)


def test_timeouts_garbage_values():
    assert TimeoutsConfig.from_dict({"connect": "zz"}).connect == TimeoutsConfig().connect
    assert TimeoutsConfig.from_dict(None) == TimeoutsConfig()


# ── ParamQuality ──────────────────────────────────────────────────────────────

def test_quality_defaults():
    q = ParamQuality()
    assert q.value == "best"
    assert q.selected_args() == ""                  # best: формат решает extra_args
    assert "-f" in q.presets["1080p"]
    assert list(q.presets) == list(DEFAULT_QUALITY_PRESETS)


def test_quality_selected_args():
    q = ParamQuality(value="720p")
    assert "height<=720" in q.selected_args()
    assert ParamQuality(value="nonexistent").selected_args() == ""


def test_quality_from_dict_unknown_value_falls_back_to_best():
    q = ParamQuality.from_dict({"value": "9000p"})
    assert q.value == "best"


def test_quality_from_dict_merges_user_presets():
    q = ParamQuality.from_dict({
        "value": "custom",
        "presets": {"custom": "-f worst", "1080p": "-f my-override"},
    })
    assert q.value == "custom"                      # пользовательский пресет валиден
    assert q.presets["custom"] == "-f worst"
    assert q.presets["1080p"] == "-f my-override"   # правка дефолта
    assert "720p" in q.presets                      # недостающие доехали из дефолтов


def test_quality_roundtrip():
    q = ParamQuality(value="480p")
    assert ParamQuality.from_dict(q.to_dict()) == q


# ── ParamSubtitles ────────────────────────────────────────────────────────────

def test_subtitles_default_off():
    p = ParamSubtitles()
    assert p.value == "off"
    assert p.selected_args("ru") == ""


def test_subtitles_language_value_uses_lang_template():
    p = ParamSubtitles(value="ru")
    args = p.selected_args(ui_language="en")     # язык пункта важнее языка UI
    assert "--embed-subs" in args
    assert "--sub-langs ru.*" in args
    assert "--write-auto-subs" not in args


def test_subtitles_auto_uses_ui_language():
    p = ParamSubtitles(value="auto")
    args = p.selected_args(ui_language="ru")
    assert "--write-auto-subs" in args
    assert "ru.*" in args
    # Региональный код сводится к базовому
    assert "en.*" in ParamSubtitles(value="auto").selected_args("en_US")


def test_subtitles_all():
    assert "--sub-langs all" in ParamSubtitles(value="all").selected_args("ru")


def test_subtitles_from_dict_keeps_off_preset():
    """Даже если пользователь сломал карту, режим "off" обязан существовать."""
    p = ParamSubtitles.from_dict({"value": "off", "presets": {"all": "-x"}})
    assert p.selected_args("ru") == ""


def test_subtitles_roundtrip():
    p = ParamSubtitles(value="auto")
    assert ParamSubtitles.from_dict(p.to_dict()) == p


# ── ParamExtraArgs: формат ушёл в пресеты качества ────────────────────────────

def test_video_args_hold_the_container_and_the_extra_field_is_off():
    """Контейнер — не в поле пользователя: оттуда его стирали по ошибке."""
    assert ParamExtraArgs().state is False
    assert "--merge-output-format" not in ParamExtraArgs().value
    assert ParamVideo().args.split() == ["--merge-output-format", "mp4"]   # без -f: он у пресетов
    assert ParamVideo.from_dict({"args": ""}).args == DEFAULT_VIDEO_ARGS   # стёрли и в файле
    assert ParamVideo.from_dict({"args": "--merge-output-format mkv"}).args.endswith("mkv")


def test_extra_args_are_read_as_typed():
    """Старый дефолт снимает только миграция схемы 1 (ConfigManager); то же
    значение, введённое пользователем, читается как есть."""
    for legacy in _LEGACY_YT_DLP_ARGS:
        assert ParamExtraArgs.from_dict({"value": legacy}).value == legacy


def test_extra_args_user_value_untouched():
    custom = "-f bestaudio --limit-rate 1M"
    assert ParamExtraArgs.from_dict({"value": custom}).value == custom
    # Пустое значение пользователя — тоже его выбор, не подменяем дефолтом
    assert ParamExtraArgs.from_dict({"value": ""}).value == ""


# ── Утилиты ───────────────────────────────────────────────────────────────────

def test_safe_str():
    assert safe_str(None) == ""
    assert safe_str(5) == "5"


@pytest.mark.parametrize("value,default,expected", [
    (None, 7, 7), ("", 7, 7), ("12", 0, 12), ("12.9", 0, 12), ("abc", 3, 3), (5.7, 0, 5),
])
def test_safe_int(value, default, expected):
    assert safe_int(value, default) == expected


def test_get_fallback_bool():
    assert get_fallback_bool({}, "k", True) is True
    assert get_fallback_bool({"k": None}, "k", True) is True
    assert get_fallback_bool({"k": ""}, "k", True) is True
    assert get_fallback_bool({"k": False}, "k", True) is False
    assert get_fallback_bool({"k": "true"}, "k", False) is True
    # Ручная правка: bool("false") и bool("0") — True; такие значения — дефолт.
    assert get_fallback_bool({"k": "false"}, "k", True) is False
    assert get_fallback_bool({"k": "0"}, "k", True) is True
    assert get_fallback_bool({"k": 1}, "k", False) is False


def test_dict_diff_keeps_only_changes_and_writes_incomplete_dicts_whole():
    from config.utils import dict_diff
    default = {"a": 1, "nested": {"x": 1, "y": 2}, "opt": {"proxy_url": ["--proxy"]}}
    assert dict_diff({"a": 1, "nested": {"x": 1, "y": 2}, "opt": {"proxy_url": ["--proxy"]}},
                     default) == {}
    assert dict_diff({"a": 1, "nested": {"x": 5, "y": 2}, "opt": {"proxy_url": ["--proxy"]}},
                     default) == {"nested": {"x": 5}}
    # Удалённый ключ (optional_args: {}) — словарь целиком, иначе дефолт вернётся.
    assert dict_diff({"a": 1, "nested": {"x": 1, "y": 2}, "opt": {}}, default) == {"opt": {}}
    # Равенство разных типов: 1.0 == 1 — без изменений; True == 1 — но это изменение.
    assert dict_diff({"a": 1.0}, {"a": 1}) == {}
    assert dict_diff({"a": True}, {"a": 1}) == {"a": True}


def test_atomic_dict_is_written_whole_when_a_group_is_added():
    """optional_args читается заменой, а не слиянием с дефолтом: добавленная к
    непустому дефолту группа в одиночку потеряла бы дефолтные (план 3, 8.8)."""
    from config.utils import dict_diff
    default = {"check": {"optional_args": {"proxy_url": ["--proxy", "{proxy_url}"]}}}
    current = {"check": {"optional_args": {"proxy_url": ["--proxy", "{proxy_url}"],
                                           "token": ["--token", "{token}"]}}}
    assert dict_diff(current, default, atomic={"optional_args"}) == current
    assert dict_diff(default, default, atomic={"optional_args"}) == {}


def test_window_maximized_accepts_bool_strings():
    assert WindowConfig.from_dict({"maximized": "true"}).maximized is True
    assert WindowConfig.from_dict({"maximized": 1}).maximized is False


def test_timeouts_reject_infinity_and_strings():
    restored = TimeoutsConfig.from_dict({"connect": 1e999, "read": "inf", "version_probe": "nan"})
    assert restored == TimeoutsConfig()


def test_theme_hex_is_uppercased_and_defaults_are_uppercase():
    assert ThemeConfig.from_dict({"bg_color": "abcdef"}).bg_color == "ABCDEF"
    # Ручная правка: «#» снимается, мусор — дефолт, а не белый (план 3, 8.8).
    assert ThemeConfig.from_dict({"bg_color": "#abcdef"}).bg_color == "ABCDEF"
    assert ThemeConfig.from_dict({"bg_color": "red"}).bg_color == ThemeConfig().bg_color
    from config.theme import PALETTE
    assert all(c == c.upper() for c in PALETTE)
    for theme in (ThemeConfig.dark_default(), ThemeConfig.light_default()):
        assert all(v == v.upper() for v in theme.to_dict().values())


def test_hex_to_flet():
    assert hex_to_flet("aabbcc") == "#AABBCC"
    assert hex_to_flet("#AABBCC") == "#AABBCC"
    assert hex_to_flet("xyz") == "#FFFFFF"      # мусор → белый


def test_normalize_hex():
    from config.utils import normalize_hex
    assert normalize_hex(" #00b4d8 ") == "00B4D8"
    assert normalize_hex("00B4D") is None and normalize_hex(None) is None


def test_is_valid_hex():
    assert is_valid_hex("00B4D8")
    assert is_valid_hex("#00b4d8")
    assert not is_valid_hex("00B4D")
    assert not is_valid_hex("GGGGGG")


def test_severity_color_uses_theme_tokens():
    t = ThemeConfig()
    assert severity_color(t, "ok") == hex_to_flet(t.status_ok_color)
    assert severity_color(t, "warning") == hex_to_flet(t.status_warning_color)
    assert severity_color(t, "error") == hex_to_flet(t.status_error_color)
    # Неизвестная severity → вторичный текст (как info)
    assert severity_color(t, "whatever") == hex_to_flet(t.text_secondary_color)
    assert set(SEVERITY_TOKENS) == {"ok", "warning", "error", "info"}


def test_download_display_name():
    assert download_display_name("magnet:?xt=urn:btih:abc&dn=My%20File") == "My File"
    assert download_display_name(r"C:\dir\file.torrent") == "file.torrent"
    assert download_display_name("https://ex.com/page") == "https://ex.com/page"


def test_magnet_btih():
    assert magnet_btih("magnet:?xt=urn:btih:AbCd123&dn=x") == "abcd123"
    assert magnet_btih("https://ex.com") == ""


def test_magnet_btih_in_base32_is_the_same_hash_as_hex():
    """btih бывает в base32 (32 знака): тот же торрент, что и hex-ссылка и
    .torrent-файл, — повтор должен распознаваться (план 3, шаг 8.7)."""
    assert magnet_btih("magnet:?xt=urn:btih:YEX6DQDLXISUVHOJ6UM3GNNKPQJWPKEK&dn=x") == "c12fe1c06bba254a9dc9f519b335aa7c1367a88a"
    assert magnet_btih("magnet:?xt=urn:btih:yex6dqdlxisuvhoj6um3gnnkpqjwpkek") == "c12fe1c06bba254a9dc9f519b335aa7c1367a88a"


def test_light_palette_missing_keys_come_from_light_defaults():
    """Новый токен темы (или стёртый вручную) в светлой палитре — светлый
    дефолт, а не тёмный (иначе светлый текст на светлом фоне)."""
    light = ThemeConfig.light_default()
    partial = {k: v for k, v in light.to_dict().items() if k != "text_color"}
    assert ThemeConfig.from_dict(partial, ThemeConfig.light_default()).text_color == light.text_color
    saved = NamedTheme.from_dict({"mode": "light", "colors": partial})
    assert saved.config.text_color == light.text_color
    dark_saved = NamedTheme.from_dict({"mode": "dark", "colors": {}})
    assert dark_saved.config == ThemeConfig.dark_default()


@pytest.mark.parametrize("text, expected", [
    ("socks5://u:p@h:1080", "socks5://***@h:1080"),
    ("proxy 'http://bob@h:3128' refused", "proxy 'http://***@h:3128' refused"),
    ("https://youtube.com/watch?v=a@b", "https://youtube.com/watch?v=a@b"),   # @ после пути
    ("mail me: user@example.com", "mail me: user@example.com"),               # не URL
    ("no creds http://h:1080", "no creds http://h:1080"),
])
def test_redact_url_hides_only_credentials(text, expected):
    from config import redact_url
    assert redact_url(text) == expected


# ── Пароль прокси (план 4, шаг 10.5) ──────────────────────────────────────────

@pytest.mark.parametrize("text, leaked", [
    ("http://u:p@ss@host:8080", "ss"),                    # @ в пароле
    ("proxy failed: socks5://user:s3@cret@h:1080 refused", "cret"),
])
def test_redact_url_hides_a_password_with_at_signs(text, leaked):
    from config import redact_url
    shown = redact_url(text)
    assert leaked not in shown and "***@" in shown


def test_redact_proxy_hides_credentials_without_a_scheme():
    from config.utils import redact_proxy
    assert redact_proxy("admin:S3cret@proxy.corp:99999") == "***@proxy.corp:99999"
    assert redact_proxy("http://u:p@h:1") == "http://***@h:1"
    assert redact_proxy("proxy.corp:3128") == "proxy.corp:3128"


def test_at_sign_in_a_proxy_password_is_encoded_not_rejected():
    """Существующий конфиг с «@» в пароле не теряет прокси: «@» кодируется как
    %40 (httpx, yt-dlp и aria2c раскодируют его обратно)."""
    import httpx

    from config import normalize_proxy
    address = normalize_proxy("http://u:p@ss@host:8080")
    assert address == "http://u:p%40ss@host:8080"
    assert httpx.URL(address).password == "p@ss"
    assert normalize_proxy(address) == address                     # повторно — то же


@pytest.mark.parametrize("text, expected", [
    ("--http://u:p@h:1", "--http://***@h:1"),
    ("url=http://u:p@h/x?id=1", "url=http://***@h/x?id=1"),
])
def test_redact_url_hides_credentials_glued_to_other_text(text, expected):
    """Характеризация (план 6, шаг 15.0): адрес, приклеенный к «-» или «=»,
    маскируется так же."""
    from config import redact_url
    assert redact_url(text) == expected


# ── Лог (план 6, шаг 15.2) ────────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("https://t/dl.php?id=1&passkey=SECRET&x=2", "https://t/dl.php?id=1&passkey=***&x=2"),
    ("GET https://t/a?Token=abc def", "GET https://t/a?Token=*** def"),
    ("u=https://c/x?sig=1&Signature=2&key=3&auth=4", "u=https://c/x?sig=***&Signature=***&key=***&auth=***"),
    ("https://api/x?access_token=a1;api_key=b2", "https://api/x?access_token=***;api_key=***"),
    ("https://t/x?id=1&t=2&name=a", "https://t/x?id=1&t=2&name=a"),
    # Имена ключей трекеров (ревью фазы 15): rutracker — pk, Gazelle — authkey/torrent_pass.
    ("http://bt.t-ru.org/ann?pk=0123abcd&x=1", "http://bt.t-ru.org/ann?pk=***&x=1"),
    ("https://t/announce.php?uk=u1&authkey=a1&torrent_pass=p1&session_id=s1",
     "https://t/announce.php?uk=***&authkey=***&torrent_pass=***&session_id=***"),
])
def test_redact_url_hides_secret_query_values(text, expected):
    """R133: passkey частного трекера и токены ссылок не попадают в лог (его
    прикладывают к баг-репортам): по passkey качают от имени пользователя."""
    from config import redact_url
    assert redact_url(text) == expected


def test_redacting_a_huge_url_is_fast():
    """R144: маскировка шла за квадратичное время — URL в 1 МБ форматировался
    минутами в потоке интерфейса."""
    import time
    from config import redact_url
    text = "https://x/" + "a-" * 500_000
    started = time.perf_counter()
    redact_url(text)
    assert time.perf_counter() - started < 0.5
