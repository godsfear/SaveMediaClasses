"""Самообновление SaveMedia: разбор релиза, сравнение версий, распаковка, скрипт установки."""

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from managers.app_updater import (
    ASSET_NAME, EXE_NAME, app_release, build_install_script, can_self_update,
    extract_app, is_newer,
)
from managers.infra.github import parse_release as github_release


def parse_release(data):
    """Ответ GitHub → AppRelease тем же путём, что fetch_latest (infra/github)."""
    return app_release(github_release(data))


def test_parse_release_picks_windows_asset_and_strips_v():
    rel = parse_release({
        "tag_name": "v1.2.0", "html_url": "https://github.com/x/releases/tag/v1.2.0",
        "assets": [{"name": "other.zip", "browser_download_url": "https://x/other.zip"},
                   {"name": ASSET_NAME, "browser_download_url": "https://x/win.zip"},
                   {"name": ASSET_NAME + ".sha256", "browser_download_url": "https://x/h"}],
    })
    assert (rel.version, rel.asset_url) == ("1.2.0", "https://x/win.zip")
    assert parse_release({"tag_name": "v1.2.0", "assets": []}).asset_url == ""
    assert parse_release({}) is None


@pytest.mark.parametrize("current,latest,expected", [
    ("1.0.0", "1.0.1", True),
    ("1.0.0", "1.0.0", False),
    ("1.2.0", "1.1.9", False),     # локальная сборка новее релиза — не откатываем
    ("", "1.0.1", False),          # версия неизвестна — не предлагаем
])
def test_is_newer(current, latest, expected):
    assert is_newer(current, latest) is expected


def test_extract_app_finds_exe_inside_release_folder(tmp_path):
    zip_path = tmp_path / ASSET_NAME
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(f"SaveMedia/{EXE_NAME}", b"exe")
        zf.writestr("SaveMedia/app/main.pyc", b"code")
    assert extract_app(zip_path, tmp_path / "new") == tmp_path / "new" / "SaveMedia"

    broken = tmp_path / "broken.zip"
    with zipfile.ZipFile(broken, "w") as zf:
        zf.writestr("readme.txt", b"")
    with pytest.raises(RuntimeError):
        extract_app(broken, tmp_path / "broken")


def test_self_update_needs_windows_build_folder(tmp_path, monkeypatch):
    import managers.app_updater as app_updater
    monkeypatch.setattr(app_updater, "_elevated", lambda: False)   # CI — без UAC
    paths = SimpleNamespace(app_dir=tmp_path, dir_writable=lambda path: True)
    assert not can_self_update(paths)              # запуск из исходников: exe рядом нет
    (tmp_path / EXE_NAME).write_bytes(b"exe")
    assert can_self_update(paths) is (sys.platform == "win32")


def _run_installer(tmp_path, monkeypatch, new, install, *, pid, retries=10, ack=True,
                   ready=True, temp=None, env=None):
    """Прогон установщика той же командой и окружением, что в start_install
    (prepare_install), но синхронно: тест ждёт конца скрипта. ack/ready — новая
    версия отметилась «жива» и «готова» (в тестах exe — whoami: отметки ставит
    тест). temp — рабочая папка скрипта (%TEMP%), env — замены окружения."""
    import managers.app_updater as app_updater
    temp = temp or tmp_path / "temp ’x [1] & $a"
    monkeypatch.setattr(app_updater.tempfile, "gettempdir", lambda: str(temp))
    Path(temp).mkdir(exist_ok=True)
    marker = tmp_path / "update_failed.json"
    release = app_updater.DownloadedRelease(work=new.parent.parent, app_dir=new)
    launch = app_updater.prepare_install(release, install, marker, pid=pid, retries=retries,
                                         ack_timeout=30, ready_timeout=20)
    launch.env.update(env or {})
    if ack:
        Path(launch.env["SAVEMEDIA_UPD_ACK"]).write_text("started")
    if ack and ready:       # «готова» ставит только живая версия
        Path(launch.env["SAVEMEDIA_UPD_ACK"] + ".ready").write_text("ready")
    assert len(subprocess.list2cmdline(launch.argv)) < 32_000      # лимит командной строки
    assert str(install) not in app_updater.build_install_script()  # путей в тексте нет
    done = subprocess.run(launch.argv, env=launch.env, cwd=launch.cwd,
                          capture_output=True, text=True, timeout=180)
    return done, marker, launch


def _prepare_trees(tmp_path):
    # Апострофы ’ ‘ (PowerShell считает их кавычками), [ ], пробел и кириллица.
    install = tmp_path / "Mike’s ‘Apps’ [x] Программы" / "SaveMedia"
    work = tmp_path / "temp ’x [1] & $a" / "SaveMedia-update-abc"
    new = work / "new" / "SaveMedia"
    harmless_exe = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
    for root in (install, new):
        (root / "app").mkdir(parents=True)
        shutil.copy(harmless_exe, root / EXE_NAME)
    (install / "app" / "main.pyc").write_bytes(b"old")
    (new / "app" / "main.pyc").write_bytes(b"new")
    return install, work, new


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
def test_install_script_updates_program_and_keeps_user_data(tmp_path, monkeypatch):
    """Настоящий прогон: ждёт выхода процесса, копирует поверх, не трогает данные
    пользователя и лишние файлы, убирает временную папку, отмечает старт."""
    install, work, new = _prepare_trees(tmp_path)
    # Тот же размер и время записи (точно, до наносекунд): robocopy считает такие
    # файлы Same/Modified и пропускает (так падал CI) — установка обязана перезаписать.
    old_stat = (install / "app" / "main.pyc").stat()
    os.utime(new / "app" / "main.pyc", ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    (install / "config.json").write_bytes(b"user config")
    (install / "savemedia.db").write_bytes(b"user db")
    (new / "config.json").write_bytes(b"default config")     # окажись дефолт в архиве
    (new / "app" / "config.json").write_bytes(b"package data")  # то же имя глубже — копируется
    (install / "tools").mkdir()
    (install / "tools" / "yt-dlp.exe").write_bytes(b"user tool")
    (install / "old-only.dll").write_bytes(b"stale")           # не из списка — не удаляется
    (install / "app" / "removed.pyc").write_bytes(b"gone")     # из списка прежней — удаляется
    _file_list(install, ["SaveMedia.exe", "app/main.pyc", "app/removed.pyc"])
    _file_list(new, ["SaveMedia.exe", "app/main.pyc", "app/config.json", "config.json"])

    app = subprocess.Popen(["powershell", "-NoProfile", "-Command", "Start-Sleep -Milliseconds 800"])
    done, marker, launch = _run_installer(tmp_path, monkeypatch, new, install, pid=app.pid)

    assert done.returncode == 0, done.stdout + done.stderr
    assert app.poll() is not None                              # дождался выхода приложения
    assert (install / "app" / "main.pyc").read_bytes() == b"new"
    assert (install / "app" / "config.json").read_bytes() == b"package data"
    assert (install / "config.json").read_bytes() == b"user config"
    assert (install / "savemedia.db").read_bytes() == b"user db"
    assert (install / "tools" / "yt-dlp.exe").read_bytes() == b"user tool"
    assert (install / "old-only.dll").exists()
    assert not (install / "app" / "removed.pyc").exists()      # по списку прежней версии
    assert not work.exists()                                   # вместе с флагом «started»
    assert not marker.exists()                                 # успех — без метки


def _file_list(root, rels):
    """SaveMedia.files — список файлов релиза (его пишет CI в архив)."""
    (root / "SaveMedia.files").write_text(
        "\n".join(rel.replace("/", "\\") for rel in rels), encoding="utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
def test_update_removes_only_what_the_previous_release_shipped(tmp_path, monkeypatch):
    """Чужое в папках data, Lib и т.п. (папка установки общая) — остаётся;
    файл прежнего релиза, которого нет в новом, удаляется, опустевшие папки
    (и __pycache__) — тоже; переименование только регистром — не удаление
    (план 5, шаг 12.2; R89)."""
    install, work, new = _prepare_trees(tmp_path)
    for rel, data in {"data/photo.jpg": b"user", "Lib/other_app.py": b"other",
                      "Lib/oldpkg/__init__.py": b"old", "Lib/oldpkg/__pycache__/x.pyc": b"c",
                      "app/Foo.py": b"old foo"}.items():
        (install / rel).parent.mkdir(parents=True, exist_ok=True)
        (install / rel).write_bytes(data)
    (new / "app" / "foo.py").write_bytes(b"new foo")
    _file_list(install, ["SaveMedia.exe", "app/main.pyc", "Lib/oldpkg/__init__.py", "app/Foo.py"])
    _file_list(new, ["SaveMedia.exe", "app/main.pyc", "app/foo.py"])
    done, marker, _ = _run_installer(tmp_path, monkeypatch, new, install, pid=999999)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (install / "data" / "photo.jpg").read_bytes() == b"user"
    assert (install / "Lib" / "other_app.py").read_bytes() == b"other"
    assert not (install / "Lib" / "oldpkg").exists()
    assert (install / "app" / "foo.py").read_bytes() == b"new foo"
    assert not marker.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
def test_folder_emptied_by_the_list_keeps_files_of_the_new_release(tmp_path, monkeypatch):
    """Папка, в которой после удаления по списку остался только __pycache__,
    не удаляется, если в нём файлы нового релиза (ревью фазы 12)."""
    install, work, new = _prepare_trees(tmp_path)
    (install / "pkg").mkdir()
    (install / "pkg" / "a.py").write_bytes(b"old")
    (new / "pkg" / "__pycache__").mkdir(parents=True)
    (new / "pkg" / "__pycache__" / "x.pyc").write_bytes(b"new")
    _file_list(install, ["SaveMedia.exe", "app/main.pyc", "pkg/a.py"])
    _file_list(new, ["SaveMedia.exe", "app/main.pyc", "pkg/__pycache__/x.pyc"])
    done, _marker, _ = _run_installer(tmp_path, monkeypatch, new, install, pid=999999)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (install / "pkg" / "a.py").exists()
    assert (install / "pkg" / "__pycache__" / "x.pyc").read_bytes() == b"new"


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
@pytest.mark.parametrize("lists", ["no-old-list", "no-new-list"])
def test_without_both_file_lists_nothing_is_removed(tmp_path, monkeypatch, lists):
    install, work, new = _prepare_trees(tmp_path)
    (install / "app" / "removed.pyc").write_bytes(b"stays")
    if lists == "no-new-list":
        _file_list(install, ["SaveMedia.exe", "app/main.pyc", "app/removed.pyc"])
    else:
        _file_list(new, ["SaveMedia.exe", "app/main.pyc"])
    done, _marker, _ = _run_installer(tmp_path, monkeypatch, new, install, pid=999999)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (install / "app" / "removed.pyc").read_bytes() == b"stays"


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
def test_rollback_restores_files_removed_by_the_list(tmp_path, monkeypatch):
    """Новая версия не стартовала — удалённое по списку возвращается вместе со
    старым списком."""
    install, work, new = _prepare_trees(tmp_path)
    (install / "app" / "removed.pyc").write_bytes(b"gone")
    _file_list(install, ["SaveMedia.exe", "app/main.pyc", "app/removed.pyc"])
    _file_list(new, ["SaveMedia.exe", "app/main.pyc"])
    old_list = (install / "SaveMedia.files").read_bytes()
    done, marker, _ = _run_installer(tmp_path, monkeypatch, new, install, pid=999999,
                                     ack=False, ready=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (install / "app" / "removed.pyc").read_bytes() == b"gone"
    assert (install / "SaveMedia.files").read_bytes() == old_list
    assert (install / "app" / "main.pyc").read_bytes() == b"old"


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
@pytest.mark.parametrize("case", ["exits-before-ready", "never-ready", "second-instance"])
def test_new_version_must_report_ready_after_its_window(tmp_path, monkeypatch, case):
    """Отметка «жива» ставится до инициализации, «готова» — после показа окна:
    падение между ними и зависание до окна откатываются; второй экземпляр
    (вышел, отметив «готова») — нет (R120)."""
    install, work, new = _prepare_trees(tmp_path)
    env = {}
    if case == "never-ready":
        for root in (install, new):          # «приложение» живёт ~5 с и молчит
            (root / "hang.cmd").write_text("@ping -n 6 127.0.0.1 >nul\r\n", encoding="ascii")
        env = {"SAVEMEDIA_UPD_EXE": "hang.cmd", "SAVEMEDIA_UPD_READY_TIMEOUT": "2"}
    done, marker, _ = _run_installer(tmp_path, monkeypatch, new, install, pid=999999,
                                     ready=(case == "second-instance"), env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    if case == "second-instance":
        assert (install / "app" / "main.pyc").read_bytes() == b"new" and not marker.exists()
        assert not work.exists()
    else:
        assert (install / "app" / "main.pyc").read_bytes() == b"old"
        assert json.loads(marker.read_text(encoding="utf-8-sig"))["code"] == "not_started"


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy + subst")
def test_install_into_the_root_of_the_temp_drive(tmp_path, monkeypatch):
    """Корень диска, на котором и рабочая папка скрипта: «X:\\» не должен
    превратиться в «X:» (текущая папка диска) — R106."""
    import string
    # Диск, оставленный прерванным прошлым прогоном (временная папка pytest), — снять.
    listed = subprocess.run(["subst"], capture_output=True, text=True).stdout
    for line in listed.splitlines():
        drive, _, target = line.partition("=>")
        if "pytest-of-" in target and target.strip().endswith("\\drive"):
            subprocess.run(["subst", drive.strip()[:2], "/D"], check=False)
    letter = next((f"{c}:" for c in reversed(string.ascii_uppercase[3:])
                   if not os.path.exists(f"{c}:\\")), None)
    if letter is None:
        pytest.skip("нет свободной буквы диска")
    base = tmp_path / "drive"
    base.mkdir()
    subprocess.run(["subst", letter, str(base)], check=True)
    try:
        root = Path(letter + "\\")
        harmless_exe = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
        new = root / "temp" / "SaveMedia-update-abc" / "new" / "SaveMedia"
        for folder in (root, new):
            (folder / "app").mkdir(parents=True, exist_ok=True)
            shutil.copy(harmless_exe, folder / EXE_NAME)
        (root / "app" / "main.pyc").write_bytes(b"old")
        (new / "app" / "main.pyc").write_bytes(b"new")
        done, marker, _ = _run_installer(tmp_path, monkeypatch, new, root, pid=999999,
                                         temp=root / "temp")
        assert done.returncode == 0, done.stdout + done.stderr
        assert (root / "app" / "main.pyc").read_bytes() == b"new"
        assert not (root / "temp" / "app").exists()
    finally:
        subprocess.run(["subst", letter, "/D"], check=False)


def _hold(path, share):
    """Открыть файл с заданным режимом общего доступа (как занятая DLL)."""
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(str(path), 0x80000000, share, None, 3, 0, None)
    return lambda: kernel32.CloseHandle(ctypes.c_void_p(handle))


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
@pytest.mark.parametrize("share,expected_code", [
    (1, "robocopy"),    # чтение разрешено: копия снята, robocopy не смог записать (≥ 8)
    (0, "error"),       # монопольно: не снять даже копию — установка прервана до копирования
])
def test_failed_copy_rolls_back_and_leaves_marker(tmp_path, monkeypatch, share, expected_code):
    """Сбой установки: прежние файлы возвращены, добавленные удалены, метка с
    кодом и логом — приложение покажет её при следующем старте."""
    import managers.app_updater as app_updater
    install, work, new = _prepare_trees(tmp_path)
    (new / "app" / "added.pyc").write_bytes(b"added")
    (install / "app" / "locked.pyd").write_bytes(b"old locked")
    (new / "app" / "locked.pyd").write_bytes(b"new locked")
    release = _hold(install / "app" / "locked.pyd", share)
    try:
        done, marker, _launch = _run_installer(tmp_path, monkeypatch, new, install,
                                               pid=999999, retries=0)
    finally:
        release()

    assert done.returncode == 0, done.stdout + done.stderr
    assert (install / "app" / "main.pyc").read_bytes() == b"old"    # откат
    assert (install / "app" / "locked.pyd").read_bytes() == b"old locked"
    assert not (install / "app" / "added.pyc").exists()             # добавленное убрано
    failure = app_updater.take_update_failure(SimpleNamespace(update_marker=marker))
    if expected_code == "robocopy":
        assert failure["code"] >= 8 and failure["log"].endswith("SaveMedia-update.log")
    else:
        assert failure["code"] == "error"
        assert failure["log"].endswith("SaveMedia-update-transcript.log")
    assert app_updater.take_update_failure(SimpleNamespace(update_marker=marker)) is None


def test_installer_and_relaunched_app_get_clean_environment(tmp_path, monkeypatch):
    """Перезапущенный exe наследует окружение установщика. Хост flet берёт
    FLET_DART_BRIDGE_PORT из унаследованного окружения — с портом закрытого
    приложения окно новой версии не появлялось. Пути — только в SAVEMEDIA_UPD_*
    (скрипт их удаляет перед перезапуском)."""
    import managers.app_updater as app_updater
    monkeypatch.setenv("FLET_DART_BRIDGE_PORT", "12345")
    monkeypatch.setenv("FLET_APP_STORAGE_DATA", "C:/old-app-data")
    monkeypatch.setenv("PYTHONHOME", "C:/embedded-python")
    monkeypatch.setenv("SAVEMEDIA_TEST_KEEP", "1")
    monkeypatch.setattr(app_updater.tempfile, "gettempdir", lambda: str(tmp_path))

    launch = app_updater.prepare_install(
        app_updater.DownloadedRelease(work=tmp_path / "work", app_dir=tmp_path / "new"),
        tmp_path / "install", tmp_path / "marker.json")

    names = {name.upper() for name in launch.env}
    assert "SAVEMEDIA_TEST_KEEP" in names and "PATH" in names
    assert not any(name.startswith("FLET_") or name == "PYTHONHOME" for name in names)
    assert launch.env["SAVEMEDIA_UPD_INSTALL"] == str(tmp_path / "install")
    assert launch.cwd == str(tmp_path)                         # не папка программы


@pytest.mark.parametrize("starts", [True, False])
def test_app_exits_only_after_installer_reports_start(tmp_path, monkeypatch, starts):
    """Установщик не стартовал (антивирус, политика) — приложение не закрывается
    (InstallerNotStarted), а повисший процесс убит."""
    import asyncio
    import managers.app_updater as app_updater
    monkeypatch.setattr(app_updater.tempfile, "gettempdir", lambda: str(tmp_path))
    killed = []

    class FakeProc:
        def __init__(self, argv, env=None, **kwargs):
            if starts:
                Path(env["SAVEMEDIA_UPD_STARTED"]).write_text("started")

        def poll(self):
            return None

        def kill(self):
            killed.append(True)

    monkeypatch.setattr(app_updater.subprocess, "Popen", FakeProc)
    coro = app_updater.start_install(
        app_updater.DownloadedRelease(work=tmp_path / "work", app_dir=tmp_path / "new"),
        tmp_path / "install", tmp_path / "marker.json", timeout=0.3)
    if starts:
        asyncio.run(coro)
        assert killed == []
    else:
        with pytest.raises(app_updater.InstallerNotStarted):
            asyncio.run(coro)
        assert killed == [True]


def test_fetch_latest_uses_shared_github_client(monkeypatch):
    """Самообновление читает релиз общим infra/github (одна обработка
    ошибок HTTP для всех), а не своим запросом (план 2, шаг 6.5)."""
    import asyncio

    import managers.app_updater as module
    from managers.app_updater import fetch_latest
    from managers.infra.github import Release
    calls = []

    async def latest(client, url, headers=None):
        calls.append(url)
        return Release(tag="v2.0.0", page_url="https://page",
                       assets={ASSET_NAME: "https://x/win.zip",
                               ASSET_NAME + ".sha256": "https://x/win.zip.sha256"})

    monkeypatch.setattr(module, "latest_release", latest)
    rel = asyncio.run(fetch_latest(None, 5))
    assert calls == [module.RELEASES_API]
    assert (rel.version, rel.asset_url) == ("2.0.0", "https://x/win.zip")


def test_launch_env_drops_embedded_python_and_flet_variables(monkeypatch):
    from managers.app_updater import _launch_env
    monkeypatch.setenv("PythonHome", "C:/bundle")
    monkeypatch.setenv("FLET_DART_BRIDGE_PORT", "1234")
    monkeypatch.setenv("SAVEMEDIA_KEEP", "1")
    env = _launch_env()
    assert "SAVEMEDIA_KEEP" in env
    assert not any(k.casefold() in ("pythonhome", "flet_dart_bridge_port") for k in env)


def test_source_run_is_dev_and_never_sees_an_update(tmp_path):
    """Запуск из исходников: версия dev (номер в pyproject.toml репозитория —
    заглушка), «доступно обновление» не сообщается (план 2, шаг 6.7)."""
    from managers.app_updater import DEV_VERSION, current_version
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nversion = "1.0.0"\n', encoding="utf-8")
    paths = SimpleNamespace(app_dir=tmp_path, pyproject=project)

    assert current_version(paths) == DEV_VERSION
    assert not is_newer(DEV_VERSION, "9.9.9")

    (tmp_path / EXE_NAME).write_bytes(b"exe")             # сборка: номер из тега
    assert current_version(paths) == "1.0.0"
    assert is_newer("1.0.0", "9.9.9")


def test_process_handle_is_taken_before_reporting_start():
    """Увидев «started», приложение выходит — его PID может достаться чужому
    процессу. Дескриптор берётся раньше (и явно: .NET открывает его лениво)."""
    script = build_install_script()
    assert script.index("$p.Handle") < script.index("WriteAllText($startedFlag")
    assert script.count("Get-Process -Id") == 1


def test_stale_work_folders_are_removed_but_fresh_ones_and_logs_kept(tmp_path):
    import stat
    import time
    from managers.app_updater import remove_stale_work
    old = tmp_path / "SaveMedia-update-old"
    (old / "backup").mkdir(parents=True)
    locked = old / "backup" / "SaveMedia.exe"
    locked.write_bytes(b"x")
    os.chmod(locked, stat.S_IREAD)                    # копия для отката — «только чтение»
    legacy = tmp_path / "SaveMedia-update"            # общая папка версий до 1.5.1
    legacy.mkdir()
    fresh = tmp_path / "SaveMedia-update-fresh"       # идущая установка другой копии
    fresh.mkdir()
    log = tmp_path / "SaveMedia-update-transcript.log"
    log.write_text("log")
    day_ago = time.time() - 2 * 24 * 3600
    for path in (old, legacy, log):
        os.utime(path, (day_ago, day_ago))

    remove_stale_work(tmp_path)

    assert not old.exists() and not legacy.exists()
    assert fresh.exists() and log.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
def test_relaunch_happens_even_if_failure_marker_cannot_be_written(tmp_path, monkeypatch):
    """Копирование не удалось, откат прошёл, а метку сбоя записать нельзя —
    приложение всё равно перезапускается (а не остаётся закрытым)."""
    install, work, new = _prepare_trees(tmp_path)
    (install / "app" / "locked.pyd").write_bytes(b"old locked")
    (new / "app" / "locked.pyd").write_bytes(b"new locked")
    (tmp_path / "update_failed.json").mkdir()          # метку не записать: там папка
    release = _hold(install / "app" / "locked.pyd", 0)
    try:
        done, _marker, launch = _run_installer(tmp_path, monkeypatch, new, install,
                                               pid=999999, retries=0)
    finally:
        release()
    assert done.returncode == 0, done.stdout + done.stderr
    transcript = Path(launch.env["SAVEMEDIA_UPD_TRANSCRIPT"]).read_text(encoding="utf-8",
                                                                        errors="replace")
    assert "marker failed" in transcript and "relaunch:" in transcript
    assert (install / "app" / "main.pyc").read_bytes() == b"old"     # откат цел


def test_failed_update_download_leaves_no_work_folder(tmp_path, monkeypatch):
    import asyncio

    import managers.app_updater as app_updater
    monkeypatch.setattr(app_updater.tempfile, "gettempdir", lambda: str(tmp_path))

    async def fail(*args, **kwargs):
        raise OSError("network down")

    async def expected(*args):
        return "0" * 64

    monkeypatch.setattr(app_updater, "stream_to_file", fail)
    monkeypatch.setattr(app_updater, "expected_sha256", expected)
    release = app_updater.AppRelease(version="9.9.9", page_url="p", asset_url="https://a/z.zip",
                                     hash_url="https://a/z.zip.sha256")
    with pytest.raises(OSError):
        asyncio.run(app_updater.download_release(release, None, 5, lambda pct: None))
    assert not list(tmp_path.glob("SaveMedia-update-*"))


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
def test_new_version_that_does_not_start_is_rolled_back(tmp_path, monkeypatch):
    """Файлы встали, но новая версия не отметилась о старте (вылетает до окна):
    прежние файлы возвращены, добавленные убраны, метка not_started, запущена
    прежняя версия (план 3, шаг 9.5)."""
    import managers.app_updater as app_updater
    install, work, new = _prepare_trees(tmp_path)
    (install / "app" / "removed.pyc").write_bytes(b"old module")
    (new / "app" / "added.pyc").write_bytes(b"added")
    (install / "config.json").write_bytes(b"user config")

    done, marker, launch = _run_installer(tmp_path, monkeypatch, new, install,
                                          pid=999999, ack=False)

    assert done.returncode == 0, done.stdout + done.stderr
    assert (install / "app" / "main.pyc").read_bytes() == b"old"
    assert (install / "app" / "removed.pyc").read_bytes() == b"old module"
    assert not (install / "app" / "added.pyc").exists()
    assert (install / "config.json").read_bytes() == b"user config"
    failure = app_updater.take_update_failure(SimpleNamespace(update_marker=marker))
    assert failure["code"] == "not_started"
    transcript = Path(launch.env["SAVEMEDIA_UPD_TRANSCRIPT"]).read_text(encoding="utf-8",
                                                                        errors="replace")
    assert "did not report it is ready" in transcript and "relaunch:" in transcript


def test_main_reports_its_start_after_imports_and_before_the_window():
    """Отметка новой версии — после импортов приложения (новая версия с
    битым модулем откатывается), до окна и под тем же именем, что ждёт
    установщик прежней версии."""
    from managers.app_updater import UPDATE_ACK_ENV
    source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert f'os.environ.pop("{UPDATE_ACK_ENV}"' in source
    assert (source.index("from app import SaveMediaApp") < source.index(UPDATE_ACK_ENV)
            < source.index("ft.run("))
    # Второй экземпляр выходит сразу — это не сбой обновления: «готова» до выхода.
    branch = source[source.index("if not single_instance.acquire"):source.index("os._exit(0)")]
    assert "mark_update_ready(_update_ack)" in branch
    assert "update_ack=_update_ack" in source[source.index("ft.run("):]


def test_install_script_is_packaged_next_to_the_updater():
    """Скрипт — ресурс пакета managers (flet build пакует файлы рядом с кодом)."""
    from managers.app_updater import build_install_script
    script = build_install_script()
    assert script.startswith("# ") and "SAVEMEDIA_UPD_ACK" in script


def _serve_release(monkeypatch, tmp_path, archive: bytes, sums: str | None):
    """Подставной GitHub: архив релиза и (если sums не None) его .sha256."""
    import hashlib

    import managers.app_updater as app_updater
    monkeypatch.setattr(app_updater.tempfile, "gettempdir", lambda: str(tmp_path))
    real_client = httpx.AsyncClient

    def respond(request):
        if request.url.path.endswith(".sha256"):
            return httpx.Response(200, text=sums)
        return httpx.Response(200, content=archive)

    monkeypatch.setattr(app_updater.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(respond)))
    return app_updater.AppRelease(
        version="9.9.9", page_url="p", asset_url="https://h/SaveMedia_win64.zip",
        hash_url="" if sums is None else "https://h/SaveMedia_win64.zip.sha256"), \
        hashlib.sha256(archive).hexdigest()


def _release_zip() -> bytes:
    import io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"SaveMedia/{EXE_NAME}", b"exe")
    return buf.getvalue()


@pytest.mark.parametrize("case", ["ok", "mismatch", "no-hash-file"])
def test_release_archive_is_checked_against_its_sha256_before_unpacking(tmp_path, monkeypatch,
                                                                        case):
    """Архив релиза сверяется с SaveMedia_win64.zip.sha256 до распаковки;
    файл хеша обязателен (план 3, шаг 9.6)."""
    import asyncio

    import managers.app_updater as app_updater
    archive = _release_zip()
    release, digest = _serve_release(
        monkeypatch, tmp_path, archive,
        None if case == "no-hash-file" else
        f"{digest_of(archive) if case == 'ok' else '0' * 64}  SaveMedia_win64.zip\n")
    coro = app_updater.download_release(release, None, 5, lambda pct: None)
    if case == "ok":
        downloaded = asyncio.run(coro)
        assert downloaded.ready
    else:
        with pytest.raises(RuntimeError, match="checksum"):
            asyncio.run(coro)
        assert not list(tmp_path.glob("SaveMedia-update-*"))    # ничего не распаковано


def digest_of(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def test_release_lists_its_checksum_asset():
    from managers.infra.github import Release
    rel = app_release(Release(tag="v1.7.0", page_url="p", assets={
        "SaveMedia_win64.zip": "https://h/z", "SaveMedia_win64.zip.sha256": "https://h/z.sha256"}))
    assert rel.hash_url == "https://h/z.sha256"
    # Без хеша архив не ставится — релиз предлагается страницей, а не установкой.
    bare = app_release(Release(tag="v1.7.0", page_url="p",
                               assets={"SaveMedia_win64.zip": "https://h/z"}))
    assert bare.asset_url == "" and bare.page_url == "p"


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
def test_new_exe_that_cannot_start_at_all_is_rolled_back(tmp_path, monkeypatch):
    """Новый SaveMedia.exe не запускается вовсе (антивирус, битый файл —
    Process.Start бросает): тот же откат, что при отсутствии отметки, и
    прежняя версия запущена (план 4, шаг 10.3)."""
    import managers.app_updater as app_updater
    install, work, new = _prepare_trees(tmp_path)
    (new / EXE_NAME).write_bytes(b"not a PE file")
    old_exe = (install / EXE_NAME).read_bytes()

    done, marker, launch = _run_installer(tmp_path, monkeypatch, new, install,
                                          pid=999999, ack=False)

    assert done.returncode == 0, done.stdout + done.stderr
    assert (install / EXE_NAME).read_bytes() == old_exe
    assert (install / "app" / "main.pyc").read_bytes() == b"old"
    assert app_updater.take_update_failure(SimpleNamespace(update_marker=marker))["code"] \
        == "not_started"
    transcript = Path(launch.env["SAVEMEDIA_UPD_TRANSCRIPT"]).read_text(encoding="utf-8",
                                                                        errors="replace")
    assert "relaunch:" in transcript


def test_relaunched_app_does_not_inherit_the_installer_execution_policy():
    """-ExecutionPolicy установщика PowerShell кладёт в окружение
    (PSExecutionPolicyPreference) — запускаемое приложение и его дочерние
    процессы её не наследуют; PSModulePath — исходный (план 4, шаг 10.3)."""
    script = build_install_script()
    assert "EnvironmentVariables.Remove('PSExecutionPolicyPreference')" in script
    assert "$env:SAVEMEDIA_UPD_PSMODULEPATH" in script
    source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert 'os.environ.pop("PSExecutionPolicyPreference", None)' in source


def test_installer_is_a_plain_script_file_without_policy_bypass(tmp_path, monkeypatch):
    """Скрытый PowerShell с Bypass и кодом из переменной Касперский принял за
    вредоносный и остановил обновление 1.10.0 → 1.11.0."""
    import managers.app_updater as app_updater
    monkeypatch.setattr(app_updater.tempfile, "gettempdir", lambda: str(tmp_path))
    launch = app_updater.prepare_install(
        app_updater.DownloadedRelease(work=tmp_path / "work", app_dir=tmp_path / "new"),
        tmp_path / "install", tmp_path / "marker.json")
    assert launch.argv[-2:] == ["-File", str(tmp_path / "work" / "install.ps1")]
    assert not {"Bypass", "-Command", "-EncodedCommand"} & set(launch.argv)


def test_installer_gets_the_original_module_path(tmp_path, monkeypatch):
    import managers.app_updater as app_updater
    monkeypatch.setattr(app_updater.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("PSModulePath", r"C:\mods")
    launch = app_updater.prepare_install(
        app_updater.DownloadedRelease(work=tmp_path / "work", app_dir=tmp_path / "new"),
        tmp_path / "install", tmp_path / "marker.json")
    assert launch.env["SAVEMEDIA_UPD_PSMODULEPATH"] == r"C:\mods"


# ── Самообновление: кому и что ставить (план 4, шаг 10.4) ─────────────────────

def test_non_numeric_release_tag_is_never_newer():
    assert is_newer("1.7.0", "vnext") is False
    assert is_newer("1.7.0", "garbage") is False
    assert is_newer("1.7.0", "1.7.1") is True


def test_elevated_app_offers_the_release_page_instead_of_installing(tmp_path, monkeypatch):
    """Повышенный процесс ставил бы обновление из %TEMP%, куда пишет любой
    процесс пользователя: вместо установки — страница релиза."""
    import managers.app_updater as app_updater
    monkeypatch.setattr(app_updater, "_elevated", lambda: True)
    (tmp_path / EXE_NAME).write_bytes(b"exe")
    paths = SimpleNamespace(app_dir=tmp_path, dir_writable=lambda path: True)
    assert can_self_update(paths) is False


def test_elevation_probe_answers_on_this_machine():
    import managers.app_updater as app_updater
    assert app_updater._elevated() in (True, False)


def test_downloaded_release_is_ready_only_while_every_unpacked_file_is_intact(tmp_path):
    """Очистка %TEMP% или антивирус удалили часть распакованного — зеркало
    удалило бы рабочие прежние файлы: такое скачанное не ставится."""
    import managers.app_updater as app_updater
    archive = tmp_path / ASSET_NAME
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(f"SaveMedia/{EXE_NAME}", b"exe")
        zf.writestr("SaveMedia/app/main.pyc", b"code")
        zf.writestr("SaveMedia/Lib/os.pyc", b"lib")
    app_dir = app_updater.extract_app(archive, tmp_path / "new")
    release = app_updater.DownloadedRelease(work=tmp_path, app_dir=app_dir, version="9.9.9",
                                            manifest=app_updater.manifest_of(app_dir))
    assert release.ready
    (app_dir / "Lib" / "os.pyc").write_bytes(b"changed size")
    assert not release.ready
    (app_dir / "Lib" / "os.pyc").write_bytes(b"lib")
    (app_dir / "app" / "main.pyc").unlink()
    assert not release.ready


def test_ci_ships_the_file_list_and_never_replaces_a_published_release():
    """Архив релиза содержит список своих файлов (установщик удаляет только
    по нему); повторный прогон по тегу не заменяет файлы опубликованного
    релиза (план 5, шаг 12.2; R89, R119)."""
    from managers.app_updater import FILE_LIST
    workflow = (Path(__file__).resolve().parents[1] / ".github" / "workflows"
                / "build-windows.yml").read_text(encoding="utf-8")
    pack = workflow[workflow.index("- name: Pack"):workflow.index("- name: Check packaged")]
    assert FILE_LIST in pack
    assert pack.index("Rename-Item") < pack.index(FILE_LIST) < pack.index("Compress-Archive")
    release = workflow[workflow.index("- name: Release"):]
    assert "isDraft" in release
    assert release.index("isDraft") < release.index("--clobber")


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell + robocopy")
def test_rollback_removes_folders_the_new_version_added(tmp_path, monkeypatch):
    """R134: откат убирает и папки, которых не было до обновления (новый
    пакет в site-packages): пустая папка пакета импортировалась бы прежней
    версией как пакет-пространство. Папка, что была и раньше (с чужим
    файлом), остаётся (план 6, шаг 15.3)."""
    install, work, new = _prepare_trees(tmp_path)
    (new / "site-packages" / "newpkg" / "sub").mkdir(parents=True)
    (new / "site-packages" / "newpkg" / "__init__.py").write_bytes(b"new")
    (new / "site-packages" / "newpkg" / "sub" / "m.py").write_bytes(b"new")
    (new / "site-packages" / "other").mkdir()
    (new / "site-packages" / "other" / "o.py").write_bytes(b"new")
    (new / "site-packages" / "emptypkg" / "inner").mkdir(parents=True)   # пустые папки релиза

    (install / "site-packages" / "other").mkdir(parents=True)
    (install / "site-packages" / "other" / "user.txt").write_bytes(b"mine")
    done, _marker, _launch = _run_installer(tmp_path, monkeypatch, new, install,
                                            pid=999999, ack=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (install / "site-packages" / "newpkg").exists()
    assert not (install / "site-packages" / "emptypkg").exists()
    assert (install / "site-packages" / "other" / "user.txt").read_bytes() == b"mine"
    assert not (install / "site-packages" / "other" / "o.py").exists()
