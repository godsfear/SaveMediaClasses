"""
providers.py — протоколы и реализации провайдеров инструментов.

DownloadProvider — протокол одного загрузчика (yt-dlp, aria2c, …).
  Один экземпляр = одна загрузка. DownloadManager создаёт через фабрику.

Добавить новый провайдер:
  1. Реализовать все методы протокола (проще — наследовать _SubprocessProvider).
  2. Добавить класс в реестр PROVIDERS внизу этого файла.
  Больше ничего менять не нужно: DownloadManager, дропдаун выбора загрузчика
  и auto-режим подхватывают реестр автоматически.
"""

from __future__ import annotations

import asyncio
import hashlib
import locale
import os
import re
import shlex
import shutil
import subprocess
from typing import Callable, ClassVar, Protocol, runtime_checkable

from app_logging import get_logger
from config import (
    safe_str, magnet_btih, THUMBNAIL_TIMEOUT, THUMBNAIL_SOCK_TIMEOUT,
    DEFAULT_ARIA2_PART_DIRNAME,
)
from managers.snapshot import DownloadSnapshot
from managers.tool_resolver import ToolOrigin, ToolResolver


def _split_args(raw: str) -> list[str]:
    """CLI-строка из конфига → список аргументов. Кривые кавычки пользователя
    не роняют запуск: фолбэк — наивный split по пробелам. '' → []."""
    raw = safe_str(raw).strip()
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _decode_cli_output(raw: bytes) -> str:
    """Декодировать UTF-8 или вывод Windows ANSI без символов замены."""
    encodings = ("utf-8", locale.getpreferredencoding(False), "cp1252")
    tried: set[str] = set()
    for encoding in encodings:
        key = encoding.casefold()
        if key in tried:
            continue
        tried.add(key)
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def is_playlist_url(url: str) -> bool:
    """Эвристика «ссылка на плейлист» — для шаблона пути загрузки и пометки
    в метаданных (yt-dlp с --no-playlist сам этого не сообщает)."""
    u = safe_str(url).lower()
    return "list=" in u or "playlist" in u


# ── Протокол ──────────────────────────────────────────────────────────────────

@runtime_checkable
class DownloadProvider(Protocol):
    """Контракт одного загрузчика. DownloadManager работает только с этим интерфейсом."""

    # Ключ в реестре провайдеров и метка источника в событиях/логах/БД.
    SOURCE_NAME: ClassVar[str]
    # Умеет ли провайдер pause/resume (kill процесса + докачка с --continue).
    SUPPORTS_PAUSE: ClassVar[bool]

    def resolve_exe(self) -> str:
        """Вернуть путь к исполняемому файлу или пустую строку если не найден."""
        ...

    def build_command(self, exe: str, snapshot: DownloadSnapshot) -> list[str]:
        """Собрать аргументы командной строки для запуска."""
        ...

    def cancel(self) -> None:
        """Остановить текущий процесс."""
        ...

    def temp_dir(self) -> str:
        """Временная папка текущей загрузки ('' если провайдер её не использует)."""
        ...

    def observe_line(self, line: str) -> None:
        """Понаблюдать строку вывода (вызывается менеджером для КАЖДОЙ строки):
        провайдер собирает из неё своё состояние (например, финальный путь файла)."""
        ...

    def final_path(self) -> str:
        """Путь к скачанному файлу после успешного завершения ('' если неизвестен —
        например, плейлист из многих файлов; тогда у пользователя остаётся папка)."""
        ...

    async def run(self, cmd_args: list[str],
                  on_line: Callable[[str], None],
                  on_finish: Callable[[int], None]) -> None:
        """Запустить процесс, вызывать on_line на каждую строку вывода,
        on_finish с кодом возврата по завершении."""
        ...

    def parse_progress(self, line: str) -> float | None:
        """Распарсить строку вывода и вернуть прогресс 0.0–1.0 или None.
        Может быть @classmethod у провайдеров без состояния парсинга."""
        ...

    def format_status(self, line: str) -> str:
        """Превратить сырую строку прогресса в человекочитаемый статус для UI."""
        ...

    def failure_reason(self, output: str) -> str:
        """Семантическая причина сбоя или пустая строка для общего случая."""
        ...

    @classmethod
    def is_valid_url(cls, url: str) -> bool:
        """Проверить что URL подходит для этого провайдера."""
        ...

    @classmethod
    def supports_proxy(cls, proxy_url: str | None) -> bool:
        """Умеет ли инструмент ходить через этот прокси (None — без прокси)."""
        ...

    @classmethod
    def post_processing_tags(cls) -> list[str]:
        """Теги строк постобработки для отображения в UI."""
        ...


# ── Общая база: запуск/останов внешнего процесса ──────────────────────────────

class _SubprocessProvider:
    """
    Базовая реализация для провайдеров, гоняющих внешний CLI-процесс.

    Инкапсулирует общее: хранение AppPaths, расширение exe, запуск процесса с
    построчным чтением stdout и кросс-платформенную отмену (taskkill /T на
    Windows, killpg на POSIX). PATH дополняется tools_dir/app_dir, чтобы процесс
    находил соседние бинарники (ffmpeg для yt-dlp и т.п.).

    Подклассы реализуют специфику: resolve_exe / build_command / parse_progress /
    is_valid_url / post_processing_tags + объявляют SOURCE_NAME.
    """

    SUPPORTS_PAUSE = False   # умеет ли провайдер pause/resume (kill + докачка)

    def __init__(self, paths, resolver: ToolResolver | None = None) -> None:
        self._paths = paths   # AppPaths — единый источник путей
        self._ext   = ".exe" if os.name == "nt" else ""
        self._proc  = None
        self._resolver = resolver or ToolResolver(paths)
        # Отмена, пришедшая пока процесс ещё создаётся (_proc пуст), — см. run().
        self._cancel_requested = False

    def temp_dir(self) -> str:
        """По умолчанию провайдер качает сразу в папку назначения — temp-папки нет."""
        return ""

    def observe_line(self, line: str) -> None:
        """По умолчанию провайдеру нечего собирать из вывода."""

    def final_path(self) -> str:
        """По умолчанию финальный путь неизвестен."""
        return ""

    @classmethod
    def format_status(cls, line: str) -> str:
        """По умолчанию — строка как есть. Подклассы переопределяют под свой формат."""
        return line.strip()

    @classmethod
    def supports_proxy(cls, proxy_url: str | None) -> bool:
        """Умеет ли инструмент ходить через этот прокси (None — без прокси)."""
        return True

    def failure_reason(self, output: str) -> str:
        return ""

    def cancel(self) -> None:
        self._cancel_requested = True
        if not self._proc or self._proc.returncode is not None:
            return
        try:
            if os.name == "nt":
                # taskkill /T убивает процесс и все его дочерние (ffmpeg/aria2c и др.)
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(self._proc.pid)],
                    capture_output=True,
                )
            else:
                import signal
                os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
        except Exception:
            try:
                self._proc.terminate()
            except Exception:
                get_logger(self.SOURCE_NAME).debug(
                    "Failed to terminate process %s", self._proc.pid, exc_info=True)

    async def run(self, cmd_args: list[str],
                  on_line: Callable[[str], None],
                  on_finish: Callable[[int], None]) -> None:
        startup = None
        if os.name == "nt":
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        env = self._resolver.process_env()

        self._cancel_requested = False
        self._proc = await asyncio.create_subprocess_exec(
            *cmd_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            startupinfo=startup,
            # новая сессия = отдельная группа процессов; killpg убьёт процесс + детей разом
            **({} if os.name == "nt" else {"start_new_session": True}),
        )
        if self._cancel_requested:
            # pause/cancel пришли во время создания процесса, когда _proc был пуст.
            self.cancel()

        # Делим поток и по \n, и по \r: aria2c обновляет строку прогресса возвратом
        # каретки (\r), не переводом строки, поэтому readline() склеивал бы апдейты
        # в один блоб. \r/\n — однобайтовые в UTF-8 и не встречаются внутри
        # многобайтовых символов, поэтому режем на уровне байтов, а декодируем сегменты.
        buf = b""
        while True:
            chunk = await self._proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            segments = re.split(rb"[\r\n]", buf)
            buf = segments.pop()        # последний сегмент может быть неполным
            for seg in segments:
                text = _decode_cli_output(seg).strip()
                if text:
                    on_line(text)
        tail = _decode_cli_output(buf).strip()
        if tail:
            on_line(tail)

        await self._proc.wait()
        on_finish(self._proc.returncode)
        self._proc = None


# ── Реализация: yt-dlp ────────────────────────────────────────────────────────

class YtDlpProvider(_SubprocessProvider):
    """
    Провайдер загрузок на базе yt-dlp.
    Один экземпляр = одна загрузка.
    """

    SOURCE_NAME = "yt-dlp"
    _POST_TAGS = ["[Merger]", "[Metadata]", "[Thumbnails]", "[ExtractAudio]", "[Modify]"]
    _AUTH_ERROR_MARKERS = (
        "sign in to confirm you",
        "use --cookies-from-browser or --cookies for the authentication",
    )

    # Строки вывода, из которых извлекается путь итогового файла. Порядок фаз
    # yt-dlp: download → merge → extract/convert → move; последнее совпадение
    # и есть финальный файл (у плейлиста — последний из файлов).
    _PATH_RES = (
        re.compile(r"^\[download\] Destination: (.+)$"),
        re.compile(r"^\[download\] (.+) has already been downloaded"),
        re.compile(r'^\[Merger] Merging formats into "(.+)"$'),
        re.compile(r"^\[ExtractAudio] Destination: (.+)$"),
        re.compile(r'^\[MoveFiles] Moving file "(?:.+)" to "(.+)"$'),
    )

    def __init__(self, paths, resolver: ToolResolver | None = None) -> None:
        super().__init__(paths, resolver)
        self._final_path = ""

    # ── DownloadProvider protocol ─────────────────────────────────────────────

    def observe_line(self, line: str) -> None:
        for rx in self._PATH_RES:
            m = rx.match(line)
            if m:
                self._final_path = m.group(1).strip()
                return

    def final_path(self) -> str:
        return self._final_path

    def resolve_exe(self) -> str:
        return self._resolver.resolve("yt-dlp").path

    @staticmethod
    def _network_args(s: DownloadSnapshot) -> list[str]:
        """Прокси и cookies — общие для загрузки и запроса метаданных."""
        args: list[str] = []
        if s.proxy_url:
            args.extend(["--proxy", s.proxy_url])
        if s.cookies_enabled and s.cookies_browser != "none":
            args.extend([s.cookies_flag, safe_str(s.cookies_browser)])
        return args

    def _tool_args(self) -> list[str]:
        """Явные пути ffmpeg/deno, когда resolver выбрал managed-копию при живой
        системной: yt-dlp ищет их по PATH, где системные папки идут раньше tools,
        и взял бы не ту версию, что проверена и показана в настройках."""
        args: list[str] = []
        for name, flag, value in (("ffmpeg", "--ffmpeg-location", "{}"),
                                  ("deno", "--js-runtimes", "deno:{}")):
            location = self._resolver.resolve(name)
            # ponytail: флаги только при расхождении с PATH — yt-dlp без EJS не знает
            # --js-runtimes; передавать всегда, когда такие сборки уйдут из обихода.
            if location.origin == ToolOrigin.MANAGED and self._resolver.system(name).found:
                args.extend([flag, value.format(location.path)])
        return args

    def build_command(self, exe: str, snapshot: DownloadSnapshot) -> list[str]:
        s    = snapshot
        args = [exe, *self._network_args(s), *self._tool_args()]

        args.append(s.playlist_flag_on if s.playlist_enabled else s.playlist_flag_off)

        if s.embed_metadata:
            args.extend(_split_args(s.metadata_flags))

        if s.audio_only:
            args.extend(_split_args(s.audio_flags))
        else:
            args.extend(_split_args(s.yt_dlp_args))
            # Пресет качества — ПОСЛЕ extra_args: последний -f переопределяет
            # формат, остальные флаги extra_args продолжают действовать.
            args.extend(_split_args(s.quality_args))
            # Субтитры — только для видео (в аудиофайл их не вшить).
            args.extend(_split_args(s.subtitles_args))

        is_pl  = is_playlist_url(s.url)
        t_name = s.clean_title_template if s.clean_titles else s.title_id_template
        t_path = (
            os.path.join(s.playlist_dir_template, s.playlist_idx_prefix + t_name)
            if s.playlist_enabled and is_pl else t_name
        )
        if s.save_to_source:  t_path = os.path.join(s.source_dir_template, t_path)
        if s.download_path:   t_path = os.path.join(s.download_path, t_path)

        args.extend(["-o", t_path, "--newline", s.url])
        return args

    @classmethod
    def parse_progress(cls, line: str) -> float | None:
        if "[download]" in line and "%" in line:
            m = re.search(r"([0-9.]+)%", line)
            if m:
                try:
                    return float(m.group(1)) / 100.0
                except ValueError:
                    pass  # процент не число — строка не прогресс
        return None

    @classmethod
    def format_status(cls, line: str) -> str:
        return line.replace("[download]", "").strip()

    def failure_reason(self, output: str) -> str:
        normalized = output.casefold().replace("�", "'")
        if any(marker in normalized for marker in self._AUTH_ERROR_MARKERS):
            return "youtube_auth_required"
        return ""

    @classmethod
    def is_valid_url(cls, url: str) -> bool:
        return bool(url.strip())

    @classmethod
    def post_processing_tags(cls) -> list[str]:
        return cls._POST_TAGS

    async def fetch_thumbnail(self, exe: str, snapshot: DownloadSnapshot,
                              connect_timeout: float = THUMBNAIL_SOCK_TIMEOUT,
                              read_timeout: float = THUMBNAIL_TIMEOUT,
                              meta_timeout: float = 20.0) -> tuple:
        """
        Получить thumbnail как JPEG-байты и метаданные из yt-dlp:
          1. --dump-single-json --flat-playlist → метаданные верхнего уровня.
             Для плейлиста: _type="playlist", entries — плоский список без деталей.
             Для видео:     _type="video", thumbnails есть сразу.
          2. Thumbnail берём из самого объекта (видео) или первого entries (плейлист).
          3. httpx скачивает байты превью через прокси снимка (если включён).
        Прокси, cookies и пути зависимостей — те же, что у самой загрузки: иначе при
        обязательном входе метаданные не придут, а запрос уйдёт мимо прокси.
        Возвращает (bytes, meta_dict).
        """
        import json as _json
        import httpx

        url = snapshot.url
        proxy_url = snapshot.proxy_url
        try:
            startup = None
            if os.name == "nt":
                startup = subprocess.STARTUPINFO()
                startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW

            proc = await asyncio.create_subprocess_exec(
                exe, *self._network_args(snapshot), *self._tool_args(),
                "--dump-single-json", "--no-playlist", url,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=self._resolver.process_env(),
                startupinfo=startup,
            )
            try:
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=meta_timeout)
            except asyncio.TimeoutError:
                proc.kill()
                return b"", {}

            if proc.returncode != 0:
                return b"", {}

            data = _json.loads(stdout.decode("utf-8", errors="replace"))

            # Берём лучший thumbnail URL
            thumbnails = data.get("thumbnails") or []
            thumb_url = thumbnails[-1].get("url", "") if thumbnails else ""
            if not thumb_url:
                thumb_url = data.get("thumbnail", "")

            # Добавляем признак плейлиста по URL — _type из --no-playlist не несёт этой инфы
            if is_playlist_url(url):
                data["_is_playlist"] = True

            if not thumb_url:
                return b"", data

            timeout = httpx.Timeout(connect=connect_timeout, read=read_timeout,
                                    write=5.0, pool=5.0)
            async with httpx.AsyncClient(
                proxy=proxy_url,
                timeout=timeout,
                headers={"User-Agent": "Mozilla/5.0"},
                follow_redirects=True,
            ) as client:
                resp = await client.get(thumb_url)
                raw = resp.content

            return (raw if raw else b""), data

        except Exception:
            get_logger(self.SOURCE_NAME).warning("Failed to fetch thumbnail metadata", exc_info=True)
            return b"", {}


# ── Реализация: aria2c ────────────────────────────────────────────────────────

class Aria2cProvider(_SubprocessProvider):
    """
    Самостоятельный загрузчик прямых ссылок (HTTP/HTTPS/FTP/SFTP/magnet/metalink)
    на базе aria2c. В отличие от yt-dlp, не извлекает медиа со страниц — качает
    ровно то, на что указывает URL. Один экземпляр = одна загрузка.
    """

    SOURCE_NAME = "aria2c"
    SUPPORTS_PAUSE = True    # pause = kill процесс, resume = перезапуск с --continue
    _SCHEMES = ("http://", "https://", "ftp://", "sftp://", "magnet:", "metalink:")
    _FILE_EXTS = (".torrent", ".metalink")   # локальные файлы-задания aria2c
    # Расширения «прямых файлов» — в auto-режиме такие ссылки уходят в aria2c
    # (а ссылки на страницы без расширения — в yt-dlp).
    _DIRECT_EXTS = (
        ".torrent", ".metalink",
        ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst",
        ".iso", ".img", ".dmg", ".exe", ".msi", ".deb", ".rpm", ".pkg", ".apk", ".bin",
        ".pdf", ".epub", ".mobi", ".djvu",
        ".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv", ".m4v", ".flv",
        ".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus", ".aac",
    )
    _PROGRESS_RE = re.compile(r"\((\d+)%\)")
    _SIZE_RE     = re.compile(r"(\S+)/(\S+)\(\d+%\)")   # "166MiB/378MiB(44%)"
    _DL_RE       = re.compile(r"DL:([^\s\]]+)")
    _ETA_RE      = re.compile(r"ETA:([^\s\]]+)")
    _GID_RE      = re.compile(r"\[#(\w+)")
    _PART_ID_RE  = re.compile(r"[0-9a-f]{16}")   # имя папки задания внутри .part

    def __init__(self, paths, resolver: ToolResolver | None = None) -> None:
        super().__init__(paths, resolver)
        # У magnet первая под-загрузка — это метаданные (.torrent): свой GID,
        # доходит до 100% на ~десятках КиБ. Реальный контент идёт под СЛЕДУЮЩИМ
        # GID. Чтобы бар не прыгал 100%→0%, прогресс метаданных подавляем.
        self._is_magnet = False
        self._gids: list[str] = []
        # aria2 пишет сразу в финальные имена. Чтобы папка загрузки не засорялась
        # недокачанным, качаем во временную <download>/.part/<id>, а по успеху
        # переносим содержимое в саму папку загрузки.
        self._part_dir   = ""
        self._final_dir  = ""
        self._final_path = ""   # заполняется в _move_to_final

    # ── DownloadProvider protocol ─────────────────────────────────────────────

    def temp_dir(self) -> str:
        """Временная папка <download>/.part/<id> текущей загрузки ('' для seed)."""
        return self._part_dir

    def final_path(self) -> str:
        return self._final_path

    def resolve_exe(self) -> str:
        return self._resolver.resolve("aria2c").path

    def build_command(self, exe: str, snapshot: DownloadSnapshot) -> list[str]:
        s    = snapshot
        # Страховка для путей мимо оркестратора (возобновление, раздача из
        # истории): с SOCKS-прокси aria2c молча пошёл бы напрямую.
        if not self.supports_proxy(s.proxy_url):
            raise ValueError(f"aria2c does not support SOCKS proxies: {s.proxy_url}")
        low  = safe_str(s.url).strip().lower()
        self._is_magnet = low.startswith("magnet:")
        self._gids = []   # сброс на каждый запуск: важно для resume (иначе фаза
                          # метаданных magnet не подавится — _gids уже был ≥2)

        # Режим РАЗДАЧИ: файлы уже в папке загрузки (без .part, без перемещения),
        # aria2 проверит их и начнёт сидировать (флаги из конфига, seed_args).
        if s.seed:
            self._final_dir = ""
            self._part_dir  = ""
            args = [exe, *_split_args(s.aria2_seed_args)]
            if safe_str(s.download_path):
                args.append(f"--dir={safe_str(s.download_path)}")
            if s.proxy_url:
                args.append(f"--all-proxy={s.proxy_url}")
            args.append(s.url)
            return args

        # Фиксированные флаги aria2c берём из конфига (snapshot.aria2_args), а не
        # из кода. Их назначение важно для логики (summary-interval=0 — парсинг
        # прогресса, auto-save-interval=1 — pause/resume, continue/seed-time).
        args = [exe, *_split_args(s.aria2_args)]

        # Контент с хешами кусков (торрент/metalink): сверить уже лежащие в
        # .part файлы. Без этого брошенная загрузка без контрольного .aria2
        # (приложение убили, .aria2 потерян) при повторном добавлении
        # перезаписывалась бы с нуля (--allow-overwrite=true); с проверкой
        # aria2 хеширует имеющееся и докачивает только недостающие куски.
        # Для http/ftp без контрольных сумм флаг эффекта не имеет — добавляем
        # структурно и только там, где он работает (как --dir/--all-proxy).
        if (self._is_magnet or low.startswith("metalink:")
                or low.endswith((".torrent", ".metalink"))):
            args.append("--check-integrity=true")

        # Качаем во временную подпапку <part_dirname>/<id>; финал — папка загрузки.
        # id = SHA-256(url)[:16] (64 бита): детерминирован, поэтому повторное
        # добавление той же ссылки попадает в ту же папку → aria2 докачивает с
        # --continue. Разные ссылки практически не сталкиваются (коллизия ~n²/2⁶⁵).
        self._final_dir = safe_str(s.download_path)
        part_id = hashlib.sha256(safe_str(s.url).encode("utf-8")).hexdigest()[:16]
        part_dirname = _part_dirname(s.aria2_part_dirname)
        self._part_dir  = (os.path.join(self._final_dir, part_dirname, part_id)
                           if self._final_dir else "")
        dl_dir = self._part_dir or self._final_dir
        if dl_dir:
            args.append(f"--dir={dl_dir}")

        if s.proxy_url:
            args.append(f"--all-proxy={s.proxy_url}")

        args.append(s.url)
        return args

    async def run(self, cmd_args: list[str],
                  on_line: Callable[[str], None],
                  on_finish: Callable[[int], None]) -> None:
        """Запуск aria2c во временную папку + перенос результата по успеху.

        Перехватываем код возврата базового run(): при rc==0 переносим
        содержимое .part/<id> в папку загрузки; провал переноса → код ошибки.
        """
        if self._part_dir:
            os.makedirs(self._part_dir, exist_ok=True)

        captured: dict[str, int] = {}
        await super().run(cmd_args, on_line, lambda rc: captured.__setitem__("rc", rc))
        rc = captured.get("rc", 1)

        if rc == 0 and self._part_dir and self._part_dir != self._final_dir:
            try:
                self._move_to_final()
            except Exception:
                get_logger(self.SOURCE_NAME).exception("Failed to move from .part to download dir")
                on_finish(1)
                return

        on_finish(rc)

    def _move_to_final(self) -> None:
        """Перенести готовые файлы из .part/<id> в папку загрузки.

        Остаточные .aria2 (контрольные) пропускаем. Существующее в папке загрузки
        не трогаем: если имя занято, результат целиком ложится в свободную подпапку
        «name (N)» под ИСХОДНЫМИ именами. Переименовывать сам контент нельзя:
        раздача ищет его по имени из торрента (см. seed_dir) и иначе дописывала бы
        куски в одноимённый чужой файл. В конце убираем временную подпапку и, если
        опустела, родительский .part."""
        names = [n for n in os.listdir(self._part_dir) if not n.endswith(".aria2")]
        target = self._final_dir
        if any(os.path.exists(os.path.join(target, n)) for n in names):
            first = os.path.join(self._part_dir, names[0])
            base = names[0] if os.path.isdir(first) else os.path.splitext(names[0])[0]
            target = _free_dir(os.path.join(self._final_dir, base))
        os.makedirs(target, exist_ok=True)
        moved: list[str] = []
        for name in names:
            dst = os.path.join(target, name)
            shutil.move(os.path.join(self._part_dir, name), dst)
            moved.append(dst)
        # Один файл/папка торрента → это и есть результат; несколько — папка.
        self._final_path = moved[0] if len(moved) == 1 else (target if moved else "")
        shutil.rmtree(self._part_dir, ignore_errors=True)
        try:
            os.rmdir(os.path.dirname(self._part_dir))   # .part — только если пуста
        except OSError:
            pass  # не пуста (другие докачки) — так и задумано

    @staticmethod
    def seed_dir(download_path: str, file_path: str) -> str:
        """--dir для раздачи: aria2 ищет в ней контент по имени из торрента.
        Результат торрента — один элемент (файл или корневая папка), значит нужен
        его родитель: при конфликте имён это «name (N)», а не папка загрузки.
        Старые записи без file_path (и результат из нескольких элементов) — папка загрузки."""
        if file_path and os.path.normcase(file_path) != os.path.normcase(download_path):
            return os.path.dirname(file_path)
        return download_path

    @classmethod
    def clean_temp_dirs(cls, download_dir: str, exclude: "set[str] | None" = None,
                        part_dirname: str = ".part") -> tuple[int, int]:
        """Удалить временные подпапки <download_dir>/<part_dirname> (незавершённые/
        отложенные докачки). exclude — абсолютные пути активных загрузок, их пропускаем.

        Возвращает (число удалённых папок, освобождено байт). Имя temp-подпапки берётся
        из конфига (Aria2cConfig.part_dirname). Очистка только ручная (эта функция).
        """
        exclude = {os.path.abspath(p) for p in (exclude or set())}
        root = os.path.join(safe_str(download_dir), _part_dirname(part_dirname))
        if not safe_str(download_dir) or not os.path.isdir(root):
            return (0, 0)

        removed = freed = 0
        for name in os.listdir(root):
            sub = os.path.join(root, name)
            # Удаляем только папки заданий (<sha256(url)[:16]>), чужое внутри не трогаем.
            if (not cls._PART_ID_RE.fullmatch(name) or not os.path.isdir(sub)
                    or os.path.abspath(sub) in exclude):
                continue
            size = _dir_size(sub)
            shutil.rmtree(sub, ignore_errors=True)
            if not os.path.exists(sub):
                removed += 1
                freed += size
        try:
            os.rmdir(root)   # убрать сам .part, если опустел
        except OSError:
            pass  # не опустел — так и задумано
        return (removed, freed)

    @classmethod
    def _is_real_progress(cls, line: str) -> bool:
        """Истинная строка прогресса контента — не сидинг и не служебная фаза.

        У magnet есть фаза скачивания метаданных и фаза сидинга — их проценты
        не относятся к прогрессу файла, иначе бар скачет на 100% и застревает.
        """
        if "SEED" in line:                 # фаза раздачи — игнорируем
            return False
        if "[#" not in line:               # не строка-сводка aria2 по загрузке
            return False
        return cls._PROGRESS_RE.search(line) is not None

    def parse_progress(self, line: str) -> float | None:
        # Строка прогресса вида: [#7d2e8c 4.5MiB/10MiB(45%) CN:5 DL:2.3MiB ETA:2s]
        if not self._is_real_progress(line):
            return None
        # magnet: пока не появился ВТОРОЙ GID, идёт фаза метаданных — её 100%
        # к прогрессу файла не относится, поэтому подавляем.
        if self._is_magnet:
            m = self._GID_RE.search(line)
            gid = m.group(1) if m else ""
            if gid and gid not in self._gids:
                self._gids.append(gid)
            if len(self._gids) < 2:
                return None
        try:
            return min(int(self._PROGRESS_RE.search(line).group(1)) / 100.0, 1.0)
        except (ValueError, AttributeError):
            return None

    @classmethod
    def format_status(cls, line: str) -> str:
        # Строка деталей под баром (процент отдельно показывает _pct_text):
        # "166MiB/378MiB  •  2.3MiB/s  •  ETA 2s" из сырой сводки aria2.
        size = cls._SIZE_RE.search(line)
        dl   = cls._DL_RE.search(line)
        eta  = cls._ETA_RE.search(line)
        parts = []
        if size: parts.append(f"{size.group(1)}/{size.group(2)}")
        if dl:   parts.append(f"{dl.group(1)}/s")
        if eta:  parts.append(f"ETA {eta.group(1)}")
        return "  •  ".join(parts)

    @classmethod
    def supports_proxy(cls, proxy_url: str | None) -> bool:
        """aria2c понимает только HTTP(S)-прокси (--all-proxy), SOCKS — нет."""
        return not proxy_url or proxy_url.split("://", 1)[0].lower() in ("http", "https")

    @classmethod
    def is_valid_url(cls, url: str) -> bool:
        # Схема (http/ftp/magnet/…) ИЛИ локальный файл-задание (.torrent/.metalink).
        u = url.strip().lower()
        return u.startswith(cls._SCHEMES) or u.endswith(cls._FILE_EXTS)

    @classmethod
    def claims_url(cls, url: str) -> bool:
        """Auto-режим: True если ссылка ведёт на ФАЙЛ/торрент (→ aria2c), иначе это
        страница для извлечения (→ yt-dlp). magnet/metalink и пути с файловым
        расширением — наши; query/fragment отбрасываем перед проверкой расширения."""
        u = url.strip().lower()
        if u.startswith(("magnet:", "metalink:")):
            return True
        path = u.split("?", 1)[0].split("#", 1)[0]
        return path.endswith(cls._DIRECT_EXTS)

    @classmethod
    def post_processing_tags(cls) -> list[str]:
        return []


# ── Реестр провайдеров — единственный источник истины ────────────────────────
#
# Ключ = SOURCE_NAME провайдера; он же ключ provider_factories в DownloadManager,
# значение дропдауна выбора загрузчика в UI и поле source в событиях/БД.
# Добавить провайдер = реализовать класс + строка здесь; UI и менеджер
# подхватывают его автоматически.

PROVIDERS: dict[str, type] = {
    YtDlpProvider.SOURCE_NAME:  YtDlpProvider,
    Aria2cProvider.SOURCE_NAME: Aria2cProvider,
}

DEFAULT_PROVIDER = YtDlpProvider.SOURCE_NAME


def provider_factories(
    paths, resolver: ToolResolver | None = None,
) -> dict[str, Callable[[], DownloadProvider]]:
    """Фабрики провайдеров для DownloadManager (один экземпляр = одна загрузка)."""
    return {key: (lambda cls=cls: cls(paths, resolver)) for key, cls in PROVIDERS.items()}


def resolve_provider_for_url(url: str) -> str:
    """Auto-режим: ссылку забирает первый провайдер реестра, заявивший на неё
    права (classmethod claims_url — например, файл/торрент → aria2c). Никто не
    заявил → провайдер по умолчанию (yt-dlp, извлечение со страниц). Новый
    провайдер участвует в auto-выборе, просто объявив claims_url."""
    for key, cls in PROVIDERS.items():
        claims = getattr(cls, "claims_url", None)
        if claims is not None and claims(url):
            return key
    return DEFAULT_PROVIDER


def extract_download_urls(text: str) -> list:
    """Строки-ссылки из произвольного текста (буфер обмена): схема загрузки
    (http/https/ftp/sftp/magnet/metalink) либо файл-задание (.torrent/.metalink).
    Произвольный текст, числа, обрывки документов — отбрасываются."""
    from config import parse_url_lines
    return [u for u in parse_url_lines(text) if Aria2cProvider.is_valid_url(u)]


def _bdecode(data: bytes, i: int = 0):
    """Минимальный bencode-декодер (int/str/list/dict). Возвращает (значение, next_i)."""
    t = data[i:i + 1]
    if t == b"i":                                  # integer: i<num>e
        e = data.index(b"e", i)
        return int(data[i + 1:e]), e + 1
    if t == b"l":                                  # list: l...e
        i += 1; out = []
        while data[i:i + 1] != b"e":
            v, i = _bdecode(data, i); out.append(v)
        return out, i + 1
    if t == b"d":                                  # dict: d(key val)...e
        i += 1; out = {}
        while data[i:i + 1] != b"e":
            k, i = _bdecode(data, i)
            v, i = _bdecode(data, i)
            out[k] = v
        return out, i + 1
    colon = data.index(b":", i)                    # string: <len>:<bytes>
    n = int(data[i:colon]); start = colon + 1
    return data[start:start + n], start + n


def torrent_name(path: str) -> str:
    """Настоящее имя содержимого из .torrent (info.name) — оно в метаданных торрента
    и не зависит от того, как назван сам .torrent-файл. '' если прочитать не удалось."""
    try:
        with open(path, "rb") as f:
            meta, _ = _bdecode(f.read())
        info = meta.get(b"info", {}) if isinstance(meta, dict) else {}
        name = info.get(b"name.utf-8") or info.get(b"name")
        if isinstance(name, bytes):
            return name.decode("utf-8", "replace").strip()
    except Exception:
        get_logger("aria2c").warning("Failed to read torrent name: %s", path, exc_info=True)
    return ""


def torrent_infohash(path: str) -> str:
    """btih (v1) из .torrent: SHA-1 от ИСХОДНЫХ байтов словаря info (не перекодируем —
    иначе хеш разойдётся с реальным). Совпадает с btih из magnet того же контента.
    '' если прочитать не удалось. (v2-торренты с SHA-256 не покрываем — редкость.)"""
    try:
        with open(path, "rb") as f:
            data = f.read()
        if data[:1] != b"d":
            return ""
        i = 1
        while i < len(data) and data[i:i + 1] != b"e":
            key, i = _bdecode(data, i)
            start = i
            _val, i = _bdecode(data, i)       # сдвигает i на конец значения
            if key == b"info":
                import hashlib
                return hashlib.sha1(data[start:i]).hexdigest()
    except Exception:
        get_logger("aria2c").warning("Failed to compute torrent infohash: %s", path, exc_info=True)
    return ""


def content_hash(url: str) -> str:
    """Единый ключ контента для дедупликации (нижний регистр hex), '' если неприменимо:
    btih у magnet (из самой ссылки), infohash у локального .torrent. У http/yt-dlp хеша нет."""
    u = safe_str(url).strip()
    low = u.lower()
    if low.startswith("magnet:"):
        return magnet_btih(u)
    if low.endswith(".torrent"):
        return torrent_infohash(u)
    return ""


def _part_dirname(raw: str) -> str:
    """Имя служебной temp-папки из конфига. Допустимо только простое имя внутри
    папки загрузки: '..', абсолютный или вложенный путь увели бы --dir и ручную
    очистку (она удаляет каталоги) за её пределы — тогда берём дефолт."""
    name = safe_str(raw).strip()
    if name in ("", ".", "..") or os.path.isabs(name) or os.path.basename(name) != name:
        return DEFAULT_ARIA2_PART_DIRNAME
    return name


def _free_dir(base: str) -> str:
    """Первый несуществующий путь вида 'base (N)' — папка результата при конфликте имён."""
    n = 1
    while os.path.exists(f"{base} ({n})"):
        n += 1
    return f"{base} ({n})"


def _dir_size(path: str) -> int:
    """Суммарный размер файлов в каталоге (рекурсивно), байт."""
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass  # файл исчез во время обхода — размер не важен
    return total
