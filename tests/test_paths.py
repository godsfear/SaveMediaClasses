"""AppPaths: пути, которые должны работать и в dev, и в сборке flet build."""

import os
import sys
import tomllib
from pathlib import Path

import pytest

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
    monkeypatch.setattr(AppPaths, "dir_writable", staticmethod(lambda _p: True))

    detected = AppPaths.detect()

    source_dir = Path(paths_module.__file__).resolve().parent
    assert detected.app_dir == source_dir
    assert detected.data_dir == source_dir


def test_detect_flet_build_uses_exe_dir(tmp_path, monkeypatch):
    """serious_python кладёт <exe_dir>\\site-packages в sys.path; рядом с exe —
    flutter_windows.dll. Данные должны жить там, а не в папке распаковки кода."""
    (tmp_path / "flutter_windows.dll").touch()
    monkeypatch.setattr(sys, "path", [str(tmp_path / "site-packages"), *sys.path])
    monkeypatch.setattr(AppPaths, "dir_writable", staticmethod(lambda _p: True))

    detected = AppPaths.detect()

    assert detected.app_dir == tmp_path
    assert detected.data_dir == tmp_path


def test_detect_read_only_app_dir_falls_back_to_user_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "_flet_build_dir", staticmethod(lambda: None))
    monkeypatch.setattr(AppPaths, "dir_writable", staticmethod(lambda _p: False))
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
    monkeypatch.setattr(AppPaths, "dir_writable", staticmethod(lambda p: p != base))
    assert AppPaths._choose_data_dir(base) == user


def test_read_only_portable_data_is_copied_to_the_profile(tmp_path, monkeypatch):
    """Портативная папка стала только для чтения (перенос в Program Files,
    права): настройки и история копируются в профиль один раз, исходные
    остаются, а старт сообщает, откуда и куда (план 3, шаг 8.8)."""
    base, user = tmp_path / "app", tmp_path / "user"
    base.mkdir()
    for name, data in (("config.json", b"{}"), ("cache.json", b"{}"),
                       ("savemedia.db", b"db"), ("savemedia.db-wal", b"wal")):
        (base / name).write_bytes(data)
    monkeypatch.setattr(AppPaths, "_flet_build_dir", staticmethod(lambda: base))
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: user))
    monkeypatch.setattr(AppPaths, "dir_writable", staticmethod(lambda p: p != base))

    paths = AppPaths.detect()

    assert paths.data_dir == user and paths.data_moved_from == base
    assert sorted(p.name for p in user.iterdir()) == [
        "cache.json", "config.json", "copied-from.txt", "savemedia.db", "savemedia.db-wal"]
    assert (user / "savemedia.db-wal").read_bytes() == b"wal"
    assert (base / "config.json").exists()                      # исходные не трогаем
    assert AppPaths.detect().data_moved_from is None            # второй раз — уже в профиле


# ── Две папки данных (план 4, шаг 10.7) ───────────────────────────────────────

def _two_copies(tmp_path, monkeypatch, *, base_writable, copied_from=None,
                base_age=0, user_age=0):
    """Портативная папка и профиль, оба с config.json; профиль — копия
    copied_from (по умолчанию — этой портативной). age — на сколько секунд
    данные старше «сейчас»."""
    import os
    import time
    base, user = tmp_path / "app", tmp_path / "user"
    for folder, age in ((base, base_age), (user, user_age)):
        folder.mkdir()
        for name in ("config.json", "savemedia.db"):
            (folder / name).write_text("{}")
            os.utime(folder / name, (time.time() - age,) * 2)
    (user / "copied-from.txt").write_text(str(copied_from or base), encoding="utf-8")
    monkeypatch.setattr(AppPaths, "_flet_build_dir", staticmethod(lambda: base))
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: user))
    monkeypatch.setattr(AppPaths, "dir_writable",
                        staticmethod(lambda p: base_writable or p != base))
    return base, user


def test_portable_folder_writable_again_does_not_roll_data_back(tmp_path, monkeypatch):
    """Данные ушли в профиль, пока папка была только для чтения, и там жили
    дальше — снова записываемая портативная папка со старой копией не
    перехватывает их (раньше — молча; R54)."""
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True,
                             base_age=3 * 86400, user_age=60)
    assert AppPaths.detect().data_dir == user


def test_fresher_portable_copy_wins_when_it_is_writable(tmp_path, monkeypatch):
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True,
                             base_age=60, user_age=3 * 86400)
    assert AppPaths.detect().data_dir == base


def test_equal_copies_stay_in_the_profile(tmp_path, monkeypatch):
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True)
    paths = AppPaths.detect()
    assert paths.data_dir == user and paths.data_stale_from is None


def test_profile_of_another_installation_does_not_capture_a_portable_copy(tmp_path,
                                                                          monkeypatch):
    """%LOCALAPPDATA%\\savemediaclasses — общий для всех установок: копия
    другой установки (метка с другим путём) не забирает портативную."""
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True,
                             copied_from=tmp_path / "Program Files" / "SaveMedia",
                             base_age=3 * 86400, user_age=60)
    assert AppPaths.detect().data_dir == base


def test_fresher_but_read_only_portable_copy_is_reported(tmp_path, monkeypatch):
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=False,
                             base_age=60, user_age=3 * 86400)
    paths = AppPaths.detect()
    assert paths.data_dir == user and paths.data_stale_from == base


@pytest.mark.skipif(os.name != "nt", reason="известные папки — Windows")
def test_default_download_folder_follows_a_moved_downloads_folder():
    """«Загрузки» перенесены на другой диск — по умолчанию туда, а не в
    %USERPROFILE%\\Downloads (R73): путь Windows для FOLDERID_Downloads."""
    from paths import DEFAULT_DOWNLOAD_PATH, known_downloads_dir
    assert DEFAULT_DOWNLOAD_PATH == known_downloads_dir()
    assert os.path.isabs(DEFAULT_DOWNLOAD_PATH)


def test_default_download_folder_falls_back_to_the_profile(monkeypatch):
    monkeypatch.setattr(paths_module.os, "name", "posix")
    assert paths_module.known_downloads_dir() == os.path.join(os.path.expanduser("~"), "Downloads")


def test_local_build_does_not_pack_moved_aside_user_files():
    """backup/ (испорченные config и база) — данные пользователя: локальная
    сборка из рабочей папки их не упаковывает (R82)."""
    root = Path(__file__).resolve().parent.parent
    exclude = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))[
        "tool"]["flet"]["app"]["exclude"]
    assert "backup" in exclude
