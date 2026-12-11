"""Тесты ConfigManager: roundtrip save/load и мягкие миграции старых форматов."""

import json
import shutil
from pathlib import Path

import pytest

from config import CommandSpec, NamedTheme, ThemeConfig, VersionState, WindowConfig
from managers.config_manager import ConfigManager
from state import AppState


@pytest.fixture(autouse=True)
def fixed_screen(monkeypatch):
    """Геометрия окна не должна зависеть от реального монитора машины CI."""
    monkeypatch.setattr(WindowConfig, "_get_screen_metrics",
                        staticmethod(lambda: (1920, 1080)))


@pytest.fixture
def mgr(tmp_path):
    # Path, как в приложении (AppPaths.config_file): со строкой тесты пропустили
    # TypeError в save(), и настройки не сохранялись.
    return ConfigManager(tmp_path / "config.json")


def test_load_missing_file_returns_defaults(mgr):
    state = mgr.load()
    assert state.download_tool == "auto"
    assert state.theme_mode == "dark"
    assert {"yt-dlp", "deno", "ffmpeg", "aria2c"} <= set(state.tools)


def test_save_load_roundtrip(mgr):
    state = AppState()
    state.download_path = "C:/custom"
    state.proxy_enabled = True
    state.download_tool = "aria2c"
    state.max_parallel  = 8
    state.theme_mode = "light"
    state.theme_light.accent_color = "123456"
    state.saved_themes["mine"] = NamedTheme(mode="light",
                                            config=ThemeConfig(bg_color="ABCDEF"))
    state.tool_versions["yt-dlp"] = VersionState(current="2025.01.01",
                                                 latest="2025.06.01", status="outdated")
    state.timeouts.thumbnail_meta = 44.0
    state.ytdlp.parameters.audio_only.state = True
    state.ytdlp.parameters.quality.value = "720p"
    state.ytdlp.parameters.subtitles.value = "auto"
    state.managed_overrides = ["ffmpeg", "ffprobe"]

    mgr.save(state)
    restored = mgr.load()

    assert restored.download_path == "C:/custom"
    assert restored.proxy_enabled is True
    assert restored.download_tool == "aria2c"
    assert restored.max_parallel == 8
    assert restored.theme_mode == "light"
    assert restored.theme_light.accent_color == "123456"
    assert restored.saved_themes["mine"].config.bg_color == "ABCDEF"
    assert restored.tool_versions["yt-dlp"].status == "outdated"
    assert restored.timeouts.thumbnail_meta == 44.0
    assert restored.ytdlp.parameters.audio_only.state is True
    assert restored.ytdlp.parameters.quality.value == "720p"
    assert restored.ytdlp.parameters.subtitles.value == "auto"
    assert restored.managed_overrides == ["ffmpeg", "ffprobe"]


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
    issue = mgr.load_issue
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
    assert mgr.load_issue is None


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

    assert mgr.load_issue is not None and mgr.load_issue.kind == "unreadable"
    mgr.save(state)
    assert cfg.read_text(encoding="utf-8") == original


def test_missing_file_is_not_an_issue(mgr):
    mgr.load()
    assert mgr.load_issue is None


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
    assert state.last_check_time == 0.0
    assert state.window == WindowConfig()


def test_interrupted_save_keeps_previous_config(mgr, monkeypatch):
    import managers.config_manager as config_manager_module
    state = AppState()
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
    state = mgr.load()
    assert state.tool_versions["yt-dlp"].current == "2024.1.1"
    assert state.tool_versions["ffprobe"].latest == "7.1"


def test_user_tool_overrides_survive_defaults_merge(mgr):
    """Пользовательский URL сохраняется, отсутствующие бинарники доезжают из дефолтов."""
    _write(mgr, {"tools": {
        "ffmpeg": {"version_url": "https://my.mirror/ver"},
        "deno": {"download_url": "https://my.mirror/deno-release"},
    }})
    state = mgr.load()
    assert state.ffmpeg.version_url == "https://my.mirror/ver"
    assert set(state.ffmpeg.binaries) == {"ffmpeg", "ffprobe"}
    assert state.deno.download_url == "https://my.mirror/deno-release"


def test_saved_binary_unknown_to_code_is_dropped(mgr):
    """ffplay из старого конфига больше не числится «отсутствующим» навсегда."""
    _write(mgr, {"tools": {"ffmpeg": {"binaries": {
        "ffplay": {"filename": "ffplay", "version_probe": {"args": ["-version"]}},
        "ffmpeg": {"filename": "ffmpeg", "version_probe": {"args": ["-version"]}},
    }}}})
    assert set(mgr.load().ffmpeg.binaries) == {"ffmpeg", "ffprobe"}


def test_version_probe_argv_roundtrip(mgr):
    state = AppState()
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


def test_current_format_roundtrip_is_lossless(mgr):
    """Характеризация формата v1 (как его пишут релизы 1.1.x): загрузка и
    сохранение не теряют и не меняют ни одного значения. Фикстура — реальный
    конфиг без личных путей; на ней же будет проверяться миграция схемы (3.1)."""
    fixture = Path(__file__).parent / "fixtures" / "config_v1.json"
    original = json.loads(fixture.read_text(encoding="utf-8"))
    shutil.copy(fixture, mgr.config_file)

    state = mgr.load()
    assert state.download_path == original["settings"]["download_path"]
    assert state.managed_overrides == original["settings"]["managed_overrides"]

    mgr.save(state)
    # Единственное осознанное отличие: ffplay больше не бинарник приложения (шаг 2.5).
    expected = json.loads(json.dumps(original))
    del expected["tools"]["ffmpeg"]["binaries"]["ffplay"]
    assert json.loads(Path(mgr.config_file).read_text(encoding="utf-8")) == expected
