"""
providers.py — провайдеры загрузки (yt-dlp, aria2c, …) и их реестр.

DownloadProvider (ABC) — контракт одного загрузчика; один экземпляр = одна
загрузка. Всё, что знает об инструменте (URL, прокси, превью, временные папки,
шум в выводе, имя для карточки, опции снимка), — методы провайдера с
безопасными значениями по умолчанию.

Добавить новый провайдер:
  1. Унаследовать SubprocessProvider, объявить SOURCE_NAME и свои Options.
  2. Добавить класс в DEFAULT_PROVIDER_CLASSES внизу файла.
Больше ничего менять не нужно: менеджер, оркестратор, история, буфер обмена
и дропдаун выбора загрузчика работают через ProviderRegistry.
"""

from __future__ import annotations

import asyncio
import hashlib
import functools
import locale
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Iterable
from urllib.parse import urlsplit

from app_logging import get_logger
from events import ProgressDetail
from config import (
    safe_str, magnet_btih, THUMBNAIL_TIMEOUT, THUMBNAIL_SOCK_TIMEOUT,
    DEFAULT_VIDEO_ARGS, DEFAULT_ARIA2_ARGS, DEFAULT_ARIA2_PART_DIRNAME, PART_DIRNAME,
    LEGACY_ARIA2_ARGS_ALL,
    download_display_name, parse_url_lines, redact_url,
)
from managers.infra.process import request_kill_tree, run_process, spawn
from managers.snapshot import DownloadSnapshot, ProviderOptions
from managers.tool_resolver import ToolOrigin, ToolResolver

if TYPE_CHECKING:
    from state import AppState


def _split_args(raw: str) -> list[str]:
    """CLI-строка из конфига → список аргументов. '' → [].

    Windows — по правилам самой Windows (CommandLineToArgvW), как разбирают
    командную строку yt-dlp и aria2c: обратная косая в путях — обычный символ
    (C:\\Users\\me), «\\"» — кавычка внутри аргумента. POSIX-разбор shlex
    съедал «\\» в путях. Другие ОС — shlex; кривые кавычки пользователя не
    роняют запуск: фолбэк — наивный split по пробелам."""
    raw = safe_str(raw).strip()
    if not raw:
        return []
    if os.name == "nt":
        return _windows_split(raw)
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _windows_split(raw: str) -> list[str]:
    import ctypes
    from ctypes import wintypes
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    count = ctypes.c_int()
    # Первый токен Windows разбирает по правилам имени программы — подставляем
    # своё имя и отбрасываем его.
    argv = shell32.CommandLineToArgvW("x " + raw, ctypes.byref(count))
    if not argv:
        return raw.split()
    try:
        return [argv[i] for i in range(1, count.value)]
    finally:
        kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))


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


def user_ytdlp_config() -> str:
    """Общий конфиг yt-dlp пользователя — первый существующий в порядке yt-dlp
    («User Configuration» в README yt-dlp), без файлов в корне домашней папки
    (~/yt-dlp.conf): её могут выбрать папкой загрузки. '' — конфига нет."""
    home = os.path.expanduser("~")
    dirs = [os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")]
    if os.environ.get("APPDATA"):
        dirs.append(os.environ["APPDATA"])
    candidates = [path for base in dirs for path in (
        os.path.join(base, "yt-dlp.conf"),
        os.path.join(base, "yt-dlp", "config"),
        os.path.join(base, "yt-dlp", "config.txt"))]
    candidates += [os.path.join(home, ".yt-dlp", "config"),
                   os.path.join(home, ".yt-dlp", "config.txt")]
    return next((path for path in candidates if os.path.isfile(path)), "")


def is_playlist_url(url: str) -> bool:
    """Эвристика «ссылка на плейлист» — для шаблона пути загрузки и пометки
    в метаданных (yt-dlp с --no-playlist сам этого не сообщает)."""
    u = safe_str(url).lower()
    return "list=" in u or "playlist" in u


# ── Контракт ──────────────────────────────────────────────────────────────────

@dataclass
class Attempt:
    """Одна попытка загрузки: argv и то, что провайдер узнаёт о ней по ходу.

    Создаёт build_command; run, observe_line и parse_progress работают с ней,
    итог читается из final_path. Состояния попытки у экземпляра провайдера
    нет — порядок вызовов ничего не настраивает неявно, а повтор (пауза →
    продолжить) начинает с чистой попытки."""
    argv:       list[str]
    temp_dir:   str = ""     # временная папка (yt-dlp: -P temp; aria2c: .part/<id>)
    final_dir:  str = ""     # aria2c: куда перенести результат из temp_dir
    playlist:   bool = False # yt-dlp: файлов много — итогового пути нет
    # aria2c, двухфазная загрузка (метаданные magnet, скачивание .torrent или
    # .metalink по ссылке): начало GID первой фазы (aria2 печатает 6 знаков).
    # Её сводки — не прогресс контента.
    first_phase_gid: str = ""
    final_path: str = ""     # скачанный файл или папка после успеха; '' — неизвестен
    # aria2c: .torrent записи сохраняется в torrents/ (keep_as) — раздача берёт
    # его, не ища метаданные у пиров. keep_move: метаданные magnet из .part/<id>
    # переносятся после загрузки; иначе — копия локального .torrent при старте.
    keep_torrent: str = ""
    keep_as:      str = ""
    keep_move:    bool = False
    # aria2c: итог по его отчёту — пути из «Download Results»; из .part
    # переносится только он.
    results:      list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SeedCheck:
    """Итог проверки перед раздачей. verdict: "ok" | "changed" (неполный или
    изменённый контент) | "unchecked" (проверить не удалось); torrent —
    локальный .torrent, с которого стартует раздача ('' — ссылка записи)."""
    verdict: str
    torrent: str = ""


class DownloadProvider(ABC):
    """Контракт одного загрузчика. Ядро работает только с ним и с реестром."""

    # Ключ в реестре и метка источника в событиях/логах/БД.
    SOURCE_NAME: ClassVar[str]
    # pause/resume: kill процесса + докачка с --continue.
    SUPPORTS_PAUSE: ClassVar[bool] = False
    # Превью и метаданные (fetch_thumbnail); без них имя пишет оркестратор.
    SUPPORTS_METADATA: ClassVar[bool] = False
    # Раздача скачанного (snapshot.seed): торрент/metalink.
    SUPPORTS_SEED: ClassVar[bool] = False
    # Опции снимка этого провайдера (флаги, шаблоны — из настроек).
    Options: ClassVar[type[ProviderOptions]] = ProviderOptions

    def __init__(self, paths, resolver: ToolResolver | None = None) -> None:
        self._paths = paths   # AppPaths — единый источник путей
        self._resolver = resolver or ToolResolver(paths)

    @abstractmethod
    def resolve_exe(self) -> str:
        """Путь к исполняемому файлу или '' если не найден."""

    @abstractmethod
    def build_command(self, exe: str, snapshot: DownloadSnapshot) -> Attempt:
        """Попытка: аргументы командной строки и её состояние."""

    @abstractmethod
    async def run(self, attempt: Attempt,
                  on_line: Callable[[str], None],
                  on_finish: Callable[[int], None]) -> None:
        """Запустить процесс: on_line на каждую строку вывода, on_finish(код)."""

    @abstractmethod
    def cancel(self) -> None:
        """Остановить текущий процесс (без ожидания)."""

    @abstractmethod
    def parse_progress(self, attempt: Attempt, line: str) -> float | None:
        """Прогресс 0.0–1.0 из строки вывода или None."""

    @classmethod
    @abstractmethod
    def is_valid_url(cls, url: str) -> bool:
        """Подходит ли ссылка этому провайдеру."""

    @classmethod
    def content_key(cls, url: str) -> str:
        """Ключ контента для распознавания повторов независимо от формы ссылки
        (magnet и .torrent одного торрента — один контент); '' — нет ключа,
        повтор узнаётся по самой ссылке."""
        return ""

    # ── Граница argv ──────────────────────────────────────────────────────────

    @staticmethod
    def _url_arg(url: str) -> str:
        """URL для командной строки. Значение на «-» инструмент принял бы за
        опцию (`--conf-path=…`, `--exec …` — вплоть до запуска чужих команд):
        отказ, который менеджер покажет как сбой загрузки. Это последняя
        граница — её проходят и ссылки из старых записей истории."""
        value = safe_str(url).strip()
        if not value or value.startswith("-"):
            raise ValueError(f"Refusing a URL that looks like an option: {url!r}")
        return value

    # ── С безопасными значениями по умолчанию ─────────────────────────────────

    @classmethod
    def options_of(cls, snapshot: DownloadSnapshot) -> ProviderOptions:
        """Опции снимка; чужие (снимок другого провайдера) — дефолты, а не сбой."""
        return snapshot.options if isinstance(snapshot.options, cls.Options) else cls.Options()

    def observe_line(self, attempt: Attempt, line: str) -> None:
        """Собрать своё из КАЖДОЙ строки вывода (например, итоговый путь)."""

    def failure_reason(self, output: str, proxied: bool = False) -> str:
        """Семантическая причина сбоя или '' для общего случая. proxied —
        загрузка шла через прокси."""
        return ""

    def temp_dir_for(self, snapshot: DownloadSnapshot) -> str:
        """Временная папка загрузки ('' — качает сразу в папку назначения).
        Из снимка, а не из процесса: её знает и задача в очереди."""
        return ""

    @classmethod
    def format_status(cls, line: str) -> ProgressDetail:
        """Строка прогресса → части статуса для карточки (переводит она)."""
        return ProgressDetail(raw=line.strip())

    @classmethod
    def post_processing_tags(cls) -> list[str]:
        """Метки строк постобработки (карточка показывает «обработка»)."""
        return []

    @classmethod
    def is_readout(cls, line: str) -> bool:
        """Периодическая строка-сводка (шум): при раздаче логируется редко."""
        return False

    @classmethod
    def supports_proxy(cls, proxy_url: str | None) -> bool:
        """Умеет ли инструмент ходить через этот прокси (None — без прокси)."""
        return True

    @classmethod
    def is_torrent(cls, url: str) -> bool:
        """Ссылка — торрент (magnet, .torrent): у него прокси действует только
        на HTTP-часть (трекеры), пиры — напрямую."""
        return False

    @classmethod
    def proxy_trackers_only(cls, snapshot: DownloadSnapshot) -> bool:
        """Прокси включён, но для этой загрузки действует только на трекеры —
        пользователя предупреждают (R127)."""
        return bool(snapshot.proxy_url) and cls.is_torrent(snapshot.url)

    @classmethod
    def claims_url(cls, url: str) -> bool:
        """Auto-режим: забирает ли провайдер ссылку себе."""
        return False

    @classmethod
    def is_link(cls, text: str) -> bool:
        """Строка из буфера обмена — ссылка для этого провайдера (а не просто текст)."""
        return False

    @classmethod
    def display_name(cls, url: str) -> str:
        """Имя для карточки/истории до прихода метаданных."""
        return download_display_name(url)

    @classmethod
    def seed_dir(cls, download_path: str, file_path: str) -> str:
        """Папка, где раздача найдёт скачанный контент."""
        return download_path

    @classmethod
    def clean_temp(cls, download_dir: str, exclude: set[str],
                   options: ProviderOptions) -> tuple[int, int]:
        """Удалить брошенные временные папки (кроме exclude) → (папок, байт)."""
        return (0, 0)

    async def fetch_thumbnail(self, exe: str, snapshot: DownloadSnapshot,
                              connect_timeout: float = THUMBNAIL_SOCK_TIMEOUT,
                              read_timeout: float = THUMBNAIL_TIMEOUT,
                              meta_timeout: float = 20.0) -> tuple[bytes, dict]:
        """(JPEG-байты превью, метаданные) — у провайдеров с SUPPORTS_METADATA."""
        return b"", {}

    async def check_seed_content(self, snapshot: DownloadSnapshot, content_root: str,
                                 infohash: str = "") -> SeedCheck:
        """Перед раздачей: цел ли контент на диске — без записи в него.
        infohash — ключ контента записи. Провайдер без проверки — "ok"."""
        return SeedCheck("ok")


# ── Общая база: запуск/останов внешнего процесса ──────────────────────────────

class SubprocessProvider(DownloadProvider):
    """
    Провайдер, гоняющий внешний CLI-процесс: запуск с построчным чтением
    stdout и отмена всего дерева процессов. PATH дополняется папкой tools,
    чтобы процесс находил соседние бинарники (ffmpeg для yt-dlp и т.п.).
    """

    def __init__(self, paths, resolver: ToolResolver | None = None) -> None:
        super().__init__(paths, resolver)
        self._proc  = None
        # Отмена, пришедшая пока процесс ещё создаётся (_proc пуст), — см. run().
        self._cancel_requested = False

    async def _prepare(self, attempt: Attempt) -> None:
        """Подготовка перед запуском процесса (папки и т.п.); отмена за это
        время учитывается сразу после запуска."""

    def cancel(self) -> None:
        self._cancel_requested = True
        if not self._proc or self._proc.returncode is not None:
            return
        # Дерево целиком (yt-dlp → ffmpeg/deno); без ожидания — вызывается из
        # синхронных обработчиков UI (пауза/отмена), цикл событий не блокируем.
        if not request_kill_tree(self._proc.pid):
            try:
                self._proc.terminate()      # хотя бы сам процесс
            except ProcessLookupError:
                pass

    async def run(self, attempt: Attempt,
                  on_line: Callable[[str], None],
                  on_finish: Callable[[int], None]) -> None:
        self._cancel_requested = False
        await self._prepare(attempt)
        self._proc = await spawn(attempt.argv, env=self._resolver.process_env())
        if self._cancel_requested:
            # pause/cancel пришли во время подготовки или создания процесса,
            # когда _proc был пуст.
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

@dataclass(frozen=True)
class YtDlpOptions(ProviderOptions):
    """Опции yt-dlp в снимке. Флаги и шаблоны — из конфига; пресеты качества
    и субтитров разрешаются в аргументы в момент снимка (повтор из истории
    скачает в том же качестве). Имена полей = ключи плоских params ≤ 1.2.x."""
    cookies_enabled:  bool = False
    cookies_browser:  str = "none"
    playlist_enabled: bool = False
    embed_metadata:   bool = False
    audio_only:       bool = False
    yt_dlp_args:      str = ""
    clean_titles:     bool = False
    save_to_source:   bool = False
    cookies_flag:          str = "--cookies-from-browser"
    playlist_flag_on:      str = "--yes-playlist"
    playlist_flag_off:     str = "--no-playlist"
    metadata_flags:        str = "--embed-metadata --embed-thumbnail"
    audio_flags:           str = "-x --audio-format mp3 --audio-quality 0"
    video_flags:           str = DEFAULT_VIDEO_ARGS
    quality_args:          str = ""   # '' = best, формат решает extra_args
    subtitles_args:        str = ""   # '' = без субтитров
    clean_title_template:  str = "%(title)s.%(ext)s"
    title_id_template:     str = "%(title)s [%(id)s].%(ext)s"
    playlist_dir_template: str = "%(playlist_title)s"
    playlist_idx_prefix:   str = "%(playlist_index)s - "
    source_dir_template:   str = "%(extractor_key)s"

    @classmethod
    def from_state(cls, state: "AppState") -> "YtDlpOptions":
        p = state.ytdlp.parameters
        return cls(
            cookies_enabled=p.cookies.active,
            cookies_browser=p.cookies.browser,
            playlist_enabled=p.playlist.state,
            embed_metadata=p.embed_metadata.state,
            audio_only=p.audio_only.state,
            yt_dlp_args=p.extra_args.value if p.extra_args.state else "",
            clean_titles=p.clean_titles.state,
            save_to_source=p.save_to_source.state,
            cookies_flag=p.cookies.flag,
            playlist_flag_on=p.playlist.flag_on,
            playlist_flag_off=p.playlist.flag_off,
            metadata_flags=p.embed_metadata.args,
            audio_flags=p.audio_only.args,
            video_flags=p.video.args,
            quality_args=p.quality.selected_args(),
            subtitles_args=p.subtitles.selected_args(state.language),
            clean_title_template=p.clean_titles.template_on,
            title_id_template=p.clean_titles.template_off,
            playlist_dir_template=p.playlist.dir_template,
            playlist_idx_prefix=p.playlist.idx_prefix,
            source_dir_template=p.save_to_source.dir_template,
        )

    def with_live(self, state: "AppState") -> "YtDlpOptions":
        # После сбоя «войдите в аккаунт» пользователь включает cookies — повтор
        # должен их взять; на частичные файлы они не влияют.
        c = state.ytdlp.parameters.cookies
        return replace(self, cookies_enabled=c.active, cookies_browser=c.browser,
                       cookies_flag=c.flag)

    def tags(self) -> list[str]:
        return [key for key, on in (("tag_mp3", self.audio_only),
                                    ("tag_cookies", self.cookies_enabled)) if on]

    def result_folder(self, download_path: str, extractor: str) -> str:
        if self.save_to_source and extractor and download_path:
            return os.path.join(download_path, extractor)
        return download_path


class YtDlpProvider(SubprocessProvider):
    """
    Провайдер загрузок на базе yt-dlp.
    Один экземпляр = одна загрузка.
    """

    SOURCE_NAME = "yt-dlp"
    SUPPORTS_METADATA = True
    Options = YtDlpOptions
    _POST_TAGS = ["[Merger]", "[Metadata]", "[Thumbnails]", "[ExtractAudio]", "[Modify]"]
    _AUTH_ERROR_MARKERS = (
        "sign in to confirm you",
        "use --cookies-from-browser or --cookies for the authentication",
    )
    # Прокси не отвечает: HTTP — ProxyError, SOCKS — соединение SocksHTTP(S)Connection.
    _PROXY_ERROR_MARKERS = ("unable to connect to proxy", "sockshttpconnection(",
                            "sockshttpsconnection(")

    # Строки вывода, из которых извлекается путь итогового файла. Порядок фаз
    # yt-dlp: download → merge → extract/convert → move; последнее совпадение
    # и есть финальный файл (у плейлиста — последний из файлов).
    _PROGRESS_RE = re.compile(r"^\[download\]\s+([0-9.]+)%\s+of\b")
    _PATH_RES = (
        re.compile(r"^\[download\] Destination: (.+)$"),
        re.compile(r"^\[download\] (.+) has already been downloaded"),
        re.compile(r'^\[Merger] Merging formats into "(.+)"$'),
        re.compile(r"^\[ExtractAudio] Destination: (.+)$"),
        re.compile(r'^\[MoveFiles] Moving file "(?:.+)" to "(.+)"$'),
    )

    def temp_dir_for(self, snapshot: DownloadSnapshot) -> str:
        """Временные файлы yt-dlp (.part, .ytdl, фрагменты, промежуточные
        форматы до склейки) — в <download>/.part/<id>, как у aria2c: после
        отмены или сбоя они не засоряют папку загрузки, и ручная очистка их
        находит. '' — без папки загрузки (тогда yt-dlp пишет как раньше)."""
        final_dir = safe_str(snapshot.download_path)
        # Своё пространство id: та же ссылка у aria2c (повтор после сбоя yt-dlp)
        # не должна найти в своей папке хлам yt-dlp и перенести его в загрузки.
        return (_job_dir(final_dir, PART_DIRNAME, f"yt-dlp\n{snapshot.url}")
                if final_dir else "")

    @classmethod
    def clean_temp(cls, download_dir: str, exclude: set[str],
                   options: ProviderOptions) -> tuple[int, int]:
        return _clean_part_root(download_dir, PART_DIRNAME, exclude)

    async def run(self, attempt: Attempt,
                  on_line: Callable[[str], None],
                  on_finish: Callable[[int], None]) -> None:
        captured: dict[str, int] = {}
        await super().run(attempt, on_line, lambda rc: captured.__setitem__("rc", rc))
        rc = captured.get("rc", 1)
        if rc == 0 and attempt.temp_dir:
            await asyncio.to_thread(self._remove_empty_temp, attempt.temp_dir)
        on_finish(rc)

    @staticmethod
    def _remove_empty_temp(temp_dir: str) -> None:
        """После успеха: пустые папки задания (и вложенные — шаблон «по
        источнику», плейлист: <temp>/<Extractor>/ yt-dlp не убирает) и
        опустевший .part — прочь (готовый файл уже в папке загрузки)."""
        if not temp_dir or not os.path.isdir(temp_dir):
            return
        for folder, _dirs, _files in os.walk(temp_dir, topdown=False):
            try:
                os.rmdir(folder)
            except OSError:
                pass        # не пуста — так и задумано
        try:
            os.rmdir(os.path.dirname(temp_dir))
        except OSError:
            pass            # в .part другие задания

    # ── DownloadProvider protocol ─────────────────────────────────────────────

    # Плейлист или канал: «Downloading item N of M» (старые — «video»).
    _ITEM_RE = re.compile(r"^\[download\] Downloading (?:item|video) \d+ of (\d+)")
    # Сопутствующие файлы, которые yt-dlp тоже переносит (MoveFiles): субтитры
    # без встраивания, превью, описание — не «итоговый файл» записи.
    _SIDECAR_EXTENSIONS = (".vtt", ".srt", ".ass", ".ssa", ".lrc", ".ttml", ".srv1",
                           ".srv2", ".srv3", ".json3", ".json", ".jpg", ".jpeg", ".png",
                           ".webp", ".description", ".xml")

    def observe_line(self, attempt: Attempt, line: str) -> None:
        # Много файлов — «итогового пути» нет: плейлист включён, или ссылка —
        # канал/плейлист, на чистую ссылку которого --no-playlist не действует.
        if attempt.playlist:
            return
        m = self._ITEM_RE.match(line)
        if m and int(m.group(1)) > 1:
            attempt.playlist, attempt.final_path = True, ""
            return
        for rx in self._PATH_RES:
            m = rx.match(line)
            if m:
                path = m.group(1).strip()
                if not path.lower().endswith(self._SIDECAR_EXTENSIONS):
                    attempt.final_path = path
                return

    def resolve_exe(self) -> str:
        return self._resolver.resolve("yt-dlp").path

    @classmethod
    def _network_args(cls, s: DownloadSnapshot) -> list[str]:
        """Прокси и cookies — общие для загрузки и запроса метаданных."""
        o = cls.options_of(s)
        args: list[str] = []
        if s.proxy_url:
            args.extend(["--proxy", s.proxy_url])
        if o.cookies_enabled and o.cookies_browser != "none":
            args.extend([o.cookies_flag, safe_str(o.cookies_browser)])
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

    def _common_args(self, s: DownloadSnapshot) -> list[str]:
        """Общее для загрузки и запроса метаданных. --encoding utf-8: без него
        yt-dlp пишет в pipe в кодировке ANSI (cp1251) и молча выбрасывает
        непредставимые символы (эмодзи, ｜：？ из имён файлов) — путь из вывода
        не совпадал с реальным файлом и «Открыть файл» не появлялась.

        --ignore-config: yt-dlp читает «домашний» yt-dlp.conf из папки -P home
        (это папка загрузки — её наполняют торренты и браузер; строка --exec
        из подброшенного файла выполнялась бы при каждой загрузке) и
        переносной рядом с exe. Общий конфиг пользователя — явным
        --config-locations: он действует, как раньше, во всех режимах.

        --remote-components: в yt-dlp из pip/uv без [default] нет скрипта для
        JS-проверок YouTube, и он берёт запасные ссылки, на которые YouTube
        иногда отвечает 403. Скрипт yt-dlp скачает сам (хеш сверяет) и
        только если его нет: официальный exe содержит свой."""
        user_config = user_ytdlp_config()
        return ["--encoding", "utf-8", *self._network_args(s), *self._tool_args(),
                # ponytail: yt-dlp до 2025.11.12 флага не знает и не запустится; такую
                # копию обновляет ToolsManager. Мешает — передавать по версии.
                "--remote-components", "ejs:github",
                "--ignore-config", *(["--config-locations", user_config] if user_config else [])]

    def build_command(self, exe: str, snapshot: DownloadSnapshot) -> Attempt:
        s    = snapshot
        o    = self.options_of(s)
        args = [exe, *self._common_args(s)]

        args.append(o.playlist_flag_on if o.playlist_enabled else o.playlist_flag_off)

        if o.embed_metadata:
            args.extend(_split_args(o.metadata_flags))

        if o.audio_only:
            args.extend(_split_args(o.audio_flags))
        else:
            args.extend(_split_args(o.video_flags))
            args.extend(_split_args(o.yt_dlp_args))
            # Пресет качества — ПОСЛЕ extra_args: последний -f переопределяет
            # формат, остальные флаги extra_args продолжают действовать.
            args.extend(_split_args(o.quality_args))
            # Субтитры — только для видео (в аудиофайл их не вшить).
            args.extend(_split_args(o.subtitles_args))

        is_pl  = is_playlist_url(s.url)
        t_name = o.clean_title_template if o.clean_titles else o.title_id_template
        t_path = (
            os.path.join(o.playlist_dir_template, o.playlist_idx_prefix + t_name)
            if o.playlist_enabled and is_pl else t_name
        )
        if o.save_to_source:  t_path = os.path.join(o.source_dir_template, t_path)
        # Готовый файл — в папку загрузки, временные — в .part/<id>. -P — после
        # доп. аргументов: у yt-dlp действует последний -P того же типа; шаблон
        # -o — относительный (при абсолютном yt-dlp игнорирует -P).
        temp_dir = self.temp_dir_for(s)
        if temp_dir:
            args.extend(["-P", f"home:{s.download_path}", "-P", f"temp:{temp_dir}"])

        # «--»: дальше только позиционные аргументы — URL не станет опцией.
        args.extend(["-o", t_path, "--newline", "--", self._url_arg(s.url)])
        # Плейлист даёт много файлов — «итогового пути» у него нет (только
        # файл одиночной загрузки). Решаем по снимку: склейка bv+ba тоже
        # печатает несколько строк Destination.
        return Attempt(args, temp_dir=temp_dir,
                       playlist=bool(o.playlist_enabled and is_pl))

    @classmethod
    def parse_progress(cls, attempt: Attempt | None, line: str) -> float | None:
        # Только строка прогресса «[download]  45.0% of …»: «%» в имени файла
        # (Destination, «has already been downloaded») — не прогресс.
        m = cls._PROGRESS_RE.match(line)
        if m:
            try:
                return float(m.group(1)) / 100.0
            except ValueError:
                pass  # процент не число — строка не прогресс
        return None

    # Части сводки «[download]  37.5% of ~ 10.00MiB at 1.50MiB/s ETA 00:30».
    _TOTAL_RE = re.compile(r"\bof\s+(~?)\s*([\d.]+\s*[KMGTP]?i?B)\b")
    _SPEED_RE = re.compile(r"\bat\s+([\d.]+\s*[KMGTP]?i?B)/s\b")
    _ETA_RE   = re.compile(r"\bETA\s+((?:\d+:)?\d+:\d+)\b")
    _FRAG_RE  = re.compile(r"\(frag (\d+)/(\d+)\)")

    @classmethod
    def format_status(cls, line: str) -> ProgressDetail:
        total = cls._TOTAL_RE.search(line)
        if not total:
            return ProgressDetail(raw=line.replace("[download]", "").strip())
        speed = cls._SPEED_RE.search(line)
        eta = cls._ETA_RE.search(line)
        seconds = None
        if eta:
            seconds = 0
            for part in eta.group(1).split(":"):
                seconds = seconds * 60 + int(part)
        frag = cls._FRAG_RE.search(line)
        return ProgressDetail(total=total.group(1) + total.group(2).replace(" ", ""),
                              speed=speed.group(1).replace(" ", "") if speed else "",
                              eta=seconds,
                              fragment=(int(frag.group(1)), int(frag.group(2))) if frag else None)

    def failure_reason(self, output: str, proxied: bool = False) -> str:
        normalized = output.casefold().replace("�", "'")
        if any(marker in normalized for marker in self._AUTH_ERROR_MARKERS):
            return "youtube_auth_required"
        # Только строки ERROR: предупреждение о повторе — ещё не причина сбоя.
        if proxied and any(marker in line for line in normalized.splitlines()
                           if line.startswith("error:")
                           for marker in self._PROXY_ERROR_MARKERS):
            return "proxy_unreachable"
        return ""

    @classmethod
    def is_valid_url(cls, url: str) -> bool:
        u = url.strip()
        return bool(u) and not u.startswith("-")

    @classmethod
    def is_link(cls, text: str) -> bool:
        return text.strip().lower().startswith(("http://", "https://"))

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
            result = await run_process(
                [exe, *self._common_args(snapshot),
                 # --flat-playlist: у ссылки на плейлист/канал --no-playlist не
                 # действует — без него yt-dlp разбирал бы каждый ролик (таймаут).
                 "--dump-single-json", "--no-playlist", "--flat-playlist",
                 "--", self._url_arg(url)],
                timeout=meta_timeout, env=self._resolver.process_env(),
                stderr=subprocess.DEVNULL,
            )
            if not result.ok:          # таймаут (дерево уже убито) или ошибка yt-dlp
                return b"", {}

            data = _json.loads(result.output.decode("utf-8", errors="replace"))

            thumb_url = pick_thumbnail(data.get("thumbnails") or [],
                                       safe_str(data.get("thumbnail")))

            # Добавляем признак плейлиста по URL — _type из --no-playlist не несёт этой инфы
            if is_playlist_url(url):
                data["_is_playlist"] = True
        except Exception:
            get_logger(self.SOURCE_NAME).warning("Failed to fetch thumbnail metadata", exc_info=True)
            return b"", {}

        if not thumb_url:
            return b"", data
        # Превью — отдельно: прокси, которого не знает httpx (socks4), или
        # странная ссылка не отменяют уже полученные метаданные.
        try:
            timeout = httpx.Timeout(connect=connect_timeout, read=read_timeout,
                                    write=5.0, pool=5.0)
            async with httpx.AsyncClient(
                proxy=proxy_url,
                timeout=timeout,
                headers={"User-Agent": "Mozilla/5.0"},
                follow_redirects=True,
            ) as client:
                return await fetch_image(client, thumb_url), data
        except Exception:
            get_logger(self.SOURCE_NAME).info("Thumbnail not loaded: %s", thumb_url, exc_info=True)
            return b"", data


THUMBNAIL_MAX_BYTES = 5 * 1024 * 1024   # превью больше — не превью
# Ширина превью на карточке — 96 px; ×2 — чётко на HiDPI.
THUMBNAIL_MIN_WIDTH = 192


def pick_thumbnail(thumbnails: list, fallback: str = "") -> str:
    """URL превью для карточки: наименьшее не уже THUMBNAIL_MIN_WIDTH. Самое
    крупное (1280×720) гнало бы мегабайты base64 в окно на каждое обновление
    истории. Все уже — крупнейшее; без размеров — последнее (у yt-dlp — лучшее)."""
    entries = [t for t in thumbnails if isinstance(t, dict) and t.get("url")]
    sized = [t for t in entries if isinstance(t.get("width"), int)]
    if sized:
        wide = [t for t in sized if t["width"] >= THUMBNAIL_MIN_WIDTH]
        best = min(wide, key=lambda t: t["width"]) if wide else max(sized, key=lambda t: t["width"])
        return best["url"]
    return entries[-1]["url"] if entries else fallback
# JPEG, PNG, GIF, WebP (RIFF): по ним узнаём картинку, отданную как octet-stream (S3, CDN).
_IMAGE_SIGNATURES = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"RIFF")


async def fetch_image(client, url: str) -> bytes:
    """Картинка превью или b"": страница ошибки (404, HTML), не-картинка и
    слишком большой ответ превью не становятся — метаданные при этом не
    теряются (вызывающий отдаёт их отдельно)."""
    import httpx
    try:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").lower()
            is_image = ctype.startswith("image/")
            if not is_image and "octet-stream" not in ctype:
                return b""          # страница ошибки, HTML
            raw = bytearray()
            async for chunk in resp.aiter_bytes():
                raw += chunk
                if len(raw) > THUMBNAIL_MAX_BYTES:
                    return b""
            if not is_image and not bytes(raw[:4]).startswith(_IMAGE_SIGNATURES):
                return b""
            return bytes(raw)
    except httpx.HTTPError:
        get_logger(YtDlpProvider.SOURCE_NAME).info("Thumbnail not loaded: %s", url,
                                                   exc_info=True)
        return b""


# ── Реализация: aria2c ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Aria2Options(ProviderOptions):
    """Опции aria2c в снимке: фиксированные флаги из конфига (их назначение
    важно для логики: summary-interval=0 — парсинг прогресса,
    auto-save-interval=1 — pause/resume) и имя временной подпапки."""
    aria2_args:         str = ""
    aria2_seed_args:    str = ""
    aria2_part_dirname: str = DEFAULT_ARIA2_PART_DIRNAME

    @classmethod
    def from_params(cls, raw: Any) -> "Aria2Options":
        opts = super().from_params(raw)
        # Записи прежних версий хранят их дефолт (≤ 1.3.1 — без
        # --follow-torrent=mem, 1.4–1.7.1 — без --follow-metalink=mem): повтор и
        # докачка берут текущий. Свои флаги пользователя не трогаем.
        if opts.aria2_args in LEGACY_ARIA2_ARGS_ALL:
            opts = replace(opts, aria2_args=DEFAULT_ARIA2_ARGS)
        return opts

    @classmethod
    def from_state(cls, state: "AppState") -> "Aria2Options":
        a = state.aria2c.parameters
        return cls(aria2_args=a.download, aria2_seed_args=a.seed,
                   aria2_part_dirname=a.part_dirname)

    def with_live(self, state: "AppState") -> "Aria2Options":
        # Раздача стартует флагами из ТЕКУЩЕГО конфига (seed-ratio и т.п.).
        return replace(self, aria2_seed_args=state.aria2c.parameters.seed)

    def proxy_tag(self, url: str) -> str:
        # aria2c ведёт через прокси только HTTP/FTP: у торрента — трекеры и
        # веб-сиды, пиры и DHT — напрямую (R127).
        return "tag_proxy_trackers" if _is_torrent_link(url) else "tag_proxy"


class Aria2cProvider(SubprocessProvider):
    """
    Самостоятельный загрузчик прямых ссылок (HTTP/HTTPS/FTP/SFTP/magnet/metalink)
    на базе aria2c. В отличие от yt-dlp, не извлекает медиа со страниц — качает
    ровно то, на что указывает URL. Один экземпляр = одна загрузка.
    """

    SOURCE_NAME = "aria2c"
    SUPPORTS_PAUSE = True    # pause = kill процесс, resume = перезапуск с --continue
    SUPPORTS_SEED  = True
    Options = Aria2Options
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

    # У magnet и у .torrent/.metalink по ссылке первая под-загрузка — метаданные
    # или сам файл-задание: доходит до 100% на десятках КиБ, а контент идёт под
    # НОВЫМ GID. GID первой фазы мы задаём сами (--gid) и её сводки не считаем
    # прогрессом (Attempt.first_phase_gid): по порядку появления GID узнать её
    # нельзя — сводка печатается раз в секунду, и быстрой фазы может не быть
    # вовсе, а сводки метаданных magnet часто без процента («0B/0B»).
    # aria2 пишет сразу в финальные имена: чтобы папка
    # загрузки не засорялась недокачанным, качаем во временную
    # <download>/.part/<id> (Attempt.temp_dir), а по успеху переносим
    # содержимое в саму папку загрузки (Attempt.final_dir).

    # Не соединиться, таймаут, имя не найдено. С --all-proxy aria2c соединяется
    # только с прокси, но в тексте ошибки его не называет.
    _CONNECT_ERROR_MARKERS = ("network problem has occurred", "failed to establish connection",
                              "errorcode=2 timeout", "errorcode=19")

    # ── DownloadProvider protocol ─────────────────────────────────────────────

    def failure_reason(self, output: str, proxied: bool = False) -> str:
        normalized = output.casefold()
        if proxied and any(marker in normalized for marker in self._CONNECT_ERROR_MARKERS):
            return "proxy_unreachable"
        return ""

    def temp_dir_for(self, snapshot: DownloadSnapshot) -> str:
        return self.part_dir_for(snapshot)

    @classmethod
    def part_dir_for(cls, snapshot: DownloadSnapshot) -> str:
        """Временная папка <download>/<part_dirname>/<id> ('' для раздачи и без
        папки загрузки). id = SHA-256(url)[:16] (64 бита): детерминирован, поэтому
        повторное добавление той же ссылки попадает в ту же папку → aria2
        докачивает с --continue; разные ссылки практически не сталкиваются."""
        final_dir = safe_str(snapshot.download_path)
        if snapshot.seed or not final_dir:
            return ""
        return _job_dir(final_dir, cls.options_of(snapshot).aria2_part_dirname, snapshot.url)

    def resolve_exe(self) -> str:
        return self._resolver.resolve("aria2c").path

    # Строка «Download Results»: gid|OK|скорость|путь; у торрента — первый файл
    # и «(N more)», у метаданных и .torrent по ссылке — [MEMORY]… (проверено на
    # aria2c 1.37.0).
    _RESULT_RE = re.compile(r"^[0-9a-f]{6}\|OK\s*\|[^|]*\|(.+?)(?: \(\d+more\))?$")

    def observe_line(self, attempt: Attempt, line: str) -> None:
        m = self._RESULT_RE.match(line)
        if m and not m.group(1).startswith("[MEMORY]"):
            attempt.results.append(m.group(1))

    def build_command(self, exe: str, snapshot: DownloadSnapshot) -> Attempt:
        s    = snapshot
        o    = self.options_of(s)
        # Страховка для путей мимо оркестратора (возобновление, раздача из
        # истории): с SOCKS-прокси aria2c молча пошёл бы напрямую.
        if not self.supports_proxy(s.proxy_url):
            # Текст уходит в лог и запись истории — без пароля прокси.
            raise ValueError(f"aria2c does not support SOCKS proxies: {redact_url(s.proxy_url)}")
        # Раздача стартует с проверенного локального .torrent, если он есть.
        url    = s.seed_torrent if s.seed and s.seed_torrent else s.url
        low    = safe_str(url).strip().lower()
        magnet = low.startswith("magnet:")
        task_file = _link_target(url).endswith(_TASK_FILE_EXTENSIONS)
        # Двухфазная загрузка — своя GID первой фазы (метаданные / файл-задание).
        two_phase = magnet or (low.startswith(("http://", "https://", "ftp://", "sftp://"))
                               and task_file)
        gid = _new_gid() if two_phase else ""
        gid_args = [f"--gid={gid}"] if gid else []

        # Режим РАЗДАЧИ: файлы уже в папке загрузки (без .part, без перемещения),
        # aria2 проверит их и начнёт сидировать (флаги из конфига, seed_args).
        if s.seed:
            # Наш --gid — после флагов пользователя: у aria2 побеждает последний.
            args = [exe, "--no-conf=true", *_split_args(o.aria2_seed_args), *gid_args]
            if safe_str(s.download_path):
                args.append(f"--dir={safe_str(s.download_path)}")
            if s.proxy_url:
                args.append(f"--all-proxy={s.proxy_url}")
            args.append(self._url_arg(url))
            return Attempt(args, first_phase_gid=gid[:6])

        # Фиксированные флаги aria2c — из конфига (Aria2Options), а не из кода.
        # --no-conf: aria2c читал бы %USERPROFILE%\.aria2\aria2.conf — его
        # настройки (в т.ч. on-download-complete) не должны действовать.
        args = [exe, "--no-conf=true", *_split_args(o.aria2_args), *gid_args]

        # Контент с хешами кусков (торрент/metalink): сверить уже лежащие в
        # .part файлы. Без этого брошенная загрузка без контрольного .aria2
        # (приложение убили, .aria2 потерян) при повторном добавлении
        # перезаписывалась бы с нуля (--allow-overwrite=true); с проверкой
        # aria2 хеширует имеющееся и докачивает только недостающие куски.
        # Для http/ftp без контрольных сумм флаг эффекта не имеет — добавляем
        # структурно и только там, где он работает (как --dir/--all-proxy).
        if magnet or low.startswith("metalink:") or task_file:
            args.append("--check-integrity=true")

        # Качаем во временную подпапку <part_dirname>/<id>; финал — папка загрузки.
        final_dir = safe_str(s.download_path)
        part_dir  = self.part_dir_for(s)
        dl_dir = part_dir or final_dir
        if dl_dir:
            args.append(f"--dir={dl_dir}")

        if s.proxy_url:
            args.append(f"--all-proxy={s.proxy_url}")

        # .torrent записи — в torrents/ (раздача берёт его, не ища метаданные
        # у пиров): magnet сохраняет метаданные рядом с контентом в .part/<id>
        # (проверено на aria2c 1.37.0), их уносим до переноса результата.
        keep, keep_move = "", False
        infohash = content_hash(s.url)
        if magnet and part_dir:
            args.append("--bt-save-metadata=true")
            keep, keep_move = (os.path.join(part_dir, f"{infohash}.torrent") if infohash
                               else ""), True
        elif infohash and _is_local(s.url):
            keep = safe_str(s.url).strip()
        keep_as = (os.path.join(self._torrents_dir(), f"{infohash}.torrent")
                   if keep and infohash else "")

        args.append(self._url_arg(s.url))
        return Attempt(args, temp_dir=part_dir, final_dir=final_dir,
                       first_phase_gid=gid[:6], keep_torrent=keep, keep_as=keep_as,
                       keep_move=keep_move)

    async def run(self, attempt: Attempt,
                  on_line: Callable[[str], None],
                  on_finish: Callable[[int], None]) -> None:
        """Запуск aria2c во временную папку + перенос результата по успеху.

        Перехватываем код возврата базового run(): при rc==0 переносим
        содержимое .part/<id> в папку загрузки (в потоке: гигабайты между
        дисками, сетевая папка); провал переноса → код ошибки.
        """
        captured: dict[str, int] = {}
        await super().run(attempt, on_line, lambda rc: captured.__setitem__("rc", rc))
        rc = captured.get("rc", 1)

        if rc == 0 and attempt.keep_move and attempt.keep_torrent:
            # Метаданные magnet — в torrents/, иначе они легли бы в итог.
            await asyncio.to_thread(_stash_torrent, attempt.keep_torrent, attempt.keep_as, True)
        if rc == 0 and attempt.temp_dir and attempt.temp_dir != attempt.final_dir:
            try:
                await asyncio.to_thread(self._move_to_final, attempt)
            except Exception:
                # Ошибка ОС, а не код выхода: aria2c всё скачал, в истории —
                # «Ошибка ОС: …», а не «Exit code 1» с его успешным выводом (R132).
                get_logger(self.SOURCE_NAME).exception("Failed to move from .part to download dir")
                raise

        on_finish(rc)

    async def _prepare(self, attempt: Attempt) -> None:
        if attempt.keep_torrent and not attempt.keep_move:
            # Копия локального .torrent: исходный могут удалить или заменить.
            await asyncio.to_thread(_stash_torrent, attempt.keep_torrent, attempt.keep_as, False)
        if not attempt.temp_dir:
            return
        try:
            await asyncio.to_thread(os.makedirs, attempt.temp_dir, exist_ok=True)
        except FileNotFoundError:
            # Соседняя загрузка yt-dlp (её уборка — тоже в потоке) убрала пустой
            # .part между созданием .part и .part/<id> — ещё раз.
            await asyncio.to_thread(os.makedirs, attempt.temp_dir, exist_ok=True)

    @staticmethod
    def _move_to_final(attempt: Attempt) -> None:
        """Перенести готовые файлы из .part/<id> в папку загрузки.

        Остаточные .aria2 (контрольные) пропускаем. Существующее в папке загрузки
        не трогаем: если имя занято, результат целиком ложится в свободную подпапку
        «name (N)» под ИСХОДНЫМИ именами. Переименовывать сам контент нельзя:
        раздача ищет его по имени из торрента (см. seed_dir) и иначе дописывала бы
        куски в одноимённый чужой файл. В конце убираем временную подпапку и, если
        опустела, родительский .part."""
        names = [n for n in os.listdir(attempt.temp_dir) if not n.endswith(".aria2")]
        # Итог — по отчёту aria2c: верхние элементы его путей. Остальное в
        # .part — от прежних попыток (имя по Content-Disposition сменилось):
        # остаётся там до ручной очистки. Отчёта нет — переносится всё.
        reported = _top_items(attempt.temp_dir, attempt.results)
        if reported:
            chosen = [n for n in names if os.path.normcase(n) in reported]
            if chosen:
                names = chosen
            else:
                # Отчёт не совпал ни с чем — переносим всё, как без отчёта:
                # иначе итог остался бы в .part «завершённым» без пути.
                get_logger("aria2c").warning("aria2c result %s matches nothing in %s",
                                             attempt.results, attempt.temp_dir)
        target = attempt.final_dir
        free = names and any(os.path.exists(os.path.join(target, n)) for n in names)
        if free:
            first = os.path.join(attempt.temp_dir, names[0])
            base = names[0] if os.path.isdir(first) else os.path.splitext(names[0])[0]
            target = _free_dir(os.path.join(attempt.final_dir, base))
        os.makedirs(target, exist_ok=True)
        # .part — внутри папки загрузки (_part_dirname), тот же том: перенос —
        # переименование. Занятый файл (антивирус, плеер) — повторы; не вышло —
        # перенесённое возвращается в .part (shutil.move копировал бы всю папку
        # и оставлял остаток в .part — R132), ошибка поднимается.
        moved: list[tuple[str, str]] = []
        try:
            for name in names:
                src, dst = os.path.join(attempt.temp_dir, name), os.path.join(target, name)
                _replace_retrying(src, dst)
                moved.append((src, dst))
        except OSError:
            for src, dst in reversed(moved):
                try:
                    os.replace(dst, src)
                except OSError:
                    get_logger("aria2c").warning("Failed to return %s to %s", dst, src,
                                                 exc_info=True)
            if free:
                try:
                    os.rmdir(target)        # своя «name (N)» — только если пуста
                except OSError:
                    pass
            raise
        # Один файл/папка торрента → это и есть результат; несколько — папка.
        attempt.final_path = (moved[0][1] if len(moved) == 1 else (target if moved else ""))
        leftovers = [n for n in os.listdir(attempt.temp_dir) if not n.endswith(".aria2")]
        if leftovers:
            return          # остатки прежних попыток — до ручной очистки
        shutil.rmtree(attempt.temp_dir, ignore_errors=True)
        try:
            os.rmdir(os.path.dirname(attempt.temp_dir))   # .part — только если пуста
        except OSError:
            pass  # не пуста (другие докачки) — так и задумано

    # Проверка перед раздачей: получение метаданных magnet у пиров; чтение
    # .torrent; хеширование с запасом на медленный диск (NAS, USB 2) — 10 МБ/с.
    SEED_CHECK_METADATA_TIMEOUT = 300.0
    SEED_CHECK_LOCAL_TIMEOUT = 30.0
    SEED_CHECK_BYTES_PER_SECOND = 10e6

    def _torrents_dir(self) -> str:
        """Папка сохранённых .torrent (AppPaths.torrents_dir); без неё —
        временная (тесты, провайдер без путей)."""
        folder = safe_str(getattr(self._paths, "torrents_dir", "") or "")
        return folder or os.path.join(tempfile.gettempdir(), "savemedia-torrents")

    async def check_seed_content(self, snapshot: DownloadSnapshot, content_root: str,
                                 infohash: str = "") -> SeedCheck:
        """Раздача идёт с --check-integrity: недостающее aria2c докачал бы, а
        изменённое (теги, правка) — перезаписал бы исходными данными. Проверка
        до раздачи — по локальному .torrent записи (у magnet без метаданных
        --hash-check-only сразу отвечает ERR):
          1. размеры файлов на диске — по путям, которые создаёт aria2c
             (`aria2c -S`): дописанное в конец файла (теги) aria2c обрезал бы
             даже при проверке, поэтому при расхождении он не запускается;
          2. при совпадении — --hash-check-only (проверено на aria2c 1.37.0:
             цел — код 0 и «OK», изменён — код 1 и «ERR», при равных размерах
             данные не трогаются). Пустые файлы, которые aria2c создаёт на месте
             удалённых, и его контрольный <контент>.aria2 убираются."""
        try:
            exe = self.resolve_exe()
        except Exception:
            exe = ""
        if not exe:
            return SeedCheck("ok")   # нечем проверять — запуск раздачи сообщит no_exe
        log = get_logger(self.SOURCE_NAME)
        infohash = (infohash or content_hash(snapshot.url)).lower()
        torrent = await self._seed_torrent(exe, snapshot, infohash)
        if not torrent:
            return SeedCheck("unchecked")
        files = await self._torrent_files(exe, torrent)
        if files is None:
            return SeedCheck("unchecked", torrent)
        differs = await asyncio.to_thread(_size_mismatch, safe_str(snapshot.download_path), files)
        if differs:
            log.warning("Seed content check: %s differs from the torrent", differs)
            return SeedCheck("changed", torrent)
        verdict = await self._hash_check(exe, replace(snapshot, seed_torrent=torrent),
                                         content_root, sum(size for _p, size in files))
        return SeedCheck(verdict, torrent)

    async def _seed_torrent(self, exe: str, snapshot: DownloadSnapshot, infohash: str) -> str:
        """Локальный .torrent записи с тем же infohash или '': сохранённый в
        torrents/ → сам локальный .torrent записи (копируется в torrents/) →
        метаданные magnet у пиров (для записи с пропавшим .torrent — magnet по
        infohash)."""
        url = safe_str(snapshot.url).strip()
        saved = os.path.join(self._torrents_dir(), f"{infohash}.torrent") if infohash else ""
        local = url if _is_local(url) else ""
        for candidate in (saved, local):
            if candidate and await asyncio.to_thread(_torrent_matches, candidate, infohash):
                if candidate == local and saved:
                    # Раздача — с копии: исходный .torrent могут удалить.
                    await asyncio.to_thread(_stash_torrent, local, saved, False)
                    if await asyncio.to_thread(_torrent_matches, saved, infohash):
                        return saved
                return candidate
        if not infohash:
            return ""
        magnet = url if url.lower().startswith("magnet:") else f"magnet:?xt=urn:btih:{infohash}"
        return await self._fetch_metadata(exe, snapshot, magnet, infohash, saved)

    async def _fetch_metadata(self, exe: str, snapshot: DownloadSnapshot, magnet: str,
                              infohash: str, saved: str) -> str:
        """Метаданные magnet у пиров: --bt-metadata-only --bt-save-metadata
        (проверено на aria2c 1.37.0: <infohash>.torrent в --dir за секунды при
        доступном пире) → torrents/. Пиров нет за тайм-аут — ''."""
        log = get_logger(self.SOURCE_NAME)
        try:
            job = self.build_command(exe, replace(snapshot, url=magnet, seed_torrent=""))
        except ValueError:
            log.warning("Seed content check: command refused", exc_info=True)
            return ""
        work = await asyncio.to_thread(tempfile.mkdtemp, prefix="savemedia-metadata-")
        try:
            argv = [*(a for a in job.argv[:-1] if not a.startswith("--dir=")),
                    "--bt-metadata-only=true", "--bt-save-metadata=true", f"--dir={work}",
                    job.argv[-1]]
            try:
                result = await run_process(argv, timeout=self.SEED_CHECK_METADATA_TIMEOUT,
                                           env=self._resolver.process_env())
            except (OSError, ValueError):
                log.warning("Seed content check could not start", exc_info=True)
                return ""
            fetched = os.path.join(work, f"{infohash}.torrent")
            if result.timed_out or not await asyncio.to_thread(_torrent_matches, fetched, infohash):
                log.warning("Seed content check: no metadata for %s", infohash)
                return ""
            await asyncio.to_thread(_stash_torrent, fetched, saved, True)
            return saved if await asyncio.to_thread(os.path.isfile, saved) else ""
        finally:
            await asyncio.to_thread(lambda: shutil.rmtree(work, ignore_errors=True))

    async def _torrent_files(self, exe: str, torrent: str) -> list[tuple[str, int]] | None:
        """Файлы торрента так, как aria2c создаст их на диске: `aria2c -S`
        только читает .torrent и печатает пути по своим правилам (name.utf-8,
        %XX вместо "*:<>?\\| , «/» в имени — подпапка; проверено на 1.37.0)."""
        log = get_logger(self.SOURCE_NAME)
        try:
            result = await run_process([exe, "--no-conf=true", "-S", torrent],
                                       timeout=self.SEED_CHECK_LOCAL_TIMEOUT,
                                       env=self._resolver.process_env())
        except (OSError, ValueError):
            log.warning("Seed content check could not start", exc_info=True)
            return None
        files = _parse_show_files(_decode_cli_output(result.output))
        if result.timed_out or result.returncode != 0 or not files:
            log.warning("Seed content check: cannot list %s", torrent)
            return None
        return files

    async def _hash_check(self, exe: str, snapshot: DownloadSnapshot, content_root: str,
                          size: int) -> str:
        """--hash-check-only по локальному .torrent (размеры уже совпали)."""
        log = get_logger(self.SOURCE_NAME)
        try:
            attempt = self.build_command(exe, snapshot)
        except ValueError:
            # Старая запись со «ссылкой-опцией», SOCKS в опциях — проверить
            # нечем; запуск раздачи сообщил бы то же самое.
            log.warning("Seed content check: command refused", exc_info=True)
            return "unchecked"
        argv = [*attempt.argv[:-1], "--check-integrity=true", "--hash-check-only=true",
                attempt.argv[-1]]
        # Корень результата — сама папка загрузки (результат из нескольких
        # элементов): новый пустой файл в ней может быть чужим (браузер начал
        # загрузку) — его не трогаем.
        whole_folder = (os.path.normcase(os.path.abspath(content_root))
                        == os.path.normcase(os.path.abspath(safe_str(snapshot.download_path))))
        before, _size = await asyncio.to_thread(_tree_snapshot, content_root)
        control = content_root.rstrip("\\/") + ".aria2"
        had_control = await asyncio.to_thread(os.path.exists, control)
        timeout = self.SEED_CHECK_LOCAL_TIMEOUT + size / self.SEED_CHECK_BYTES_PER_SECOND
        try:
            result = await run_process(argv, timeout=timeout, env=self._resolver.process_env())
        except (OSError, ValueError):
            log.warning("Seed content check could not start", exc_info=True)
            return "unchecked"
        finally:
            if not whole_folder:
                await asyncio.to_thread(_remove_new_empty, content_root, before)
            if not had_control:
                await asyncio.to_thread(_remove_quietly, control)
        if result.timed_out:
            log.warning("Seed content check timed out after %.0fs", timeout)
            return "unchecked"
        if result.returncode == 0:
            return "ok"
        text = _decode_cli_output(result.output)
        log.warning("Seed content check failed (code %s): %s",
                    result.returncode, redact_url(text[-500:]))
        return "changed" if re.search(r"\|ERR\s*\|", text) else "unchecked"

    @classmethod
    def seed_dir(cls, download_path: str, file_path: str) -> str:
        """--dir для раздачи: aria2 ищет в ней контент по имени из торрента.
        Результат торрента — один элемент (файл или корневая папка), значит нужен
        его родитель: при конфликте имён это «name (N)», а не папка загрузки.
        Старые записи без file_path (и результат из нескольких элементов) — папка загрузки."""
        if file_path and os.path.normcase(file_path) != os.path.normcase(download_path):
            return os.path.dirname(file_path)
        return download_path

    @classmethod
    def clean_temp(cls, download_dir: str, exclude: set[str],
                   options: ProviderOptions) -> tuple[int, int]:
        """Удалить временные подпапки <download_dir>/<part_dirname> (незавершённые/
        отложенные докачки). exclude — абсолютные пути активных загрузок, их пропускаем.
        Очистка только ручная (кнопка в настройках)."""
        part_dirname = getattr(options, "aria2_part_dirname", DEFAULT_ARIA2_PART_DIRNAME)
        return _clean_part_root(download_dir, part_dirname, exclude)

    @classmethod
    def is_readout(cls, line: str) -> bool:
        # Сводки aria2 ([#gid …], ~1/с): и SEED, и фаза метаданных magnet.
        return "[#" in line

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

    def parse_progress(self, attempt: Attempt, line: str) -> float | None:
        # Строка прогресса вида: [#7d2e8c 4.5MiB/10MiB(45%) CN:5 DL:2.3MiB ETA:2s]
        if not self._is_real_progress(line):
            return None
        # Первая фаза двухфазной загрузки (метаданные / файл-задание): её 100%
        # к прогрессу контента не относится.
        if attempt.first_phase_gid:
            m = self._GID_RE.search(line)
            if m and m.group(1).lower().startswith(attempt.first_phase_gid):
                return None
        try:
            return min(int(self._PROGRESS_RE.search(line).group(1)) / 100.0, 1.0)
        except (ValueError, AttributeError):
            return None

    _ETA_PARTS_RE = re.compile(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")

    @classmethod
    def format_status(cls, line: str) -> ProgressDetail:
        # Части строки под баром (процент отдельно показывает _pct_text) из
        # сводки aria2 «[#7d2e8c 166MiB/378MiB(44%) CN:5 DL:2.3MiB ETA:1m2s]».
        size = cls._SIZE_RE.search(line)
        dl   = cls._DL_RE.search(line)
        eta  = cls._ETA_RE.search(line)
        seconds = None
        if eta and (m := cls._ETA_PARTS_RE.fullmatch(eta.group(1))) and any(m.groups()):
            h, mins, s = (int(x or 0) for x in m.groups())
            seconds = h * 3600 + mins * 60 + s
        return ProgressDetail(done=size.group(1) if size else "",
                              total=size.group(2) if size else "",
                              speed=dl.group(1) if dl else "", eta=seconds)

    @classmethod
    def supports_proxy(cls, proxy_url: str | None) -> bool:
        """aria2c понимает только HTTP(S)-прокси (--all-proxy), SOCKS — нет."""
        return not proxy_url or proxy_url.split("://", 1)[0].lower() in ("http", "https")

    @classmethod
    def is_torrent(cls, url: str) -> bool:
        return _is_torrent_link(url)

    @classmethod
    def content_key(cls, url: str) -> str:
        """btih из magnet, infohash из локального .torrent."""
        return content_hash(url)

    @classmethod
    def is_valid_url(cls, url: str) -> bool:
        # Схема (http/ftp/magnet/…) ИЛИ локальный файл-задание (.torrent/.metalink);
        # строка на «-» — опция aria2c (--conf-path=…x.torrent), а не путь.
        u = url.strip().lower()
        if u.startswith("-"):
            return False
        return u.startswith(cls._SCHEMES) or u.endswith(cls._FILE_EXTS)

    @classmethod
    def is_link(cls, text: str) -> bool:
        return cls.is_valid_url(text)

    @classmethod
    def display_name(cls, url: str) -> str:
        """Для .torrent — реальное имя из метаданных (info.name), не имя файла."""
        if url.lower().endswith(".torrent"):
            return torrent_name(url) or download_display_name(url)
        return download_display_name(url)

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



# ── Реестр провайдеров — единственный источник истины ────────────────────────

# Первый — провайдер по умолчанию (auto-режим без claims_url, неизвестный source).
DEFAULT_PROVIDER_CLASSES: tuple[type[DownloadProvider], ...] = (YtDlpProvider, Aria2cProvider)


class ProviderRegistry:
    """Провайдеры по ключу SOURCE_NAME — он же значение дропдауна выбора
    загрузчика и поле source в событиях/БД. Внедряется в менеджер,
    оркестратор, превью и буфер обмена."""

    def __init__(self, paths, resolver: ToolResolver | None = None,
                 classes: Iterable[type[DownloadProvider]] = DEFAULT_PROVIDER_CLASSES) -> None:
        self._paths = paths
        self._resolver = resolver
        self._classes = {cls.SOURCE_NAME: cls for cls in classes}
        self.default = next(iter(self._classes))

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(self._classes)

    def __contains__(self, key: object) -> bool:
        return key in self._classes

    def get(self, key: str | None) -> type[DownloadProvider]:
        """Класс провайдера; неизвестный/пустой ключ (запись старой версии) → по умолчанию."""
        return self._classes.get(key or "") or self._classes[self.default]

    def create(self, key: str | None) -> DownloadProvider:
        """Новый экземпляр (один экземпляр = одна загрузка)."""
        return self.get(key)(self._paths, self._resolver)

    def resolve_for_url(self, url: str) -> str:
        """Auto-режим: ссылку забирает первый провайдер, заявивший на неё права
        (claims_url — например, файл/торрент → aria2c); иначе — по умолчанию."""
        return next((k for k, cls in self._classes.items() if cls.claims_url(url)), self.default)

    def extract_urls(self, text: str) -> list[str]:
        """Строки-ссылки из произвольного текста (буфер обмена): то, что хоть один
        провайдер признаёт ссылкой. Текст, числа, обрывки документов — прочь."""
        return [u for u in parse_url_lines(text)
                if any(cls.is_link(u) for cls in self._classes.values())]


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
    # Длина — от файла извне: отрицательная вернула бы индекс назад (разбор
    # «d-3:» не завершался — R130), слишком большая — читала бы мимо конца.
    if n < 0 or start + n > len(data):
        raise ValueError(f"bad bencode string length {n} at {i}")
    return data[start:start + n], start + n


@functools.lru_cache(maxsize=2)
def _torrent_bytes(path: str, _mtime_ns: int, _size: int) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _read_torrent(path: str) -> bytes:
    """Содержимое .torrent — одно чтение на файл: имя и ключ контента нужны
    при одном запуске несколько раз (проверка повтора, заголовок, запись
    истории), а чтение идёт в потоке интерфейса. Кеш — по пути, времени
    изменения и размеру: изменённый файл читается заново."""
    st = os.stat(path)
    return _torrent_bytes(path, st.st_mtime_ns, st.st_size)


def torrent_name(path: str) -> str:
    """Настоящее имя содержимого из .torrent (info.name) — оно в метаданных торрента
    и не зависит от того, как назван сам .torrent-файл. '' если прочитать не удалось."""
    if "://" in path:
        return ""   # ссылка на .torrent, а не файл: читать нечего (aria2c скачает сам)
    try:
        meta, _ = _bdecode(_read_torrent(path))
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
    if "://" in path:
        return ""   # ссылка на .torrent, а не файл
    try:
        data = _read_torrent(path)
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


_PART_ID_RE = re.compile(r"[0-9a-f]{16}")   # имя папки задания внутри .part
# Файлы-задания aria2c с хешами кусков: торрент и metalink (3 и 4).
_TASK_FILE_EXTENSIONS = (".torrent", ".metalink", ".meta4")


def _new_gid() -> str:
    """GID для aria2c (--gid): 16 hex-знаков, у каждой попытки свой."""
    return os.urandom(8).hex()


def _job_dir(download_path: str, part_dirname: str, url: str) -> str:
    """Временная папка задания <download>/<part_dirname>/<id>. id = SHA-256(url)[:16]
    (64 бита): детерминирован — повторное добавление той же ссылки попадает в ту
    же папку и докачивается; разные ссылки практически не сталкиваются."""
    part_id = hashlib.sha256(safe_str(url).encode("utf-8")).hexdigest()[:16]
    return os.path.join(download_path, _part_dirname(part_dirname), part_id)


def _clean_part_root(download_dir: str, part_dirname: str,
                     exclude: set[str]) -> tuple[int, int]:
    """Удалить папки заданий <download_dir>/<part_dirname>/<id> (брошенные докачки),
    кроме активных (exclude). Чужое внутри .part не трогаем. → (папок, байт)."""
    # Регистр букв в путях Windows не важен: снимок задачи мог сохранить путь
    # в другом регистре — её папка всё равно активна.
    exclude = {os.path.normcase(os.path.abspath(p)) for p in (exclude or set())}
    root = os.path.join(safe_str(download_dir), _part_dirname(part_dirname))
    if not safe_str(download_dir) or not os.path.isdir(root):
        return (0, 0)
    removed = freed = 0
    for name in os.listdir(root):
        sub = os.path.join(root, name)
        if (not _PART_ID_RE.fullmatch(name) or not os.path.isdir(sub)
                or os.path.normcase(os.path.abspath(sub)) in exclude):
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


def _tree_snapshot(root: str) -> tuple[set[str], int]:
    """Пути (файлы и папки) под root и их общий размер; root — файл или папка."""
    if os.path.isfile(root):
        return {root}, os.path.getsize(root)
    paths, size = set(), 0
    for folder, dirs, files in os.walk(root):
        paths.add(folder)
        for name in files:
            path = os.path.join(folder, name)
            paths.add(path)
            try:
                size += os.path.getsize(path)
            except OSError:
                pass
    return paths, size


def _remove_new_empty(root: str, before: set[str]) -> None:
    """Убрать то, что появилось под root после снимка и пусто: aria2c при
    проверке создаёт файлы нулевой длины на месте удалённых."""
    after, _ = _tree_snapshot(root) if os.path.exists(root) else (set(), 0)
    for path in sorted(after - before, key=len, reverse=True):   # файлы раньше папок
        try:
            if os.path.isfile(path) and os.path.getsize(path) == 0:
                os.remove(path)
            elif os.path.isdir(path):
                os.rmdir(path)
        except OSError:
            pass


def _top_items(root: str, paths: list[str]) -> set[str]:
    """Верхние элементы путей под root (без учёта регистра) — что переносить.
    abspath (GetFullPathNameW) снимает конечные точки и пробелы так же, как
    Windows при создании файла: aria2c сообщает «report.», на диске — «report»
    (R128)."""
    base = os.path.normcase(os.path.abspath(root))
    tops: set[str] = set()
    for path in paths:
        full = os.path.normcase(os.path.abspath(path))
        if full.startswith(base + os.sep):
            tops.add(full[len(base) + 1:].split(os.sep, 1)[0])
    return tops


def _link_target(url: str) -> str:
    """Путь ссылки для определения её вида (строчными): у ссылок со схемой —
    без ?query и #фрагмента (?passkey= частных трекеров), у локального файла —
    как есть («#» бывает в имени)."""
    low = safe_str(url).strip().lower()
    return low if _is_local(low) else low.split("#", 1)[0].split("?", 1)[0]


def _is_torrent_link(url: str) -> bool:
    """magnet или .torrent (локальный и по ссылке); metalink — нет: его
    зеркала HTTP/FTP проксируются целиком."""
    return (safe_str(url).strip().lower().startswith("magnet:")
            or _link_target(url).endswith(".torrent"))


# Паузы между попытками переноса занятого результата: около 6 с в сумме —
# антивирус проверяет большой файл, плеер дочитывает (ревью фазы 14).
_BUSY_PAUSES = (0.1, 0.2, 0.4, 0.8, 1.5, 3.0)


def _replace_retrying(src: str, dst: str) -> None:
    """os.replace с повторами на «доступ запрещён / файл занят» (WinError 5,
    32): антивирус или плеер ненадолго держат только что скачанный файл, а
    папку с открытым внутри файлом не переименовать."""
    for pause in (*_BUSY_PAUSES, None):
        try:
            os.replace(src, dst)
            return
        except PermissionError as err:
            if pause is None or getattr(err, "winerror", None) not in (5, 32):
                raise
            time.sleep(pause)


def _is_local(url: str) -> bool:
    """Путь к файлу, а не ссылка: без схемы или с буквой диска."""
    scheme = urlsplit(safe_str(url).strip()).scheme
    return not scheme or len(scheme) == 1


def _torrent_matches(path: str, infohash: str) -> bool:
    """.torrent на месте и описывает тот же контент (infohash записи)."""
    return os.path.isfile(path) and (not infohash or torrent_infohash(path) == infohash)


def _stash_torrent(src: str, dst: str, move: bool) -> None:
    """.torrent записи — в torrents/ (dst). move — метаданные magnet из .part
    после загрузки: не перенесён — удаляется (иначе лёг бы в итог рядом с
    контентом); иначе — копия локального .torrent (уже есть — не трогаем).
    Папка данных и .part/%TEMP% бывают на разных дисках (R124)."""
    if not os.path.isfile(src):
        return                  # aria2c метаданные не сохранил — переносить нечего
    try:
        if dst:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if move:
                _move_file(src, dst)
            elif not os.path.exists(dst):
                _copy_file(src, dst)
            return
    except OSError:
        get_logger("aria2c").warning("Failed to keep torrent %s", src, exc_info=True)
    if move:
        _remove_quietly(src)


def _move_file(src: str, dst: str) -> None:
    """Перенести файл и между дисками: os.replace на другой том невозможен
    (WinError 17) — тогда копия рядом с целью и удаление исходного."""
    try:
        os.replace(src, dst)
    except OSError:
        _copy_file(src, dst)
        os.remove(src)


def _copy_file(src: str, dst: str) -> None:
    """Копия через временное имя рядом с целью: недописанный файл (нет места,
    сбой) не остаётся под именем цели. Без атрибутов исходного («только
    чтение» не переносится)."""
    temp = f"{dst}.tmp"
    try:
        shutil.copyfile(src, temp)
        os.replace(temp, dst)
    except OSError:
        _remove_quietly(temp)
        raise


_SHOW_PATH_RE = re.compile(r"^\s*\d+\|(.+?)\s*$")
_SHOW_SIZE_RE = re.compile(r"^\s*\|.*?(?:\(([\d,]+)\)|(\d+)B)\s*$")


def _parse_show_files(text: str) -> list[tuple[str, int]]:
    """Файлы из вывода `aria2c -S`: пары строк «  1|./путь» и «   |2.0MiB
    (2,097,152)» → [(путь относительно --dir, длина в байтах)]."""
    files: list[tuple[str, int]] = []
    path = None
    for line in text.splitlines():
        if m := _SHOW_PATH_RE.match(line):
            path = m.group(1)
            continue
        if path is not None and (m := _SHOW_SIZE_RE.match(line)):
            rel = path[2:] if path.startswith("./") else path
            files.append((rel, int((m.group(1) or m.group(2)).replace(",", ""))))
            path = None
    return files


def _size_mismatch(root: str, files: list[tuple[str, int]]) -> str:
    """Первый файл, чей размер на диске не совпал с торрентом ('' — все
    совпали). Файлы нулевой длины пропускаются: aria2c воссоздаёт их сам."""
    for rel, length in files:
        if length == 0:
            continue
        path = os.path.join(root, *rel.split("/"))
        try:
            size = os.path.getsize(path) if os.path.isfile(path) else -1
        except OSError:
            size = -1
        if size != length:
            return path
    return ""


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass   # не создан — так и есть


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
