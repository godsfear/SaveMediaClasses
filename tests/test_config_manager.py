"""Тесты ConfigManager: roundtrip save/load и мягкие миграции старых форматов."""

import json
import os
import shutil
from pathlib import Path

import pytest

from config import (
    DEFAULT_FFMPEG_DOWNLOAD_URL, CommandSpec, NamedTheme, ThemeConfig, VersionState,
    ParamExtraArgs, WindowConfig, _LEGACY_YT_DLP_ARGS,
)
from i18n import Locale
from managers.config_manager import ConfigManager
from state import RuntimeCache


@pytest.fixture
def mgr(tmp_path):
    # Path, как в приложении (AppPaths.config_file): со строкой тесты пропустили
    # TypeError в save(), и настройки не сохранялись.
    return ConfigManager(tmp_path / "config.json", languages=Locale)


def test_load_missing_file_returns_defaults(mgr):
    state = mgr.load()
    assert state.download_tool == "auto"
    assert state.theme_mode == "dark"
    assert {"yt-dlp", "deno", "ffmpeg", "aria2c"} <= set(state.tools)


def test_save_load_roundtrip(mgr):
    state = mgr.defaults()
    state.download_path = "C:/custom"
    state.proxy_enabled = True
    state.download_tool = "aria2c"
    state.max_parallel  = 8
    state.theme_mode = "light"
    state.theme_light.accent_color = "123456"
    state.saved_themes["mine"] = NamedTheme(mode="light",
                                            config=ThemeConfig(bg_color="ABCDEF"))
    state.timeouts.thumbnail_meta = 44.0
    state.ytdlp.parameters.audio_only.state = True
    state.ytdlp.parameters.quality.value = "720p"
    state.ytdlp.parameters.subtitles.value = "auto"
    state.deno.release_url = "https://mirror/deno"

    mgr.save(state)
    restored = mgr.load()
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))

    assert restored.download_path == "C:/custom"
    assert restored.proxy_enabled is True
    assert restored.download_tool == "aria2c"
    assert restored.max_parallel == 8
    assert restored.theme_mode == "light"
    assert restored.theme_light.accent_color == "123456"
    assert restored.saved_themes["mine"].config.bg_color == "ABCDEF"
    assert restored.timeouts.thumbnail_meta == 44.0
    assert restored.deno.release_url == "https://mirror/deno"
    assert restored.ytdlp.parameters.audio_only.state is True
    assert restored.ytdlp.parameters.quality.value == "720p"
    assert restored.ytdlp.parameters.subtitles.value == "auto"
    # Схема 2: только выбор пользователя — дефолты (URL, команды, tooling) не пишутся.
    assert saved["schema"] == 2
    assert "tooling" not in saved and "window" not in saved
    assert saved["tools"]["deno"] == {"release_url": "https://mirror/deno"}
    assert "version_url" not in saved["tools"].get("yt-dlp", {})
    assert mgr._serialize(restored) == mgr._serialize(state)


def test_language_is_saved_even_when_it_equals_the_os_default(mgr):
    state = mgr.defaults()
    mgr.save(state)
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))
    assert saved["language"] == state.language


def test_release_url_is_ignored_for_tools_with_direct_links(mgr):
    """API-URL релизов у yt-dlp подменил бы прямую ссылку на бинарник."""
    _write(mgr, {"schema": 2, "tools": {"yt-dlp": {"release_url": "https://api/x"}}})
    state = mgr.load()
    assert state.ytdlp.release_url == ""
    assert state.ytdlp.download_url == mgr.defaults().ytdlp.download_url


def test_unchanged_defaults_follow_new_release(tmp_path):
    """Не переопределённое пользователем обновляется вместе с релизом: в
    config.json его нет, при загрузке берётся дефолт ТЕКУЩЕГО кода."""
    from managers.tool_registry import default_tools_config
    old = ConfigManager(tmp_path / "config.json", tool_defaults=default_tools_config, languages=Locale)
    state = old.defaults()
    state.download_tool = "aria2c"
    old.save(state)

    def new_release_defaults():
        tools = default_tools_config()
        tools["ffmpeg"].download_url = "https://new.default/ffmpeg.zip"
        return tools

    new = ConfigManager(tmp_path / "config.json", tool_defaults=new_release_defaults, languages=Locale)
    restored = new.load()
    assert restored.ffmpeg.download_url == "https://new.default/ffmpeg.zip"
    assert restored.download_tool == "aria2c"


def test_cache_roundtrip_is_separate_from_config(mgr):
    cache = RuntimeCache(
        tool_versions={"yt-dlp": VersionState("2025.01.01", "2025.06.01", "outdated")},
        last_check_time=123.0, last_needs_update=True, managed_overrides=["ffmpeg"])
    mgr.save_cache(cache)
    assert mgr.load_cache() == cache
    assert not Path(mgr.config_file).exists()            # настройки не тронуты
    Path(mgr.cache_file).write_text("{broken", encoding="utf-8")
    assert mgr.load_cache() == RuntimeCache()             # битый кэш — просто пусто


def test_max_parallel_clamped_on_load(mgr):
    _write(mgr, {"settings": {"max_parallel": 9999}})
    assert mgr.load().max_parallel == 50          # MAX_PARALLEL_CEILING
    _write(mgr, {"settings": {"max_parallel": 0}})
    assert mgr.load().max_parallel == 1
    _write(mgr, {"settings": {"max_parallel": "junk"}})
    assert mgr.load().max_parallel == 5           # дефолт


@pytest.mark.parametrize("content", ["{not json!!!", "[1, 2, 3]", "\udcff"])
def test_broken_file_is_moved_aside_not_overwritten(mgr, content):
    """Битый файл не затирается дефолтами при следующем сохранении: он
    отложен рядом (*.broken-<время>), пользователю сообщается путь."""
    cfg = Path(mgr.config_file)
    raw = content.encode("utf-8", "surrogateescape")    # \udcff → невалидный UTF-8
    cfg.write_bytes(raw)

    state = mgr.load()

    assert state.theme_mode == "dark"                   # дефолты
    [issue] = mgr.load_issues
    assert issue is not None and issue.kind == "broken"
    assert Path(issue.detail).read_bytes() == raw         # оригинал цел
    assert not cfg.exists()
    mgr.save(state)                                     # сохранение работает
    assert cfg.exists() and Path(issue.detail).read_bytes() == raw


def test_bom_is_accepted(mgr):
    """BOM оставляют Блокнот и PowerShell 5.1 — это не повреждение."""
    Path(mgr.config_file).write_text('\ufeff{"settings": {"download_tool": "aria2c"}}',
                                     encoding="utf-8")
    assert mgr.load().download_tool == "aria2c"
    assert mgr.load_issues == []


def test_unreadable_file_blocks_saving(mgr, monkeypatch):
    """Файл есть, но не читается (заблокирован) — дефолты в памяти, а запись
    запрещена: иначе отложенное сохранение затёрло бы настройки пользователя."""
    cfg = Path(mgr.config_file)
    original = '{"settings": {"download_path": "D:/mine"}}'
    cfg.write_text(original, encoding="utf-8")
    real_open = open

    def locked_open(path, mode="r", *args, **kwargs):
        if Path(path) == cfg and "r" in mode:
            raise PermissionError(13, "locked", str(path))
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("managers.config_manager.open", locked_open, raising=False)
    state = mgr.load()

    assert [i.kind for i in mgr.load_issues] == ["unreadable"]
    mgr.save(state)
    assert cfg.read_text(encoding="utf-8") == original


def test_missing_file_is_not_an_issue(mgr):
    mgr.load()
    assert mgr.load_issues == []


def _write(mgr, data: dict) -> None:
    with open(mgr.config_file, "w", encoding="utf-8") as f:
        json.dump(data, f)


@pytest.mark.parametrize("broken", [
    {"settings": {"download_tool": "aria2c", "last_check_time": "oops"}},
    {"settings": {"download_tool": "aria2c", "last_check_time": float("nan")}},
    {"settings": {"download_tool": "aria2c"}, "window": None},
    {"settings": {"download_tool": "aria2c"}, "window": []},
])
def test_wrong_field_type_falls_back_only_for_that_field(mgr, broken):
    """Корректный JSON с неверным типом не роняет старт и не сбрасывает остальное."""
    _write(mgr, broken)
    state = mgr.load()
    assert state.download_tool == "aria2c"
    assert mgr.load_cache().last_check_time == 0.0        # кэш схемы 1 → RuntimeCache
    assert state.window == WindowConfig()


def test_interrupted_save_keeps_previous_config(mgr, monkeypatch):
    import managers.config_manager as config_manager_module
    state = mgr.defaults()
    state.download_tool = "aria2c"
    mgr.save(state)

    def torn_dump(data, f, **kwargs):
        f.write('{"settings": {')           # запись оборвалась на середине
        raise OSError("disk full")

    monkeypatch.setattr(config_manager_module.json, "dump", torn_dump)
    state.download_tool = "yt-dlp"
    mgr.save(state)

    assert mgr.load().download_tool == "aria2c"


def test_legacy_single_theme_becomes_dark(mgr):
    """Старейший формат: "theme" = одна палитра → тёмная."""
    _write(mgr, {"theme": {"accent_color": "FF0000"}})
    state = mgr.load()
    assert state.theme_dark.accent_color == "FF0000"
    assert state.theme_mode == "dark"
    # Светлая достроена из дефолтов
    assert state.theme_light == ThemeConfig.light_default()


def test_transitional_theme_keys_in_root(mgr):
    _write(mgr, {
        "theme_mode": "light",
        "theme_dark": {"accent_color": "111111"},
        "theme_light": {"accent_color": "222222"},
        "saved_themes": {"x": {"mode": "light", "colors": {"bg_color": "EEEEEE"}}},
    })
    state = mgr.load()
    assert state.theme_mode == "light"
    assert state.theme_dark.accent_color == "111111"
    assert state.theme_light.accent_color == "222222"
    assert state.saved_themes["x"].config.bg_color == "EEEEEE"


def test_legacy_tool_versions_migrated_from_tools_section(mgr):
    """Старый формат: версии лежали внутри tools.* — собираются в tool_versions."""
    _write(mgr, {
        "tools": {
            "yt-dlp": {"current": "2024.1.1", "latest": "2024.2.2", "status": "outdated"},
            "ffmpeg": {"binaries": {
                "ffprobe": {"current": "7.0", "latest": "7.1", "status": "outdated"},
            }},
        },
    })
    mgr.load()
    cache = mgr.load_cache()
    assert cache.tool_versions["yt-dlp"].current == "2024.1.1"
    assert cache.tool_versions["ffprobe"].latest == "7.1"


def test_user_tool_overrides_survive_defaults_merge(mgr):
    """Пользовательский URL сохраняется, отсутствующие бинарники доезжают из дефолтов."""
    _write(mgr, {"tools": {
        "ffmpeg": {"version_url": "https://my.mirror/ver"},
        "deno": {"download_url": "https://my.mirror/deno-release"},
    }})
    state = mgr.load()
    assert state.ffmpeg.version_url == "https://my.mirror/ver"
    assert set(state.ffmpeg.binaries) == {"ffmpeg", "ffprobe"}
    assert state.deno.release_url == "https://my.mirror/deno-release"


@pytest.mark.parametrize("changed", ["version_url", "download_url"])
def test_schema_1_two_release_urls_become_one(mgr, changed):
    """deno/aria2c ≤ 1.2.x хранили один API-URL дважды: изменённый из двух
    становится release_url; неизменённые (== дефолт) — просто дефолт."""
    from config import DEFAULT_ARIA2_RELEASE_URL
    _write(mgr, {"tools": {"aria2c": {"version_url": DEFAULT_ARIA2_RELEASE_URL,
                                      "download_url": DEFAULT_ARIA2_RELEASE_URL,
                                      changed: "https://mirror/aria2"},
                           "deno": {"version_url": "x", "download_url": "x"}}})
    state = mgr.load()
    assert state.aria2c.release_url == "https://mirror/aria2"
    assert state.deno.release_url == "x"
    mgr.save(state)
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))
    assert saved["tools"]["aria2c"] == {"release_url": "https://mirror/aria2"}


def test_saved_binary_unknown_to_code_is_dropped(mgr):
    """ffplay из старого конфига больше не числится «отсутствующим» навсегда."""
    _write(mgr, {"tools": {"ffmpeg": {"binaries": {
        "ffplay": {"filename": "ffplay", "version_probe": {"args": ["-version"]}},
        "ffmpeg": {"filename": "ffmpeg", "version_probe": {"args": ["-version"]}},
    }}}})
    assert set(mgr.load().ffmpeg.binaries) == {"ffmpeg", "ffprobe"}


def test_version_probe_argv_roundtrip(mgr):
    state = mgr.defaults()
    state.deno.binaries["deno"].version_probe = CommandSpec(
        args=("--version", "--quiet"),
    )

    mgr.save(state)
    restored = mgr.load()

    assert restored.deno.binaries["deno"].version_probe.args == (
        "--version", "--quiet",
    )


def test_invalid_version_probe_falls_back_to_tool_default(mgr):
    _write(mgr, {"tools": {"ffmpeg": {"binaries": {
        "ffmpeg": {"version_probe": {"args": "-version"}},
    }}}})

    state = mgr.load()

    assert state.ffmpeg.binaries["ffmpeg"].version_probe.args == ("-version",)


def test_tooling_command_and_detector_overrides_roundtrip(mgr):
    _write(mgr, {"tooling": {
        "package_managers": {
            "uv": {
                "executable": "C:/portable/uv.exe",
                "upgrade": {"args": ["tool", "upgrade", "--force", "{package_id}"]},
            },
        },
        "detectors": {
            "uv": {
                "kind": "bin_directory",
                "bin_env_var": "MY_UV_BIN",
                "default_bin_dir": "C:/portable/bin",
            },
        },
    }})

    state = mgr.load()
    mgr.save(state)
    state = mgr.load()
    uv = state.tooling.package_managers["uv"]

    assert uv.executable == "C:/portable/uv.exe"
    assert uv.upgrade.render(uv.executable, {"package_id": "yt-dlp"}) == [
        "C:/portable/uv.exe", "tool", "upgrade", "--force", "yt-dlp",
    ]
    assert state.tooling.detectors["uv"].bin_env_var == "MY_UV_BIN"


def test_unknown_command_placeholder_falls_back_to_default(mgr):
    _write(mgr, {"tooling": {"package_managers": {"winget": {
        "upgrade": {"args": ["upgrade", "{arbitrary_shell_value}"]},
    }}}})

    state = mgr.load()

    assert state.tooling.package_managers["winget"].upgrade.args == (
        "upgrade", "--id", "{package_id}", "--exact", "--silent",
        "--accept-package-agreements", "--accept-source-agreements",
        "--disable-interactivity",
    )


def test_schema_1_config_migrates_without_losing_choices(mgr):
    """Реальный конфиг 1.1.x (фикстура без личных путей): выбор пользователя
    сохраняется, кэш уезжает в cache.json, остаётся резервная копия для отката,
    файл переписывается компактно (без снимков дефолтов)."""
    fixture = Path(__file__).parent / "fixtures" / "config_v1.json"
    original = json.loads(fixture.read_text(encoding="utf-8"))
    shutil.copy(fixture, mgr.config_file)

    state = mgr.load()
    cache = mgr.load_cache()
    assert state.download_path == original["settings"]["download_path"]
    assert state.language == original["language"]
    assert cache.managed_overrides == original["settings"]["managed_overrides"]
    assert cache.last_check_time == original["settings"]["last_check_time"]
    # ffplay больше не бинарник приложения — в кэш не переносится.
    assert set(cache.tool_versions) == set(original["tool_versions"]) - {"ffplay"}
    backup = Path(f"{mgr.config_file}.v1.bak")
    assert json.loads(backup.read_text(encoding="utf-8")) == original

    mgr.save(state)
    mgr.save_cache(cache)
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))
    assert saved["schema"] == 2
    assert "tool_versions" not in saved and "tooling" not in saved
    assert "last_check_time" not in saved.get("settings", {})
    # Старые флаги aria2c (без --follow-torrent=mem) — снимок дефолта, а не выбор.
    assert "aria2c" not in saved.get("tools", {}), saved["tools"].get("aria2c")
    assert len(json.dumps(saved)) < len(json.dumps(original)) / 3
    assert mgr._serialize(mgr.load()) == mgr._serialize(state)   # ничего не потеряно
    assert mgr.load_cache() == cache


def test_schema_1_legacy_default_url_is_dropped(mgr):
    """Старый дефолт (full-сборка ffmpeg) — не выбор пользователя: после
    миграции действует текущий дефолт."""
    _write(mgr, {"tools": {"ffmpeg": {
        "download_url": "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-full.zip"}}})
    assert mgr.load().ffmpeg.download_url == DEFAULT_FFMPEG_DOWNLOAD_URL


# ── Граничные случаи (план 2, шаг 5.7) ────────────────────────────────────────

def _changed(value):
    """Другое допустимое значение того же типа."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 7
    if isinstance(value, float):
        return value + 1.5
    if isinstance(value, str):
        return "ABC123"
    if value is None:
        return (10, 20, 810, 620)
    raise AssertionError(f"нет правила для {value!r}")


@pytest.mark.parametrize("section", ["window", "timeouts", "theme_dark", "theme_light"])
def test_every_field_of_settings_dataclasses_survives_save_and_load(mgr, section):
    """Перебор ВСЕХ полей: новое поле без сохранения/чтения тест не пропустит."""
    import dataclasses
    state = mgr.defaults()
    target = getattr(state, section)
    expected = {}
    for f in dataclasses.fields(target):
        expected[f.name] = _changed(getattr(target, f.name))
        setattr(target, f.name, expected[f.name])

    mgr.save(state)
    restored = getattr(mgr.load(), section)

    assert {name: getattr(restored, name) for name in expected} == expected


def test_every_setting_survives_save_and_load(mgr):
    state = mgr.defaults()
    changes = {
        "download_path": "C:/custom", "proxy_address": "http://10.0.0.1:3128",
        "proxy_enabled": True, "download_tool": "aria2c", "max_parallel": 7,
        "clipboard_watch": not state.clipboard_watch, "history_keep_days": 7,
        "notify_on_complete": not state.notify_on_complete,
    }
    assert set(changes) == set(ConfigManager._serialize(state)["settings"])
    for name, value in changes.items():
        setattr(state, name, value)

    mgr.save(state)
    restored = mgr.load()

    assert {name: getattr(restored, name) for name in changes} == changes


def test_empty_optional_args_are_written_and_restored(mgr):
    state = mgr.defaults()
    check = state.tooling.package_managers["winget"].check
    state.tooling.package_managers["winget"].check = CommandSpec(
        check.args, {"proxy_url": ("--proxy", "{proxy_url}")})
    mgr.save(state)
    assert mgr.load().tooling.package_managers["winget"].check.optional_args == {
        "proxy_url": ("--proxy", "{proxy_url}")}

    state.tooling.package_managers["winget"].check = CommandSpec(check.args, {})
    mgr.save(state)
    assert mgr.load().tooling.package_managers["winget"].check.optional_args == {}
    assert CommandSpec(("x",)).to_dict() == {"args": ["x"], "optional_args": {}}


def test_bool_strings_from_manual_edit(mgr):
    _write(mgr, {"schema": 2, "settings": {"proxy_enabled": "false",
                                           "clipboard_watch": "0"}})
    state = mgr.load()
    assert state.proxy_enabled is False
    assert state.clipboard_watch is mgr.defaults().clipboard_watch


def test_default_color_typed_in_uppercase_is_not_an_override(mgr):
    state = mgr.defaults()
    state.theme_dark.appbar_color = "1C1C1C"
    mgr.save(state)
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))
    assert "theme" not in saved


@pytest.mark.parametrize("schema, migrated", [(None, True), (1, True), (2, False),
                                              ("2", False)], ids=["none", "1", "2", "str-2"])
def test_schema_value_decides_migration(mgr, schema, migrated):
    data = {"settings": {"download_tool": "aria2c"}}
    if schema is not None:
        data["schema"] = schema
    _write(mgr, data)
    assert mgr.load().download_tool == "aria2c"
    assert Path(f"{mgr.config_file}.v1.bak").exists() is migrated
    assert mgr.load_issues == []


def test_newer_schema_is_read_but_never_overwritten(mgr):
    _write(mgr, {"schema": 3, "settings": {"download_tool": "aria2c"}, "future": {"x": 1}})
    before = Path(mgr.config_file).read_text(encoding="utf-8")

    state = mgr.load()
    mgr.save(state)

    assert state.download_tool == "aria2c"
    assert [issue.kind for issue in mgr.load_issues] == ["newer_schema"]
    assert Path(mgr.config_file).read_text(encoding="utf-8") == before
    assert not Path(f"{mgr.config_file}.v1.bak").exists()


# ── ConfigManager без дублирования (план 2, шаг 6.6) ─────────────────────────

def _ytdlp_args(state):
    return state.tools["yt-dlp"].parameters.extra_args.value


@pytest.mark.parametrize("value", _LEGACY_YT_DLP_ARGS)
def test_legacy_ytdlp_args_are_dropped_only_by_schema_1_migration(mgr, value):
    legacy = {"tools": {"yt-dlp": {"parameters": {"extra_args": {"value": value}}}}}
    _write(mgr, legacy)                                   # схема 1
    assert _ytdlp_args(mgr.load()) == ParamExtraArgs().value
    _write(mgr, {"schema": 2, **legacy})                  # ввёл пользователь
    assert _ytdlp_args(mgr.load()) == value


@pytest.mark.parametrize("saved,expected", [
    ({"value": "--limit-rate 1M"}, (True, "--limit-rate 1M")),     # ≤ 1.10: действовало всегда
    ({"value": ""}, (False, "")),
    ({"state": False, "value": "--limit-rate 1M"}, (False, "--limit-rate 1M")),
    ({"state": True, "value": ""}, (True, "")),
])
def test_extra_args_switch_survives_restart_and_keeps_old_arguments_on(mgr, saved, expected):
    _write(mgr, {"schema": 2, "tools": {"yt-dlp": {"parameters": {"extra_args": saved}}}})
    for _ in range(2):
        state = mgr.load()
        extra = state.ytdlp.parameters.extra_args
        assert (extra.state, extra.value) == expected
        mgr.save(state)
    state.ytdlp.parameters.extra_args = ParamExtraArgs()     # вернули как было из коробки
    mgr.save(state)
    assert "extra_args" not in Path(mgr.config_file).read_text(encoding="utf-8")


def test_video_container_survives_a_cleared_field_and_can_be_set_in_the_file(mgr):
    _write(mgr, {"schema": 2, "tools": {"yt-dlp": {"parameters": {"extra_args": {"value": ""}}}}})
    assert mgr.load().ytdlp.parameters.video.args == "--merge-output-format mp4"
    _write(mgr, {"schema": 2, "tools": {"yt-dlp": {"parameters": {
        "video": {"args": "--merge-output-format mkv"}}}}})
    mgr.save(mgr.load())
    assert mgr.load().ytdlp.parameters.video.args == "--merge-output-format mkv"


def test_languages_are_injected(tmp_path):
    """Язык «из коробки» и разбор сохранённого кода — у внедрённого каталога
    языков (в приложении — Locale), без глобального состояния."""
    from types import SimpleNamespace
    languages = SimpleNamespace(default_language=lambda: "ru",
                                resolve_language=lambda code: {"ua": "uk"}.get(code, code))
    mgr = ConfigManager(tmp_path / "config.json", languages=languages)
    assert mgr.defaults().language == "ru"
    assert mgr.load().language == "ru"                    # файла нет — язык ОС
    _write(mgr, {"schema": 2, "language": "ua"})
    assert mgr.load().language == "uk"


def test_app_state_does_not_need_configured_locale(monkeypatch):
    from i18n import Locale
    from state import AppState
    monkeypatch.setattr(Locale, "_paths", None)           # Locale.configure не вызван
    assert AppState().language == "en"


def test_old_aria2c_flags_written_by_1_4_or_1_5_are_dropped_from_schema_2(mgr):
    """1.4.0/1.5.0 при миграции с ≤ 1.2.x записали старые флаги aria2c в
    схему 2 — они тоже снимаются (план 3, шаг 7.3); свои флаги остаются."""
    from config import DEFAULT_ARIA2_ARGS, _LEGACY_ARIA2_ARGS, _LEGACY_ARIA2_SEED_ARGS
    _write(mgr, {"schema": 2, "tools": {"aria2c": {"parameters": {
        "download": _LEGACY_ARIA2_ARGS, "seed": _LEGACY_ARIA2_SEED_ARGS}}}})
    state = mgr.load()
    assert state.aria2c.parameters.download == DEFAULT_ARIA2_ARGS
    mgr.save(state)
    assert "tools" not in json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))

    _write(mgr, {"schema": 2, "tools": {"aria2c": {"parameters": {"download": "--my-flags"}}}})
    assert mgr.load().aria2c.parameters.download == "--my-flags"


def test_save_reports_failure_but_blocked_save_is_not_a_failure(mgr):
    import os
    import stat
    _write(mgr, {"schema": 2})
    os.chmod(mgr.config_file, stat.S_IREAD)
    try:
        assert mgr.save(mgr.load()) is False
        assert not os.path.exists(f"{mgr.config_file}.tmp")
    finally:
        os.chmod(mgr.config_file, stat.S_IWRITE | stat.S_IREAD)
    _write(mgr, {"schema": 3})                            # новая схема: о ней уже сказали
    assert mgr.save(mgr.load()) is True


@pytest.mark.parametrize("data, check", [
    ({"settings": {"max_parallel": 1e999}}, lambda st, d: st.max_parallel == d.max_parallel),
    ({"settings": {"history_keep_days": -1e999}},
     lambda st, d: st.history_keep_days == d.history_keep_days),
    ({"window": {"width": 1e999, "left": -1e999}},
     lambda st, d: (st.window.width, st.window.left) == (d.window.width, d.window.left)),
    ({"window": {"placement": [0, 0, 1e999, 5]}}, lambda st, d: st.window.placement is None),
], ids=["max_parallel", "keep_days", "window", "placement"])
def test_infinity_in_an_integer_field_falls_back_only_for_it(mgr, data, check):
    """json читает 1e999 как inf, а int(inf) — OverflowError: запуск падал
    (план 3, шаг 7.5). Теперь — дефолт поля, остальное читается."""
    _write(mgr, {"schema": 2, "settings": {"download_tool": "aria2c"}, **{
        k: ({**v, "download_tool": "aria2c"} if k == "settings" else v) for k, v in data.items()}})
    state = mgr.load()
    assert state.download_tool == "aria2c"
    assert check(state, mgr.defaults())


def test_infinite_schema_is_read_as_missing(mgr):
    """schema: 1e999 — как отсутствующая (1): миграция с резервной копией,
    файл не теряется."""
    import os
    _write(mgr, {"schema": 1e999, "settings": {"download_tool": "aria2c"}})
    assert mgr.load().download_tool == "aria2c"
    assert os.path.exists(f"{mgr.config_file}.v1.bak")


def test_known_write_failure_is_retried_without_pauses(mgr, monkeypatch):
    """Запись идёт в потоке интерфейса: после известного сбоя каждая правка
    не должна спать на повторах."""
    import os
    import stat

    import managers.config_manager as module
    sleeps = []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    _write(mgr, {"schema": 2})
    os.chmod(mgr.config_file, stat.S_IREAD)
    try:
        state = mgr.load()
        assert mgr.save(state) is False and len(sleeps) == module._REPLACE_ATTEMPTS - 1
        assert mgr.save(state) is False and len(sleeps) == module._REPLACE_ATTEMPTS - 1
    finally:
        os.chmod(mgr.config_file, stat.S_IWRITE | stat.S_IREAD)
    assert mgr.save(state) is True                         # снова доступен


def test_unknown_keys_of_the_current_schema_survive_a_save(mgr):
    """Ключ более нового выпуска той же схемы (или ручная правка) не пропадает
    при сохранении; удалённый набор темы при этом не возвращается (план 3, 8.8)."""
    _write(mgr, {"schema": 2, "future": {"x": 1},
                 "settings": {"future_flag": True, "download_tool": "aria2c"},
                 "theme": {"saved": {"mine": {"mode": "dark", "colors": {}}}}})
    state = mgr.load()
    assert state.download_tool == "aria2c" and "mine" in state.saved_themes
    del state.saved_themes["mine"]
    mgr.save(state)
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))
    assert saved["future"] == {"x": 1}
    assert saved["settings"]["future_flag"] is True
    assert saved["settings"]["download_tool"] == "aria2c"
    assert "mine" not in saved.get("theme", {}).get("saved", {})
    assert "mine" not in mgr.load().saved_themes


def test_schema_1_keys_are_not_carried_over(mgr):
    _write(mgr, {"settings": {"obsolete": 1}, "old_section": {}})
    mgr.save(mgr.load())
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))
    assert "old_section" not in saved and "obsolete" not in saved.get("settings", {})


def test_legacy_theme_keys_are_not_kept_as_unknown(mgr):
    """Переходные ключи темы в корне load() ещё читает: сохранённые «как
    неизвестные», они вернули бы старые цвета после сброса темы (ревью фазы 8)."""
    _write(mgr, {"schema": 2, "theme_mode": "light", "theme_dark": {"bg_color": "123456"}})
    mgr.save(mgr.load())
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))
    assert "theme_mode" not in saved and "theme_dark" not in saved


def test_invalid_proxy_notice_does_not_show_the_password(mgr):
    _write(mgr, {"schema": 2, "settings": {"proxy_enabled": True,
                                           "proxy_address": "admin:S3cret@proxy.corp:99999"}})
    mgr.load()
    [issue] = [i for i in mgr.load_issues if i.kind == "proxy_invalid"]
    assert "S3cret" not in issue.detail and "proxy.corp" in issue.detail


def test_huge_history_keep_days_neither_crashes_startup_nor_purge(mgr, tmp_path):
    """1e304 — конечное, но 305-значное целое: time.time() − days·86400 падал
    OverflowError вне try и ронял запуск (план 4, шаг 10.7; дополняет R12)."""
    from events import EventBus
    from managers.download_repository import DownloadRepository
    _write(mgr, {"schema": 2, "settings": {"history_keep_days": 1e304}})
    days = mgr.load().history_keep_days
    assert 0 < days <= 36500
    repo = DownloadRepository(db_path=str(tmp_path / "h.db"), bus=EventBus())
    assert repo.purge_older_than(int(1e308)) == []
    assert repo.count_older_than(int(1e308)) == 0
    repo.dispose()


def test_aria2c_flags_saved_by_1_4_to_1_7_are_dropped_too(mgr):
    """Ручная правка или конфиг, где вписан дефолт 1.4–1.7 (без
    --follow-metalink=mem): действует текущий (план 4, шаг 11.2)."""
    from config import DEFAULT_ARIA2_ARGS
    from tests.test_providers import V14_ARIA2_ARGS
    _write(mgr, {"schema": 2, "tools": {"aria2c": {"parameters": {"download": V14_ARIA2_ARGS}}}})
    assert mgr.load().aria2c.parameters.download == DEFAULT_ARIA2_ARGS


def test_tool_urls_are_read_without_surrounding_spaces(mgr):
    """Пробел, вставленный вместе со ссылкой, давал 404 (R72)."""
    _write(mgr, {"schema": 2, "tools": {
        "aria2c": {"release_url": "  https://example.com/aria2/releases \n"},
        "yt-dlp": {"version_url": " https://example.com/v ",
                   "download_url": "https://example.com/d\t"}}})
    state = mgr.load()
    assert state.aria2c.release_url == "https://example.com/aria2/releases"
    assert (state.ytdlp.version_url, state.ytdlp.download_url) == (
        "https://example.com/v", "https://example.com/d")


def test_unknown_window_and_timeout_keys_survive_a_save(mgr):
    """У window и timeouts ключи тоже фиксированные: ключ новой версии той же
    схемы не пропадает при сохранении (R85)."""
    _write(mgr, {"schema": 2, "window": {"width": 900, "future_dock": "left"},
                 "timeouts": {"read": 40, "future_retry": 3}})
    mgr.save(mgr.load())
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))
    assert saved["window"]["future_dock"] == "left" and saved["window"]["width"] == 900
    assert saved["timeouts"]["future_retry"] == 3 and saved["timeouts"]["read"] == 40


@pytest.mark.parametrize("content, expected", [
    ('{"schema": 2, "language": "en"}', "en"),
    ('{"schema": 2}', None),
    ("{broken", None),
    ('["not", "a", "dict"]', None),
    (None, None),
], ids=["set", "absent", "broken", "list", "missing"])
def test_language_is_read_alone_for_the_already_running_message(tmp_path, content, expected):
    """«SaveMedia уже запущен» — на языке из config.json, без полной загрузки
    (R70)."""
    from managers.config_manager import ConfigManager
    path = tmp_path / "config.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert ConfigManager.language_of(path) == expected


def test_broken_config_is_moved_into_the_backup_folder(mgr):
    """Отложенные файлы — в подпапке backup/ папки данных: рядом с exe их
    упаковала бы локальная сборка и не видно, что это не рабочие файлы
    (план 4, шаг 11.8; R82)."""
    cfg = Path(mgr.config_file)
    cfg.write_text("{broken", encoding="utf-8")
    mgr.load()
    [issue] = mgr.load_issues
    broken = Path(issue.detail)
    assert broken.parent == cfg.parent / "backup"
    assert broken.name.startswith("config.json.broken-") and broken.exists()


def test_broken_config_is_moved_aside_next_to_it_when_backup_is_a_file(mgr):
    """Файл с именем backup мешает создать папку — отложить рядом, как
    раньше, а не блокировать сохранение (ревью фазы 11)."""
    cfg = Path(mgr.config_file)
    (cfg.parent / "backup").write_text("not a folder", encoding="utf-8")
    cfg.write_text("{broken", encoding="utf-8")
    mgr.load()
    [issue] = mgr.load_issues
    assert issue.kind == "broken" and Path(issue.detail).parent == cfg.parent


def test_saving_unchanged_settings_does_not_rewrite_the_file(mgr):
    """Выход без правок не делает config.json «свежее» (выбор папки данных по
    времени изменения — план 5, шаг 12.3; R91)."""
    import os
    state = mgr.load()
    mgr.save(state)
    os.utime(mgr.config_file, (1_000_000, 1_000_000))
    assert mgr.save(state) is True
    assert os.stat(mgr.config_file).st_mtime == 1_000_000
    state.download_tool = "aria2c"
    mgr.save(state)
    assert os.stat(mgr.config_file).st_mtime != 1_000_000


# ── Конфигурация (план 5, шаг 13.4) ───────────────────────────────────────────

@pytest.mark.parametrize("written", ["native", "slashes", "upper"])
def test_v1_snapshot_of_the_old_downloads_default_is_not_a_choice(mgr, monkeypatch, written):
    """Конфиг ≤ 1.2.x хранил всё, в т.ч. прежний дефолт %USERPROFILE%\\Downloads:
    при перенесённых «Загрузках» действует папка по умолчанию (известная
    папка Windows), а не снимок старого дефолта (R115)."""
    import state as state_module
    monkeypatch.setattr(state_module, "DEFAULT_DOWNLOAD_PATH", "D:\\Moved\\Downloads")
    old = os.path.join(os.path.expanduser("~"), "Downloads")
    value = {"native": old, "slashes": old.replace("\\", "/"), "upper": old.upper()}[written]
    _write(mgr, {"settings": {"download_path": value}})
    assert mgr.load().download_path == "D:\\Moved\\Downloads"


def test_v1_download_folder_chosen_by_the_user_is_kept(mgr, monkeypatch):
    import state as state_module
    monkeypatch.setattr(state_module, "DEFAULT_DOWNLOAD_PATH", "D:\\Moved\\Downloads")
    _write(mgr, {"settings": {"download_path": "E:\\Media"}})
    assert mgr.load().download_path == "E:\\Media"


def test_unknown_keys_survive_a_save_in_tools_tooling_and_theme(mgr):
    """Ключи более новой версии той же схемы — и во вложенных разделах с
    фиксированными ключами (новая группа параметров yt-dlp, новый ключ в
    существующей, tooling, theme); удалённые пользователем пресет и набор
    темы при этом не возвращаются (R121)."""
    _write(mgr, {"schema": 2,
                 "tools": {"yt-dlp": {"parameters": {
                     "future_group": {"state": True},
                     "audio_only": {"state": True, "future_flag": 1},
                     "quality": {"presets": {"mine": "-f 18"}}}},
                           "future_tool": {"x": 1}},
                 "tooling": {"future_key": "v"},
                 "theme": {"future_key": 2, "dark": {"future_color": "123456"},
                           "saved": {"old": {"mode": "dark", "colors": {}}}}})
    state = mgr.load()
    del state.ytdlp.parameters.quality.presets["mine"]
    del state.saved_themes["old"]
    mgr.save(state)
    saved = json.loads(Path(mgr.config_file).read_text(encoding="utf-8"))
    yt = saved["tools"]["yt-dlp"]["parameters"]
    assert yt["future_group"] == {"state": True}
    assert yt["audio_only"] == {"state": True, "future_flag": 1}
    assert "mine" not in yt.get("quality", {}).get("presets", {})
    assert saved["tools"]["future_tool"] == {"x": 1}
    assert saved["tooling"]["future_key"] == "v"
    assert saved["theme"]["future_key"] == 2 and saved["theme"]["dark"]["future_color"] == "123456"
    assert "old" not in saved["theme"].get("saved", {})


# ── Браузер для cookies (план 6, шаг 14.3) ────────────────────────────────────

def test_cookie_browsers_are_the_ones_ytdlp_supports():
    """R125: пункты — ровно браузеры --cookies-from-browser yt-dlp (README
    yt-dlp; safari — только macOS) и «нет»."""
    from config import COOKIE_BROWSERS
    assert {code for code, _key in COOKIE_BROWSERS} == {
        "none", "brave", "chrome", "chromium", "edge", "firefox", "opera", "vivaldi", "whale"}
    s = Locale.load("ru")
    assert all(getattr(s, key) for _code, key in COOKIE_BROWSERS)


def _cookies_config(browser):
    return {"schema": 2, "tools": {"yt-dlp": {"parameters": {
        "cookies": {"state": True, "browser": browser}}}}}


def test_unsupported_cookie_browser_turns_cookies_off_with_a_notice(mgr):
    """R125: сохранённый «yandex» ронял каждую загрузку yt-dlp (код 2) —
    cookies выключаются, при старте — сообщение; после сохранения его нет."""
    from managers.providers import YtDlpOptions
    from managers.snapshot import DownloadSnapshot
    _write(mgr, _cookies_config("yandex"))
    state = mgr.load()
    cookies = state.tools["yt-dlp"].parameters.cookies
    assert cookies.browser == "none" and not cookies.active
    [issue] = [i for i in mgr.load_issues if i.kind == "cookies_browser_unsupported"]
    assert issue.detail == "yandex"
    assert Locale.load("ru").fmt("config_cookies_browser_unsupported", detail="yandex")
    snap = DownloadSnapshot.from_state(state, "https://youtu.be/x", YtDlpOptions)
    assert not snap.options.cookies_enabled
    assert mgr.save(state)
    assert "yandex" not in mgr.config_file.read_text(encoding="utf-8")


@pytest.mark.parametrize("browser", ["chrome", "chrome:Profile 2", "firefox::none",
                                     "edge+basictext", "Vivaldi"])
def test_supported_cookie_browser_with_profile_is_kept(mgr, browser):
    """Проверяется только имя браузера: профиль, связка ключей и контейнер
    (BROWSER[+KEYRING][:PROFILE][::CONTAINER]) — как есть."""
    _write(mgr, _cookies_config(browser))
    state = mgr.load()
    assert state.tools["yt-dlp"].parameters.cookies.browser == browser
    assert not [i for i in mgr.load_issues if i.kind == "cookies_browser_unsupported"]


def test_cookie_browser_unknown_to_this_release_is_kept(mgr):
    """Ревью фазы 14: сбрасывается только «yandex», который предлагали прежние
    версии; браузер, добавленный более новой версией (после отката), остаётся
    — его мог начать принимать и обновлённый yt-dlp."""
    _write(mgr, _cookies_config("arc"))
    state = mgr.load()
    assert state.tools["yt-dlp"].parameters.cookies.browser == "arc"
    assert not [i for i in mgr.load_issues if i.kind == "cookies_browser_unsupported"]


# ── Папка загрузки — не корень профиля (план 6, шаг 15.4) ─────────────────────

def test_profile_root_download_folder_falls_back_to_the_default(mgr, monkeypatch, tmp_path):
    """R143: папка загрузки — корень профиля (старый выбор, ручная правка):
    папка по умолчанию и сообщение; подпапка профиля — разрешена."""
    home = tmp_path / "Users" / "me"
    (home / "Videos").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    _write(mgr, {"schema": 2, "settings": {"download_path": str(home).upper() + "\\"}})
    state = mgr.load()
    assert state.download_path == mgr.defaults().download_path
    [issue] = [i for i in mgr.load_issues if i.kind == "download_dir_profile_root"]
    assert issue.detail.rstrip("\\").lower() == str(home).lower()
    assert Locale.load("ru").fmt("config_download_dir_profile_root", detail=issue.detail)
    _write(mgr, {"schema": 2, "settings": {"download_path": str(home / "Videos")}})
    assert mgr.load().download_path == str(home / "Videos")
    assert not [i for i in mgr.load_issues if i.kind == "download_dir_profile_root"]


@pytest.mark.parametrize("sub", ["", "yt-dlp", "yt-dlp-plugins"])
def test_ytdlp_config_folders_are_refused_as_download_folder(mgr, monkeypatch, tmp_path, sub):
    """Ревью фазы 15: не только корень профиля — и папки, откуда yt-dlp
    читает конфиг и плагины (%APPDATA%, %APPDATA%\\yt-dlp, …)."""
    appdata = tmp_path / "AppData" / "Roaming"
    appdata.mkdir(parents=True)
    monkeypatch.setenv("APPDATA", str(appdata))
    _write(mgr, {"schema": 2, "settings": {"download_path": str(appdata / sub)}})
    assert mgr.load().download_path == mgr.defaults().download_path
    assert [i for i in mgr.load_issues if i.kind == "download_dir_profile_root"]
