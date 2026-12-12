"""
managers/app_updater.py — проверка новой версии SaveMedia на GitHub и самообновление.

CI публикует сборку в GitHub Releases как SaveMedia_win64.zip (внутри — папка
SaveMedia/ с SaveMedia.exe). Самообновление — только для Windows-сборки в
записываемой папке:
  1. скачать архив релиза и распаковать во временную папку;
  2. запустить PowerShell-скрипт и дождаться его отметки «started»: он ждёт
     выхода приложения, копирует новые файлы поверх папки программы (с копией
     заменяемых и откатом при сбое) и запускает exe заново;
  3. закрыть приложение.
Копирование — robocopy /E: в папке программы ничего не удаляется, а данные
пользователя (config.json, база, лог, tools/) исключены явно. В остальных случаях
(запуск из исходников, папка только на чтение) UI открывает страницу релиза.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import httpx

from config import safe_str
from managers.infra.github import Release, latest_release
from managers.infra.http import stream_to_file
from managers.infra.process import without_embedded_python
from managers.tool_specs import STATUS_OUTDATED, classify_version

RELEASES_API = "https://api.github.com/repos/godsfear/SaveMediaClasses/releases/latest"
ASSET_NAME   = "SaveMedia_win64.zip"   # имя архива в .github/workflows/build-windows.yml
EXE_NAME     = "SaveMedia.exe"
# Данные портативной папки (paths.py): не перезаписываются, даже окажись они в архиве.
_KEEP_FILES = ("config.json", "savemedia.db", "savemedia.db-wal", "savemedia.db-shm",
               "savemedia.log*", "update_failed.json", "cache.json", "config.json.v1.bak")
_KEEP_DIRS  = ("tools",)


@dataclass(frozen=True)
class AppRelease:
    version:   str          # "1.0.1" — без префикса v
    page_url:  str          # страница релиза на GitHub
    asset_url: str = ""     # прямая ссылка на SaveMedia_win64.zip ('' — архива нет)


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
    return AppRelease(version=release.tag.lstrip("vV"), page_url=release.page_url,
                      asset_url=release.asset_url(ASSET_NAME))


def is_newer(current: str, latest: str) -> bool:
    """Релиз новее установленной версии. Неизвестная текущая или запуск из
    исходников — не предлагаем."""
    return (bool(current) and current != DEV_VERSION
            and classify_version(current, latest) == STATUS_OUTDATED)


async def fetch_latest(proxy_url: str | None, timeout: float) -> AppRelease | None:
    """Последний релиз с GitHub. Сетевые ошибки пробрасываются вызывающему."""
    async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout,
                                 follow_redirects=True) as client:
        return app_release(await latest_release(client, RELEASES_API))


def can_self_update(paths) -> bool:
    """Обновление на месте возможно: Windows-сборка (exe в app_dir), папка записываемая."""
    app_dir = Path(paths.app_dir)
    return (sys.platform == "win32" and (app_dir / EXE_NAME).is_file()
            and paths.dir_writable(app_dir))


_WORK_PREFIX = "SaveMedia-update-"
# Чужие (другой портативной копии) и брошенные рабочие папки: удаляем только
# заведомо старые — свежая может принадлежать идущей установке.
_STALE_WORK_SECONDS = 24 * 3600


@dataclass(frozen=True)
class DownloadedRelease:
    """Скачанный и распакованный релиз: своя рабочая папка (архив, копия для
    отката, скрипт) и папка нового SaveMedia.exe внутри неё."""
    work:    Path
    app_dir: Path

    @property
    def ready(self) -> bool:
        """Папка на месте (её могла удалить очистка %TEMP%, пока ждали загрузок)."""
        return (self.app_dir / EXE_NAME).is_file()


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
    """Скачать архив релиза и распаковать в НОВУЮ рабочую папку (у каждой
    попытки своя: остатки прошлой и вторая портативная копия не мешают)."""
    temp = Path(tempfile.gettempdir())
    await asyncio.to_thread(remove_stale_work, temp)
    work = Path(tempfile.mkdtemp(prefix=_WORK_PREFIX, dir=temp))
    try:
        zip_path = work / ASSET_NAME
        async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout,
                                     follow_redirects=True) as client:
            await stream_to_file(client, release.asset_url, str(zip_path), on_progress,
                                 chunk_size=65_536)
        on_progress(None)   # распаковка — индетерминированный прогресс
        app_dir = await asyncio.to_thread(extract_app, zip_path, work / "new")
    except BaseException:
        # Неудачная попытка не оставляет папку на сутки (до remove_stale_work).
        shutil.rmtree(work, ignore_errors=True)
        raise
    return DownloadedRelease(work=work, app_dir=app_dir)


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


def build_install_script() -> str:
    """PowerShell-скрипт установки (параметры — переменные SAVEMEDIA_UPD_*):
      1. отметиться «started» — приложение выходит только после этого;
      2. дождаться выхода приложения;
      3. сохранить копию заменяемых файлов, скопировать новые поверх (robocopy,
         лог в UNILOG — кириллица сохраняется);
      4. при коде robocopy ≥ 8 — вернуть прежние файлы и удалить добавленные;
      5. всегда — запустить приложение; при сбое — метка update_failed.json.
    Ход работы — в транскрипте (отдельный файл: лог robocopy занят им самим)."""
    keep_files = ", ".join(f"'{name}'" for name in _KEEP_FILES)
    keep_dirs = ", ".join(f"'{name}'" for name in _KEEP_DIRS)
    return f"""$ErrorActionPreference = 'Stop'
$new = $env:SAVEMEDIA_UPD_NEW; $install = $env:SAVEMEDIA_UPD_INSTALL
$work = $env:SAVEMEDIA_UPD_WORK; $log = $env:SAVEMEDIA_UPD_LOG
$transcript = $env:SAVEMEDIA_UPD_TRANSCRIPT; $marker = $env:SAVEMEDIA_UPD_MARKER
$retries = $env:SAVEMEDIA_UPD_RETRIES; $exe = [IO.Path]::Combine($install, '{EXE_NAME}')
# Дескриптор процесса приложения — ДО отметки «started»: увидев её, приложение
# выходит, и его PID может достаться чужому процессу. .NET открывает дескриптор
# лениво — берём его явно.
$p = Get-Process -Id ([int]$env:SAVEMEDIA_UPD_PID) -ErrorAction SilentlyContinue
if ($p) {{ try {{ $null = $p.Handle }} catch {{ $p = $null }} }}
[IO.File]::WriteAllText($env:SAVEMEDIA_UPD_STARTED, 'started')
try {{ Start-Transcript -LiteralPath $transcript -Force | Out-Null }} catch {{}}
try {{
$keepFiles = @({keep_files}); $keepDirs = @({keep_dirs})
$rc = -1; $failure = ''
$replaced = New-Object System.Collections.Generic.List[string]
$created = New-Object System.Collections.Generic.List[string]
$backup = [IO.Path]::Combine($work, 'backup')
try {{
    # exe и DLL заняты, пока приложение работает: ждём его выхода.
    if ($p -and -not $p.WaitForExit(60000)) {{
        try {{ $p.Kill() }} catch {{}}
        $p.WaitForExit(10000) | Out-Null
    }}
    $newFull = (Get-Item -LiteralPath $new).FullName.TrimEnd('\\')
    # Время записи новых файлов — «сейчас»: файл с тем же размером и временем
    # robocopy относит к Same/Modified и пропускает (/IM есть не во всех Windows).
    $now = Get-Date
    $files = @(Get-ChildItem -LiteralPath $newFull -Recurse -File -Force)
    foreach ($f in $files) {{ try {{ $f.LastWriteTime = $now }} catch {{}} }}
    # Копия заменяемых файлов и список добавляемых — для отката.
    foreach ($f in $files) {{
        $rel = $f.FullName.Substring($newFull.Length).TrimStart('\\')
        if ($rel.Contains('\\')) {{
            if ($keepDirs -contains $rel.Split('\\')[0]) {{ continue }}
        }} elseif ($keepFiles | Where-Object {{ $rel -like $_ }}) {{ continue }}
        $dst = [IO.Path]::Combine($install, $rel)
        if ([IO.File]::Exists($dst)) {{
            $bak = [IO.Path]::Combine($backup, $rel)
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($bak))
            [IO.File]::Copy($dst, $bak, $true)
            $replaced.Add($rel)
        }} else {{ $created.Add($rel) }}
    }}
    # /E — поверх, ничего не удаляя. Исключения — путями ИСТОЧНИКА: имя без
    # пути совпало бы на любой глубине, путь назначения действует лишь на /PURGE.
    $xd = @($keepDirs | ForEach-Object {{ [IO.Path]::Combine($newFull, $_) }})
    # Маски robocopy с полным путём не принимает — разворачиваем по источнику.
    $xf = @(foreach ($k in $keepFiles) {{
        if ($k.Contains('*')) {{
            Get-ChildItem -LiteralPath $newFull -File -Filter $k | ForEach-Object {{ $_.FullName }}
        }} else {{ [IO.Path]::Combine($newFull, $k) }}
    }})
    $robo = @($newFull, $install, '/E', '/IS', '/IT', "/R:$retries", '/W:1', '/NP', '/NFL',
              '/NDL', "/UNILOG:$log", '/XD') + $xd + @('/XF') + $xf
    & robocopy @robo | Out-Null
    $rc = $LASTEXITCODE
}} catch {{
    $failure = ($_ | Out-String)
    Write-Output $failure
}}
$failed = ($failure -ne '') -or ($rc -ge 8) -or ($rc -lt 0)
if ($failed) {{
    # Откат: прежние файлы — на место, добавленные — прочь. Каждый файл
    # отдельно: занятый (причина сбоя) не должен остановить остальные.
    foreach ($rel in $replaced) {{
        try {{ [IO.File]::Copy([IO.Path]::Combine($backup, $rel),
                               [IO.Path]::Combine($install, $rel), $true) }}
        catch {{ Write-Output "rollback failed: $rel" }}
    }}
    foreach ($rel in $created) {{
        try {{ $added = [IO.Path]::Combine($install, $rel)
               if ([IO.File]::Exists($added)) {{ [IO.File]::Delete($added) }} }}
        catch {{ Write-Output "rollback failed: $rel" }}
    }}
    $code = if ($rc -ge 0) {{ $rc }} else {{ 'error' }}
    $shown = if ($rc -ge 8) {{ $log }} else {{ $transcript }}
    # Метка сбоя — в своём try: занятый файл метки не должен оставить
    # пользователя без приложения.
    try {{
        @{{ code = $code; log = $shown; robocopy_log = $log; transcript = $transcript }} |
            ConvertTo-Json | Set-Content -LiteralPath $marker -Encoding UTF8
    }} catch {{ Write-Output "marker failed: $($_ | Out-String)" }}
}} else {{
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
}}
}} finally {{
    # Перезапуск — всегда, что бы ни случилось выше; переменные установщика
    # приложению не нужны.
    Write-Output "relaunch: $exe"
    try {{ Stop-Transcript | Out-Null }} catch {{}}
    Get-ChildItem Env: | Where-Object {{ $_.Name -like '{_ENV_PREFIX}*' }} |
        ForEach-Object {{ [Environment]::SetEnvironmentVariable($_.Name, $null) }}
    # Не Start-Process: он разбирает [ ] в пути как шаблон.
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $exe
    $psi.WorkingDirectory = $install
    $psi.UseShellExecute = $false
    [System.Diagnostics.Process]::Start($psi) | Out-Null
}}
exit 0
"""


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
                    pid: int | None = None, retries: int = 10) -> InstallLaunch:
    """Записать скрипт в рабочую папку релиза и собрать команду запуска.
    Логи — в %TEMP%: SaveMedia-update.log (robocopy) и
    SaveMedia-update-transcript.log."""
    temp = Path(tempfile.gettempdir())
    work, new_dir = Path(release.work), Path(release.app_dir)
    work.mkdir(parents=True, exist_ok=True)
    started = work / "started"
    started.unlink(missing_ok=True)
    script = work / "install.ps1"
    script.write_text(build_install_script(), encoding="utf-8-sig")  # BOM: PS 5.1 иначе ANSI
    env = _launch_env()
    env.update({f"{_ENV_PREFIX}{key}": str(value) for key, value in {
        "SCRIPT": script, "NEW": new_dir, "INSTALL": install_dir, "WORK": work,
        "PID": os.getpid() if pid is None else pid, "RETRIES": retries,
        "LOG": temp / "SaveMedia-update.log",
        "TRANSCRIPT": temp / "SaveMedia-update-transcript.log",
        "MARKER": marker_path, "STARTED": started,
    }.items()})
    # Код читается из файла внутри -Command: политика выполнения (в т.ч. заданная
    # групповой политикой) действует на -File, но не на scriptblock.
    argv = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-Command",
            f"& ([scriptblock]::Create([IO.File]::ReadAllText($env:{_ENV_PREFIX}SCRIPT)))"]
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
