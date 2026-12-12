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

def test_detect_dev_mode_uses_source_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: tmp_path / "user"))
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
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: tmp_path / "user"))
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
    (base / "torrents").mkdir()
    (base / "torrents" / "abc.torrent").write_bytes(b"t")
    monkeypatch.setattr(AppPaths, "_flet_build_dir", staticmethod(lambda: base))
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: user))
    monkeypatch.setattr(AppPaths, "dir_writable", staticmethod(lambda p: p != base))

    paths = AppPaths.detect().prepare()

    assert paths.data_dir == user and paths.data_moved_from == base
    assert sorted(p.name for p in user.iterdir()) == [
        "cache.json", "config.json", "copied-from.txt", "savemedia.db", "savemedia.db-wal",
        "torrents"]                                             # и сохранённые .torrent (12.1)
    assert (user / "torrents" / "abc.torrent").read_bytes() == b"t"
    assert (user / "savemedia.db-wal").read_bytes() == b"wal"
    assert (base / "config.json").exists()                      # исходные не трогаем
    assert AppPaths.detect().prepare().data_moved_from is None            # второй раз — уже в профиле


# ── Две папки данных (план 4, шаг 10.7) ───────────────────────────────────────

def _two_copies(tmp_path, monkeypatch, *, base_writable, copied_from=None,
                base_age=0, user_age=0, copied_age=None):
    """Портативная папка и профиль, оба с config.json; профиль — копия
    copied_from (по умолчанию — этой портативной). age — на сколько секунд
    данные старше «сейчас»; copied_age — когда сделана копия (время метки;
    по умолчанию — когда менялась старшая из папок)."""
    import os
    import time
    base, user = tmp_path / "app", tmp_path / "user"
    for folder, age in ((base, base_age), (user, user_age)):
        folder.mkdir()
        for name in ("config.json", "savemedia.db"):
            (folder / name).write_text("{}")
            os.utime(folder / name, (time.time() - age,) * 2)
    (user / "copied-from.txt").write_text(str(copied_from or base), encoding="utf-8")
    copied_age = max(base_age, user_age) if copied_age is None else copied_age
    os.utime(user / "copied-from.txt", (time.time() - copied_age,) * 2)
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
    assert AppPaths.detect().prepare().data_dir == user


def test_fresher_portable_copy_wins_when_it_is_writable(tmp_path, monkeypatch):
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True,
                             base_age=60, user_age=3 * 86400)
    assert AppPaths.detect().prepare().data_dir == base


def test_equal_copies_stay_in_the_profile(tmp_path, monkeypatch):
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True)
    paths = AppPaths.detect().prepare()
    assert paths.data_dir == user and paths.data_stale_from is None


def test_profile_of_another_installation_does_not_capture_a_portable_copy(tmp_path,
                                                                          monkeypatch):
    """%LOCALAPPDATA%\\savemediaclasses — общий для всех установок: копия
    другой установки (метка с другим путём) не забирает портативную."""
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True,
                             copied_from=tmp_path / "Program Files" / "SaveMedia",
                             base_age=3 * 86400, user_age=60)
    assert AppPaths.detect().prepare().data_dir == base


def test_fresher_but_read_only_portable_copy_is_reported(tmp_path, monkeypatch):
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=False,
                             base_age=60, user_age=3 * 86400)
    paths = AppPaths.detect().prepare()
    assert paths.data_dir == user and paths.data_stale_from == base


def test_stale_advice_works_even_after_the_profile_was_saved(tmp_path, monkeypatch):
    """Совет «разрешите запись и перезапустите» выполним: выход из сессии со
    старой копией записал профиль (он стал «свежее»), но портативная папка
    изменилась после копии — выбирается она, данные профиля откладываются в
    его backup и сообщение — один раз (план 5, шаг 12.3; R91)."""
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True,
                             base_age=3600, user_age=10, copied_age=86400)
    paths = AppPaths.detect().prepare()
    aside = paths.data_conflict_with
    assert paths.data_dir == base and aside is not None and aside.parent == user / "backup"
    assert sorted(p.name for p in aside.iterdir()) == ["config.json", "savemedia.db"]
    again = AppPaths.detect().prepare()                                  # сообщение — один раз
    assert again.data_dir == base and again.data_conflict_with is None


def test_stale_advice_without_profile_changes_switches_silently(tmp_path, monkeypatch):
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True,
                             base_age=3600, user_age=86400, copied_age=86400)
    paths = AppPaths.detect().prepare()
    assert paths.data_dir == base and paths.data_conflict_with is None


def _profile_without_settings(tmp_path, monkeypatch):
    """Портативная только для чтения с данными; в профиле — своя история без
    config.json (настройки сбросили удалением; или сессию убили до первого
    сохранения — тогда и своя -wal/-shm, R93)."""
    base, user = tmp_path / "app", tmp_path / "user"
    base.mkdir()
    user.mkdir()
    (base / "config.json").write_text("{}")
    (base / "savemedia.db").write_bytes(b"portable db")
    for name, data in (("savemedia.db", b"profile db"), ("savemedia.db-wal", b"profile wal"),
                       ("savemedia.db-shm", b"profile shm"), ("cache.json", b"profile cache")):
        (user / name).write_bytes(data)
    monkeypatch.setattr(AppPaths, "_flet_build_dir", staticmethod(lambda: base))
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: user))
    monkeypatch.setattr(AppPaths, "dir_writable", staticmethod(lambda p: p != base))
    return base, user


def test_copy_into_the_profile_sets_its_own_history_aside(tmp_path, monkeypatch):
    """R126: своя история профиля не затирается копией портативной, а
    откладывается в backup/replaced-<время> — старт сообщает куда; своя
    -wal/-shm не накатывается на скопированную базу (R93)."""
    base, user = _profile_without_settings(tmp_path, monkeypatch)
    paths = AppPaths.detect().prepare()
    assert paths.data_dir == user and paths.data_moved_from == base
    assert (user / "savemedia.db").read_bytes() == b"portable db"
    assert not (user / "savemedia.db-wal").exists() and not (user / "savemedia.db-shm").exists()
    aside = paths.data_replaced_to
    assert aside is not None and aside.parent == user / "backup"
    assert aside.name.startswith("replaced-")
    assert {p.name: p.read_bytes() for p in aside.iterdir()} == {
        "savemedia.db": b"profile db", "savemedia.db-wal": b"profile wal",
        "savemedia.db-shm": b"profile shm", "cache.json": b"profile cache"}
    s = __import__("i18n").Locale.load("ru")
    assert s.fmt("data_moved_aside", src=base, dst=user, aside=aside)


def test_empty_profile_copy_sets_nothing_aside(tmp_path, monkeypatch):
    base, user = _profile_without_settings(tmp_path, monkeypatch)
    for name in ("savemedia.db", "savemedia.db-wal", "savemedia.db-shm", "cache.json"):
        (user / name).unlink()
    paths = AppPaths.detect().prepare()
    assert paths.data_moved_from == base and paths.data_replaced_to is None
    assert not (user / "backup").exists()


def test_locked_profile_history_is_neither_set_aside_nor_overwritten(tmp_path, monkeypatch):
    """Базу профиля держит другой процесс (другая установка на том же профиле):
    отложить нельзя — значит и не копируем, профиль как есть."""
    base, user = _profile_without_settings(tmp_path, monkeypatch)
    real_replace = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(src).name == "savemedia.db" and Path(src).parent == user:
            raise PermissionError(13, "Процесс не может получить доступ к файлу", str(src))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    paths = AppPaths.detect().prepare()
    assert paths.data_moved_from is None and paths.data_replaced_to is None
    assert paths.data_copy_failed == base            # не молча (ревью фазы 14)
    assert (user / "savemedia.db").read_bytes() == b"profile db"
    assert (user / "cache.json").read_bytes() == b"profile cache"
    assert not (user / "config.json").exists()
    assert not (user / "backup").exists() or not any((user / "backup").iterdir())


def test_failed_copy_returns_the_profile_history(tmp_path, monkeypatch):
    """Копия после откладывания не удалась — отложенное возвращается: иначе
    история профиля молча исчезла бы (сообщения о копии нет)."""
    import shutil
    base, user = _profile_without_settings(tmp_path, monkeypatch)
    real_copy2 = shutil.copy2

    def copy2(src, dst, *args, **kwargs):
        if Path(src).name == "config.json":
            raise OSError(28, "No space left on device")
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copy2", copy2)
    paths = AppPaths.detect().prepare()
    assert paths.data_moved_from is None and paths.data_replaced_to is None
    assert (user / "savemedia.db").read_bytes() == b"profile db"
    assert (user / "savemedia.db-wal").read_bytes() == b"profile wal"
    assert (user / "cache.json").read_bytes() == b"profile cache"
    assert sorted(p.name for p in user.iterdir() if p.is_file()) == [
        "cache.json", "savemedia.db", "savemedia.db-shm", "savemedia.db-wal"]


@pytest.mark.parametrize("mark", ["other-folder", "no-mark"])
def test_read_only_portable_and_a_profile_of_another_folder(tmp_path, monkeypatch, mark):
    """Портативная только для чтения, в профиле — копия ДРУГОЙ папки: данные
    чужой установки — сообщение с путями обеих (R94). Профиль без метки —
    копия 1.6.0–1.7.0 — без сообщения."""
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=False,
                             copied_from=tmp_path / "Program Files" / "SaveMedia")
    if mark == "no-mark":
        (user / "copied-from.txt").unlink()
    paths = AppPaths.detect().prepare()
    assert paths.data_dir == user
    assert paths.data_foreign_from == (base if mark == "other-folder" else None)


def test_tools_next_to_the_program_are_found_after_data_moved(tmp_path):
    """Данные ушли в профиль — инструменты остались в <программа>\\tools:
    они находятся (только чтение), а не скачиваются заново (R95)."""
    from types import SimpleNamespace

    from managers.tool_resolver import ToolOrigin, ToolResolver
    app_dir, data = tmp_path / "app", tmp_path / "profile"
    (app_dir / "tools").mkdir(parents=True)
    exe = app_dir / "tools" / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp")
    exe.write_bytes(b"x")
    resolver = ToolResolver(SimpleNamespace(app_dir=app_dir, tools_dir=data / "tools"))
    location = resolver.managed("yt-dlp")
    assert location.origin == ToolOrigin.MANAGED and location.path == str(exe)
    assert str(app_dir / "tools") in resolver.process_env()["PATH"].split(os.pathsep)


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


def test_moved_aside_and_saved_torrent_folders_are_not_committed():
    """В режиме из исходников папка данных — корень репозитория: отложенная
    база истории и сохранённые .torrent не должны попасть в git (R118)."""
    root = Path(__file__).resolve().parent.parent
    ignored = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/backup/" in ignored and "/torrents/" in ignored


# ── Папка данных (план 6, шаг 14.4) ───────────────────────────────────────────

def test_detect_only_chooses_and_prepare_copies(tmp_path, monkeypatch):
    """Выбор (detect) — без побочных эффектов: копия в профиль, откладывание
    конфликта — в prepare(), после мьютекса экземпляра (R129)."""
    base, user = tmp_path / "app", tmp_path / "user"
    base.mkdir()
    (base / "config.json").write_text("{}")
    monkeypatch.setattr(AppPaths, "_flet_build_dir", staticmethod(lambda: base))
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: user))
    monkeypatch.setattr(AppPaths, "dir_writable", staticmethod(lambda p: p != base))
    chosen = AppPaths.detect()
    assert chosen.data_dir == user and not user.exists()
    prepared = chosen.prepare()
    assert prepared.data_moved_from == base and (user / "config.json").exists()
    assert prepared.app_dir == chosen.app_dir and prepared.data_dir == chosen.data_dir


def test_main_takes_the_instance_lock_before_preparing_data():
    """main.py: выбор → Locale (её зовёт ветка второго экземпляра) → мьютекс
    по папке данных → подготовка (копия) → лог. Второй экземпляр выходит до
    копирования (R129, R117)."""
    source = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    order = [source.index(call) for call in (
        "AppPaths.detect()", "Locale.configure(paths)", "single_instance.acquire(",
        "paths.prepare()", "configure_logging(")]
    assert order == sorted(order)


@pytest.mark.skipif(os.name != "nt", reason="мьютекс экземпляра — Windows")
def test_two_simultaneous_first_starts_copy_the_data_once(tmp_path):
    """Двойной щелчок при первом старте после того, как портативная стала
    только для чтения: копирует один, второй выходит как второй экземпляр."""
    import subprocess
    base, user = tmp_path / "app", tmp_path / "user"
    base.mkdir()
    (base / "config.json").write_text("{}")
    (base / "savemedia.db").write_bytes(os.urandom(50 * 1024 * 1024))
    go = tmp_path / "go"
    script = tmp_path / "start.py"
    script.write_text(f"""
import os, sys, time
sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})
from pathlib import Path
import single_instance
from paths import AppPaths
base, user, go = Path({str(base)!r}), Path({str(user)!r}), Path({str(go)!r})
AppPaths._flet_build_dir = staticmethod(lambda: base)
AppPaths.user_data_dir = staticmethod(lambda: user)
real_writable = AppPaths.dir_writable
AppPaths.dir_writable = staticmethod(lambda p: p != base and real_writable(p))
while not go.exists():
    time.sleep(0.005)
paths = AppPaths.detect()
if not single_instance.acquire(single_instance.mutex_name(paths.data_dir)):
    print("second")
    sys.exit(0)
paths = paths.prepare()
print("first", paths.data_moved_from is not None)
time.sleep(1.5)
""", encoding="utf-8")
    procs = [subprocess.Popen([sys.executable, "-I", str(script)], stdout=subprocess.PIPE,
                              text=True) for _ in range(2)]
    go.write_text("")
    outputs = sorted(p.communicate(timeout=60)[0].strip() for p in procs)
    assert outputs == ["first True", "second"]
    assert (user / "config.json").exists()
    assert (user / "savemedia.db").stat().st_size == (base / "savemedia.db").stat().st_size
    assert not list(user.glob("*.copying"))


def test_concurrent_write_probes_never_report_read_only(tmp_path):
    """Проба записи с общим именем: две одновременные давали ложное «только
    для чтения» — второй старт мог выбрать другую папку данных (R129)."""
    import threading
    failures = []

    def probe():
        for _ in range(500):
            if not AppPaths.dir_writable(tmp_path):
                failures.append(1)

    threads = [threading.Thread(target=probe) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failures == [] and list(tmp_path.iterdir()) == []


def _read_only(path):
    import stat
    os.chmod(path, stat.S_IREAD)


def _writable(path):
    import stat
    return bool(os.stat(path).st_mode & stat.S_IWRITE)


def test_copy_does_not_carry_the_read_only_attribute(tmp_path, monkeypatch):
    """R135: файлы с атрибутом «только чтение» (CD, ISO, attrib +R) — копия в
    профиле записываемая: иначе не сохранялись бы настройки и история."""
    base, user = tmp_path / "app", tmp_path / "user"
    base.mkdir()
    for name in ("config.json", "cache.json", "savemedia.db"):
        (base / name).write_text("{}")
        _read_only(base / name)
    (base / "torrents").mkdir()
    (base / "torrents" / "aa.torrent").write_bytes(b"t")
    _read_only(base / "torrents" / "aa.torrent")
    monkeypatch.setattr(AppPaths, "_flet_build_dir", staticmethod(lambda: base))
    monkeypatch.setattr(AppPaths, "user_data_dir", staticmethod(lambda: user))
    monkeypatch.setattr(AppPaths, "dir_writable", staticmethod(lambda p: p != base))
    AppPaths.detect().prepare()
    for path in (user / "config.json", user / "cache.json", user / "savemedia.db",
                 user / "torrents" / "aa.torrent"):
        assert _writable(path), path


def test_profile_copied_by_an_earlier_release_is_made_writable(tmp_path, monkeypatch):
    """Профиль, скопированный 1.7.1–1.9.0 вместе с атрибутом, лечится при
    старте; устаревший .copying с атрибутом не мешает следующей копии."""
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=False)
    _read_only(user / "config.json")
    _read_only(user / "savemedia.db")
    AppPaths.detect().prepare()
    assert _writable(user / "config.json") and _writable(user / "savemedia.db")

    (user / "config.json").unlink()
    (user / "config.json.copying").write_text("old")
    _read_only(user / "config.json.copying")
    paths = AppPaths.detect().prepare()
    assert paths.data_moved_from == base and (user / "config.json").exists()
    assert not (user / "config.json.copying").exists()


def test_conflict_with_a_locked_database_moves_nothing(tmp_path, monkeypatch):
    """R136: базу профиля держит другой процесс — откладывания нет вовсе
    (раньше настройки уходили в одну conflict-…, база — в другую), метка на
    месте: при следующем старте попытка повторится."""
    base, user = _two_copies(tmp_path, monkeypatch, base_writable=True,
                             base_age=3600, user_age=10, copied_age=86400)
    real_replace = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(src).name == "savemedia.db" and Path(src).parent == user:
            raise PermissionError(13, "Процесс не может получить доступ к файлу", str(src))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    paths = AppPaths.detect().prepare()
    assert paths.data_dir == base and paths.data_conflict_with is None
    assert sorted(p.name for p in user.iterdir() if p.is_file()) == [
        "config.json", "copied-from.txt", "savemedia.db"]


@pytest.mark.skipif(os.name != "nt", reason="junction — Windows")
def test_copy_mark_written_through_a_junction_is_recognised(tmp_path, monkeypatch):
    """R137: копию сделали, когда программа запускалась через junction, — по
    настоящему пути профиль узнаётся как копия (и наоборот), как у мьютекса."""
    import subprocess
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)], check=True,
                   capture_output=True)
    user = tmp_path / "user"
    user.mkdir()
    (user / "copied-from.txt").write_text(str(link), encoding="utf-8")
    assert AppPaths._copy_of(user, real)
    (user / "copied-from.txt").write_text(str(real), encoding="utf-8")
    assert AppPaths._copy_of(user, link)


def test_copy_mark_on_an_unreachable_share_does_not_touch_the_network(tmp_path, monkeypatch):
    """Метка с UNC-путём другой установки: сравнение без обращения к сети
    (realpath ждал бы тайм-аут SMB на каждом старте)."""
    user = tmp_path / "user"
    user.mkdir()
    (user / "copied-from.txt").write_text(r"\\unreachable-host\share\SaveMedia",
                                          encoding="utf-8")

    def no_network(path, *args, **kwargs):
        raise AssertionError(f"realpath({path!r})")

    monkeypatch.setattr(os.path, "realpath", no_network)
    assert not AppPaths._copy_of(user, tmp_path / "app")


def test_tests_never_detect_the_real_data_folder():
    """R145: общая настройка тестов не вызывает AppPaths.detect() — он выбирал
    бы настоящий профиль пользователя и мог отложить его данные."""
    from i18n import Locale
    root = Path(__file__).resolve().parent.parent
    assert Locale._paths.app_dir == root
    assert Locale._paths.data_dir is not None and Locale._paths.data_dir != root


def test_failed_copy_keeps_the_profile_cache_and_is_reported(tmp_path, monkeypatch):
    """Ревью фазы 14: в профиле только свой cache.json (истории нет — нечего
    откладывать): копия его не затирает, а сбой копии не удаляет; о сбое
    старт сообщает."""
    import shutil
    base, user = _profile_without_settings(tmp_path, monkeypatch)
    for name in ("savemedia.db", "savemedia.db-wal", "savemedia.db-shm"):
        (user / name).unlink()
    (base / "cache.json").write_bytes(b"portable cache")
    real_copy2 = shutil.copy2

    def copy2(src, dst, *args, **kwargs):
        if Path(src).name == "config.json":
            raise OSError(28, "No space left on device")
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copy2", copy2)
    paths = AppPaths.detect().prepare()
    assert paths.data_copy_failed == base and paths.data_moved_from is None
    assert (user / "cache.json").read_bytes() == b"profile cache"
    s = __import__("i18n").Locale.load("ru")
    assert s.fmt("data_copy_failed", src=base, dst=user)


def test_write_probe_left_behind_by_a_busy_file_is_removed(tmp_path, monkeypatch):
    """Ревью фазы 14: проба, которую не удалось удалить сразу (антивирус
    держит новый файл), не остаётся мусором с уникальным именем."""
    real_unlink = Path.unlink
    calls = {"n": 0}

    def unlink(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(13, "busy", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    AppPaths.dir_writable(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_downloads_folder_pointing_at_the_profile_root_is_not_the_default(monkeypatch, tmp_path):
    """«Загрузки» по ошибке перенесены в корень профиля («Расположение» →
    родительская папка): по умолчанию — ~\\Downloads, а не корень (R143)."""
    home = tmp_path / "me"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(paths_module, "_known_downloads_folder", lambda: str(home))
    assert paths_module.known_downloads_dir() == os.path.join(str(home), "Downloads")
    monkeypatch.setattr(paths_module, "_known_downloads_folder", lambda: "D:\\Moved\\Downloads")
    assert paths_module.known_downloads_dir() == "D:\\Moved\\Downloads"
