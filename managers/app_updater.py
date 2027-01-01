"""
managers/app_updater.py — проверка новой версии SaveMedia на GitHub и самообновление.

CI публикует сборку в GitHub Releases как SaveMedia_win64.zip (внутри — папка
SaveMedia/ с SaveMedia.exe). Самообновление — только для Windows-сборки в
записываемой папке:
  1. скачать архив релиза и распаковать во временную папку;
  2. запустить PowerShell-скрипт (managers/install.ps1) и дождаться его отметки
     «started»: он ждёт выхода приложения, копирует новые файлы (с копией
     заменяемых и удаляемых), запускает новую версию и ждёт её отметки о старте —
     без неё (или при сбое копирования) возвращает прежние файлы и запускает
     прежнюю версию;
  3. закрыть приложение.
Корень папки программы — robocopy /E (ничего не удаляется), папки кода сборки —
зеркалом (/MIR): удалённые в новой версии модули не копятся. Данные пользователя
(config.json, база, лог, tools/) исключены явно. В остальных случаях (запуск из
исходников, папка только на чтение) UI открывает страницу релиза.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional

import httpx

from config import safe_str
from managers.infra.archive import remove_tree
from managers.infra.checksum import ChecksumError, expected_sha256, verify_sha256
from managers.infra.github import Release, latest_release
from managers.infra.http import stream_to_file
from managers.infra.process import powershell_exe, without_embedded_python
from managers.tool_specs import STATUS_OUTDATED, _version_key, classify_version

RELEASES_API = "https://api.github.com/repos/godsfear/SaveMediaClasses/releases/latest"
ASSET_NAME   = "SaveMedia_win64.zip"   # имя архива в .github/workflows/build-windows.yml
HASH_NAME    = ASSET_NAME + ".sha256"  # его SHA-256 (публикует тот же CI)
EXE_NAME     = "SaveMedia.exe"
# Данные портативной папки (paths.py): не перезаписываются, даже окажись они в архиве.
_KEEP_FILES = ("config.json", "savemedia.db", "savemedia.db-wal", "savemedia.db-shm",
               "savemedia.log*", "update_failed.json", "cache.json", "config.json.v1.bak")
_KEEP_DIRS  = ("tools", "torrents", "backup")
# Список файлов релиза в его корне (пишет CI): установщик удаляет только файлы
# прежнего релиза, которых нет в новом, — чужое в папке установки не трогает.
FILE_LIST = "SaveMedia.files"
# Новая версия отмечается при старте (main.py пишет файл из этой переменной
# окружения первым делом, до Flet). Это контракт со скриптом установщика
# ПРЕЖНЕЙ версии: будущие версии обязаны его сохранять.
UPDATE_ACK_ENV = "SAVEMEDIA_UPDATE_ACK"
# Секунд ждём отметки новой версии: холодный старт под антивирусом бывает долгим.
_ACK_TIMEOUT = 120.0
# Вторая отметка новой версии («готова», после показа окна) — <отметка>.ready.
_READY_TIMEOUT = 300.0


@dataclass(frozen=True)
class AppRelease:
    version:   str          # "1.0.1" — без префикса v
    page_url:  str          # страница релиза на GitHub
    asset_url: str = ""     # прямая ссылка на SaveMedia_win64.zip ('' — архива нет)
    hash_url:  str = ""     # ссылка на SaveMedia_win64.zip.sha256 ('' — нет: не ставим)


# Версия при запуске из исходников: номер в pyproject.toml репозитория —
# заглушка (настоящий подставляет CI из тега), сравнивать его с релизами нельзя.
DEV_VERSION = "dev"


def current_version(paths) -> str:
    """Версия сборки из pyproject.toml — единый источник: из него же flet build
    берёт версию exe, а CI подставляет туда номер из тега релиза. Запуск из
    исходников (рядом нет SaveMedia.exe) — DEV_VERSION. '' если не прочитать."""
    if not (Path(paths.app_dir) / EXE_NAME).is_file():
        return DEV_VERSION
    try:
        import tomllib
        with open(paths.pyproject, "rb") as f:
            return safe_str(tomllib.load(f)["project"]["version"])
    except Exception:
        return ""


def app_release(release: Release | None) -> AppRelease | None:
    """Релиз GitHub (общий разбор infra/github) → AppRelease: версия без «v»
    и ссылка на архив Windows-сборки."""
    if release is None:
        return None
    # Без файла хеша архив не ставится — такой релиз предлагается страницей.
    hash_url = release.asset_url(HASH_NAME)
    return AppRelease(version=release.tag.lstrip("vV"), page_url=release.page_url,
                      asset_url=release.asset_url(ASSET_NAME) if hash_url else "",
                      hash_url=hash_url)


def is_newer(current: str, latest: str) -> bool:
    """Релиз новее установленной версии. Неизвестная текущая, запуск из
    исходников и нечисловой тег релиза («vnext», «test») — не предлагаем."""
    return (bool(current) and current != DEV_VERSION
            and bool(_version_key(current)) and bool(_version_key(latest))
            and classify_version(current, latest) == STATUS_OUTDATED)


async def fetch_latest(proxy_url: str | None, timeout: float) -> AppRelease | None:
    """Последний релиз с GitHub. Сетевые ошибки пробрасываются вызывающему."""
    async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout,
                                 follow_redirects=True) as client:
        return app_release(await latest_release(client, RELEASES_API))


def can_self_update(paths) -> bool:
    """Обновление на месте возможно: Windows-сборка (exe в app_dir), папка
    записываемая, процесс не повышен. Повышенный ставил бы обновление из
    %TEMP%, куда пишет любой процесс пользователя, — ему страница релиза."""
    app_dir = Path(paths.app_dir)
    return (sys.platform == "win32" and (app_dir / EXE_NAME).is_file()
            and paths.dir_writable(app_dir) and not _elevated())


def _elevated() -> bool:
    """Процесс запущен с повышением прав (UAC включён, токен полный).
    TokenElevationType, а не IsUserAnAdmin: при выключенном UAC токен
    «по умолчанию», границы прав нет — самообновление остаётся."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    token_query, token_elevation_type, full = 0x0008, 18, 2
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), token_query,
                                     ctypes.byref(token)):
        return False
    try:
        value, size = ctypes.c_int(), wintypes.DWORD()
        if not advapi32.GetTokenInformation(token, token_elevation_type, ctypes.byref(value),
                                            ctypes.sizeof(value), ctypes.byref(size)):
            return False
        return value.value == full
    finally:
        kernel32.CloseHandle(token)


_WORK_PREFIX = "SaveMedia-update-"
# Чужие (другой портативной копии) и брошенные рабочие папки: удаляем только
# заведомо старые — свежая может принадлежать идущей установке.
_STALE_WORK_SECONDS = 24 * 3600


@dataclass(frozen=True)
class DownloadedRelease:
    """Скачанный и распакованный релиз: своя рабочая папка (архив, копия для
    отката, скрипт), папка нового SaveMedia.exe внутри неё, его версия и
    манифест распакованного ({путь: размер})."""
    work:     Path
    app_dir:  Path
    version:  str = ""
    manifest: Mapping[str, int] = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        """Распакованное на месте и не изменилось: очистка %TEMP% или антивирус
        могли удалить часть файлов, пока ждали загрузок, — зеркалирование
        удалило бы тогда рабочие прежние. Обходит все файлы: вызывать в потоке."""
        if not (self.app_dir / EXE_NAME).is_file():
            return False
        try:
            return all((self.app_dir / rel).stat().st_size == size
                       for rel, size in self.manifest.items())
        except OSError:
            return False


def manifest_of(app_dir: Path) -> dict[str, int]:
    """{относительный путь: размер} всех файлов распакованного релиза."""
    return {str(path.relative_to(app_dir)): path.stat().st_size
            for path in app_dir.rglob("*") if path.is_file()}


def remove_stale_work(temp: Path, now: float | None = None) -> None:
    """Удалить рабочие папки прошлых попыток старше суток (с файлами «только
    чтение» — копия для отката их сохраняет). Файлы (журнал установки) и свежие
    папки не трогаются."""
    import stat
    import time

    def writable_and_retry(func, path, _exc):
        os.chmod(path, stat.S_IWRITE)
        func(path)

    now = time.time() if now is None else now
    for entry in temp.glob("SaveMedia-update*"):
        try:
            if entry.is_dir() and now - entry.stat().st_mtime > _STALE_WORK_SECONDS:
                shutil.rmtree(entry, onexc=writable_and_retry)
        except OSError:
            pass


async def download_release(release: AppRelease, proxy_url: str | None, timeout: float,
                           on_progress: Callable[[Optional[float]], None]) -> DownloadedRelease:
    """Скачать архив релиза, сверить его SHA-256 с файлом хеша того же релиза
    (обязателен: без него не ставим) и распаковать в НОВУЮ рабочую папку (у
    каждой попытки своя: остатки прошлой и вторая портативная копия не мешают)."""
    if not release.hash_url:
        raise ChecksumError(f"release {release.version} has no checksum ({HASH_NAME})")
    temp = Path(tempfile.gettempdir())
    await asyncio.to_thread(remove_stale_work, temp)
    work = Path(tempfile.mkdtemp(prefix=_WORK_PREFIX, dir=temp))
    try:
        zip_path = work / ASSET_NAME
        async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout,
                                     follow_redirects=True) as client:
            expected = await expected_sha256(client, release.hash_url, ASSET_NAME)
            await stream_to_file(client, release.asset_url, str(zip_path), on_progress,
                                 chunk_size=65_536)
        on_progress(None)   # сверка и распаковка — индетерминированный прогресс
        await asyncio.to_thread(verify_sha256, str(zip_path), expected)
        app_dir = await asyncio.to_thread(extract_app, zip_path, work / "new")
        manifest = await asyncio.to_thread(manifest_of, app_dir)
    except BaseException:
        # Неудачная попытка не оставляет папку на сутки (до remove_stale_work);
        # с повторами — антивирус ненадолго держит только что записанный архив.
        remove_tree(str(work))
        raise
    return DownloadedRelease(work=work, app_dir=app_dir, version=release.version,
                             manifest=manifest)


def extract_app(zip_path: Path, dest: Path) -> Path:
    """Распаковать архив и найти папку приложения (в архиве релиза — SaveMedia/)."""
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(dest)   # extractall отбрасывает абсолютные пути и '..'
    for exe in (dest / EXE_NAME, *dest.glob(f"*/{EXE_NAME}")):
        if exe.is_file():
            return exe.parent
    raise RuntimeError(f"{EXE_NAME} not found in {zip_path.name}")


# Скрипт установки не содержит путей: всё, что зависит от пользователя (папки,
# PID), приходит через окружение. Так ни апостроф ’ в имени папки, ни [ ] не
# сломают разбор и не станут кодом.
_ENV_PREFIX = "SAVEMEDIA_UPD_"
# Секунд ждём отметки «установщик запустился», прежде чем выйти: холодный старт
# PowerShell под проверкой антивируса бывает небыстрым, а ожидание длиннее
# заметно только в редком случае, когда установщик и правда заблокирован.
_STARTED_TIMEOUT = 15.0


_SCRIPT = Path(__file__).with_name("install.ps1")


def build_install_script() -> str:
    """Текст скрипта установщика (managers/install.ps1; параметры — переменные
    SAVEMEDIA_UPD_*, путей в тексте нет)."""
    return _SCRIPT.read_text(encoding="utf-8-sig")


def _launch_env() -> dict[str, str]:
    """Окружение установщика — а значит и перезапущенного exe — без переменных хоста
    flet и встроенного Python. Хост собирает окружение Python из унаследованного
    (Map.from(Platform.environment) + putIfAbsent): с FLET_DART_BRIDGE_PORT закрытого
    приложения новый процесс ждал бы мёртвый мост, и окно не появлялось."""
    return {name: value for name, value in without_embedded_python(os.environ).items()
            if not name.upper().startswith("FLET_")}


class InstallerNotStarted(RuntimeError):
    """Установщик не отметился за отведённое время (антивирус, политика,
    нет PowerShell) — приложение не закрывается."""


@dataclass(frozen=True)
class InstallLaunch:
    """Всё для запуска установщика: команда, окружение, папка запуска и флаг
    «скрипт стартовал» (его создаёт сам скрипт)."""
    argv:    list[str]
    env:     dict[str, str]
    cwd:     str
    started: Path


def prepare_install(release: DownloadedRelease, install_dir: Path, marker_path: Path, *,
                    pid: int | None = None, retries: int = 10,
                    ack_timeout: float = _ACK_TIMEOUT,
                    ready_timeout: float = _READY_TIMEOUT) -> InstallLaunch:
    """Записать скрипт в рабочую папку релиза и собрать команду запуска.
    Логи — в %TEMP%: SaveMedia-update.log (robocopy) и
    SaveMedia-update-transcript.log."""
    temp = Path(tempfile.gettempdir())
    work, new_dir = Path(release.work), Path(release.app_dir)
    work.mkdir(parents=True, exist_ok=True)
    started = work / "started"
    started.unlink(missing_ok=True)
    ack = work / "alive"              # отметка новой версии о старте
    ack.unlink(missing_ok=True)
    Path(f"{ack}.ready").unlink(missing_ok=True)   # вторая — «готова»
    script = work / "install.ps1"
    script.write_text(build_install_script(), encoding="utf-8-sig")  # BOM: PS 5.1 иначе ANSI
    env = _launch_env()
    env.update({f"{_ENV_PREFIX}{key}": str(value) for key, value in {
        "NEW": new_dir, "INSTALL": install_dir, "WORK": work,
        "PID": os.getpid() if pid is None else pid, "RETRIES": retries,
        "LOG": temp / "SaveMedia-update.log",
        "TRANSCRIPT": temp / "SaveMedia-update-transcript.log",
        "MARKER": marker_path, "STARTED": started,
        "EXE": EXE_NAME, "KEEP_FILES": "|".join(_KEEP_FILES),
        "KEEP_DIRS": "|".join(_KEEP_DIRS), "FILE_LIST": FILE_LIST,
        "ACK": ack, "ACK_ENV": UPDATE_ACK_ENV, "ACK_TIMEOUT": ack_timeout,
        "READY_TIMEOUT": ready_timeout,
        # Исходный PSModulePath (Windows PowerShell дописывает свои пути) —
        # установщик вернёт его запускаемому приложению.
        "PSMODULEPATH": os.environ.get("PSModulePath", ""),
    }.items()})
    # Обычный файл скрипта, без Bypass и [scriptblock]::Create(ReadAllText):
    # на такой запуск скрытого PowerShell антивирусы реагируют как на вредоносный
    # (Касперский остановил обновление 1.10.0 → 1.11.0). RemoteSigned нужен:
    # в Windows по умолчанию скрипты запрещены. Запрет групповой политикой он не
    # отменяет — тогда InstallerNotStarted и совет поставить вручную.
    argv = [powershell_exe(), "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "RemoteSigned", "-File", str(script)]
    return InstallLaunch(argv, env, str(temp), started)


async def start_install(release: DownloadedRelease, install_dir: Path, marker_path: Path,
                        timeout: float = _STARTED_TIMEOUT) -> None:
    """Запустить установщик отдельным скрытым процессом и дождаться, что он
    стартовал (антивирус или политика могли его не пустить). Не стартовал —
    процесс убиваем и бросаем RuntimeError: приложение остаётся открытым."""
    launch = prepare_install(release, Path(install_dir), Path(marker_path))
    proc = subprocess.Popen(
        launch.argv, cwd=launch.cwd, env=launch.env,
        creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                       | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not launch.started.exists():
        if proc.poll() is not None or loop.time() >= deadline:
            try:
                proc.kill()
            except OSError:
                pass
            raise InstallerNotStarted("the update installer did not start")
        await asyncio.sleep(0.1)


def mark_update_ready(ack: str) -> None:
    """Вторая отметка новой версии после обновления — «готова» (окно
    показано, или это второй экземпляр): установщик 1.8.1+ ждёт её, прежде
    чем удалить резервную копию. Установщик 1.8.0 к этому времени уже удалил
    рабочую папку — сбой записи не ошибка."""
    if not ack:
        return
    try:
        with open(f"{ack}.ready", "w", encoding="utf-8") as f:
            f.write("ready")
    except OSError:
        pass


def take_update_failure(paths) -> dict | None:
    """Метка неудачной установки (код robocopy и путь к логу) — один раз:
    прочитанная метка удаляется. None — прошлая установка прошла (или её не было)."""
    marker = Path(paths.update_marker)
    if not marker.is_file():
        return None
    try:
        import json
        data = json.loads(marker.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = {}
    try:
        marker.unlink()
    except OSError:
        pass
    return data if isinstance(data, dict) else {}
