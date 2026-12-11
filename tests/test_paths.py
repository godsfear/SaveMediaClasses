"""AppPaths: пути, которые должны работать и в dev, и в сборке flet build."""

import sys
import tomllib
from pathlib import Path

import paths as paths_module
from paths import AppPaths


def test_pyproject_is_found_next_to_code_not_exe(tmp_path):
    """В flet build app_dir — папка exe, а pyproject.toml лежит в app/ рядом с
    модулями. Версия для окна About должна читаться при любом app_dir."""
    with open(AppPaths(app_dir=tmp_path).pyproject, "rb") as f:
        assert tomllib.load(f)["project"]["version"]


def test_locale_is_found_next_to_code_not_exe(tmp_path):
    """Переводы тоже лежат в app/ рядом с кодом. Искать их у exe нельзя: в чистой
    установке там пусто (весь интерфейс без текста), в старой — устаревшая копия."""
    locale_dir = AppPaths(app_dir=tmp_path).locale_dir
    assert (locale_dir / "ru.json").is_file() and (locale_dir / "en.json").is_file()


# ── AppPaths.detect: где живут данные пользователя ───────────────────────────

def test_detect_dev_mode_uses_source_dir(monkeypatch):
    monkeypatch.setattr(AppPaths, "_flet_build_dir", staticmethod(lambda: None))
    monkeypatch.setattr(AppPaths, "_dir_writable", staticmethod(lambda _p: True))

    detected = AppPaths.detect()

    source_dir = Path(paths_module.__file__).resolve().parent
    assert detected.app_dir == source_dir
    assert detected.data_dir == source_dir


def test_detect_flet_build_uses_exe_dir(tmp_path, monkeypatch):
    """serious_python кладёт <exe_dir>\\site-packages в sys.path; рядом с exe —
    flutter_windows.dll. Данные должны жить там, а не в папке распаковки кода."""
    (tmp_path / "flutter_windows.dll").touch()
    monkeypatch.setattr(sys, "path", [str(tmp_path / "site-packages"), *sys.path])
    monkeypatch.setattr(AppPaths, "_dir_writable", staticmethod(lambda _p: True))

    detected = AppPaths.detect()

    assert detected.app_dir == tmp_path
    assert detected.data_dir == tmp_path


def test_detect_frozen_uses_executable_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "SaveMedia.exe"))
    monkeypatch.setattr(AppPaths, "_dir_writable", staticmethod(lambda _p: True))

    assert AppPaths.detect().app_dir == tmp_path


def test_detect_read_only_app_dir_falls_back_to_user_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "_flet_build_dir", staticmethod(lambda: None))
    monkeypatch.setattr(AppPaths, "_dir_writable", staticmethod(lambda _p: False))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

    detected = AppPaths.detect()

    assert detected.data_dir == AppPaths.user_data_dir()
    assert detected.config_file.parent == detected.data_dir


def test_detect_keeps_data_where_config_already_is(tmp_path, monkeypatch):
    """Первый запуск ушёл в профиль (папка программы не писалась) — потом запись
    разрешили: данные остаются в профиле, а не «пропадают» в пустой папке."""
    base, user = tmp_path / "app", tmp_path / "user"
    base.mkdir()
    user.mkdir()
    (user / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: user))
    assert AppPaths._choose_data_dir(base) == user

    (base / "config.json").write_text("{}", encoding="utf-8")   # портативный — приоритет
    assert AppPaths._choose_data_dir(base) == base


def test_detect_without_data_prefers_writable_app_dir(tmp_path, monkeypatch):
    base, user = tmp_path / "app", tmp_path / "user"
    base.mkdir()
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: user))
    assert AppPaths._choose_data_dir(base) == base
    monkeypatch.setattr(AppPaths, "_dir_writable", staticmethod(lambda p: p != base))
    assert AppPaths._choose_data_dir(base) == user
