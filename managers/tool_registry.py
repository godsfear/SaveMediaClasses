"""
managers/tool_registry.py — конкретные инструменты и реестр по умолчанию.

Здесь — вся специфика внешних инструментов. Движок (ToolsManager) её не знает.

Чтобы добавить инструмент:
  1. Реализовать подкласс BaseTool в этом файле (parse_version /
     fetch_remote_version / install + default_config с секцией binaries).
  2. Дописать его в DEFAULT_TOOLS.
  Метод binaries() общий (в BaseTool) — он строится из cfg.binaries, поэтому
  переопределять его не нужно. Дефолтный конфиг объявляется прямо в инструменте
  (default_config) и автоматически попадает в default_tools_config() —
  отдельной правки в пакете config не требуется.
"""

from __future__ import annotations

import os
import platform
import re
from urllib.parse import urlsplit, urlunsplit
import shutil
import sys
from typing import TYPE_CHECKING, Dict

from app_logging import get_logger
from config import (
    safe_str,
    DEFAULT_YT_API_URL, DEFAULT_YT_DOWNLOAD_URL,
    DEFAULT_FFMPEG_VERSION_URL, DEFAULT_FFMPEG_DOWNLOAD_URL,
    DEFAULT_ARIA2_RELEASE_URL, DEFAULT_DENO_RELEASE_URL,
    ToolConfig, YtDlpConfig, Aria2cConfig, BinaryDef, CommandSpec,
    YtDlpParameters, VersionError,
)
from managers.infra.checksum import expected_sha256
from managers.infra.http import get_ok
from managers.tool_specs import (
    BaseTool, InstallContext, ManualInstallRequired,
    install_binary, install_zip, GitHubReleaseTool,
)

if TYPE_CHECKING:
    import httpx

_log = get_logger("tools")
_UA = {"User-Agent": "Mozilla/5.0"}


# ── yt-dlp ────────────────────────────────────────────────────────────────────

class YtDlpTool(GitHubReleaseTool):
    """Один self-contained бинарник, скачиваемый напрямую с GitHub Releases."""

    name = "yt-dlp"
    GUARD_ARGS = ("--ignore-config",)
    # Как в официальном exe: скрипт JS-проверок YouTube и прочие зависимости
    # (default) и curl_cffi. Голый «uv tool install yt-dlp» их не ставит.
    UV_EXTRAS = ("default", "curl-cffi")
    _DATE_RE = re.compile(r"^\d{4}\.\d{2}\.\d{2}")

    def default_config(self) -> ToolConfig:
        return YtDlpConfig(
            version_url  = DEFAULT_YT_API_URL,
            download_url = DEFAULT_YT_DOWNLOAD_URL,
            binaries     = {
                self.name: BinaryDef(filename="yt-dlp",
                                     version_probe=CommandSpec(("--version",)),
                                     is_primary=True),
            },
            self_update  = CommandSpec(args=("-U",)),
            parameters   = YtDlpParameters(),
        )

    def missing_runtime(self) -> bool:
        """
        На Windows скачивается self-contained yt-dlp.exe — рантайм не нужен.
        На Linux/macOS используется generic-сборка, которой нужен системный Python 3
        (self-contained сборки _linux/_macos мы не качаем). Если Python нет —
        бинарник не запустится, поэтому предупреждаем пользователя.
        """
        if os.name == "nt":
            return False
        return not (shutil.which("python3") or shutil.which("python"))

    def parse_version(self, binary: BinaryDef, output: str) -> str:
        lines = output.splitlines()
        if not lines:
            return ""
        first_token = safe_str(lines[0].split()[0]) if lines[0].split() else ""
        if first_token and self._DATE_RE.match(first_token):
            return first_token
        return safe_str(lines[0])

    async def install(self, ctx: InstallContext) -> None:
        # Хеш — из SHA2-256SUMS рядом с exe (тот же каталог релиза), до пробного
        # запуска скачанного. ponytail: при ссылке на latest список и exe
        # берутся двумя запросами — в минуту выхода релиза они могут
        # разойтись (отказ, повтор помогает); ссылка на конкретный релиз
        # решила бы это, если станет заметно.
        parts = urlsplit(ctx.download_url)
        folder, _, name = parts.path.rstrip("/").rpartition("/")
        sums_url = urlunsplit((parts.scheme, parts.netloc, f"{folder}/SHA2-256SUMS", "", ""))
        sha256 = await expected_sha256(ctx.client, sums_url, name)
        await install_binary(ctx, ctx.download_url, self.primary_binary(ctx.state), sha256)

# ── Deno (JS runtime для полноценной поддержки YouTube в yt-dlp) ────────────

class DenoTool(GitHubReleaseTool):
    """Один self-contained бинарник из официальных GitHub Releases."""

    name = "deno"
    _VERSION_RE = re.compile(r"^deno\s+([0-9]+(?:\.[0-9]+){1,2})", re.IGNORECASE)

    def default_config(self) -> ToolConfig:
        return ToolConfig(
            release_url=DEFAULT_DENO_RELEASE_URL,
            binaries={
                self.name: BinaryDef(filename="deno",
                                     version_probe=CommandSpec(("--version",)),
                                     is_primary=True),
            },
            self_update=CommandSpec(args=("upgrade",)),
        )

    def parse_version(self, binary: BinaryDef, output: str) -> str:
        first = safe_str(output.splitlines()[0]) if output.splitlines() else ""
        match = self._VERSION_RE.search(first)
        return safe_str(match.group(1)) if match else ""

    async def install(self, ctx: InstallContext) -> None:
        asset = self._asset_name()
        url = await self.release_asset_url(ctx, lambda name: name == asset)
        await install_zip(ctx, url, {f"deno{ctx.ext}"}, "deno")

    @staticmethod
    def _asset_name() -> str:
        machine = platform.machine().lower()
        if machine in ("arm64", "aarch64"):
            arch = "aarch64"
        elif machine in ("amd64", "x86_64"):
            arch = "x86_64"
        else:
            raise ManualInstallRequired(
                "https://docs.deno.com/runtime/getting_started/installation/"
            )
        if os.name == "nt":
            target = "pc-windows-msvc"
        elif sys.platform == "darwin":
            target = "apple-darwin"
        elif sys.platform.startswith("linux"):
            target = "unknown-linux-gnu"
        else:
            raise ManualInstallRequired("https://docs.deno.com/runtime/getting_started/installation/")
        return f"deno-{arch}-{target}.zip"


# ── ffmpeg-комплект (ffmpeg + ffprobe; ffplay приложению не нужен) ──────────────────────────────

class FfmpegTool(BaseTool):
    """
    Один логический инструмент, поставляющий три бинарника одним zip-архивом.
    Авто-установка только на Windows; на остальных ОС — подсказка пакетного менеджера.
    """

    name = "ffmpeg"
    _VERSION_RE = re.compile(r"version\s+([0-9.]+)", re.IGNORECASE)
    _FALLBACK_RE = re.compile(r"([0-9.]+)")
    _REMOTE_RE = re.compile(r"\d[\w.\-]{0,63}")

    def default_config(self) -> ToolConfig:
        return ToolConfig(
            version_url  = DEFAULT_FFMPEG_VERSION_URL,
            download_url = DEFAULT_FFMPEG_DOWNLOAD_URL,
            binaries     = {
                self.name: BinaryDef(filename="ffmpeg",
                                     version_probe=CommandSpec(("-version",)),
                                     is_primary=True),
                "ffprobe": BinaryDef(filename="ffprobe",
                                      version_probe=CommandSpec(("-version",))),
            },
        )

    def parse_version(self, binary: BinaryDef, output: str) -> str:
        lines = output.splitlines()
        if not lines:
            return ""
        first = safe_str(lines[0])
        m = self._VERSION_RE.search(first) or self._FALLBACK_RE.search(first)
        if m:
            return safe_str(m.group(1))
        parts = first.split()
        return safe_str(parts[0]) if parts else ""

    async def fetch_remote_version(self, client: "httpx.AsyncClient", url: str) -> str:
        res = await get_ok(client, url, headers=_UA)
        text = res.text.strip()
        # 200 с HTML-заглушкой (капча, провайдер) — тоже не версия.
        if not self._REMOTE_RE.fullmatch(text):
            raise ValueError(f"Unexpected ffmpeg version response: {text[:200]!r}")
        return text

    async def install(self, ctx: InstallContext) -> None:
        if os.name != "nt":
            raise ManualInstallRequired(self._manual_hint())
        members = {f"{b.filename}.exe" for b in self.binaries(ctx.state)}
        await install_zip(ctx, ctx.download_url, members, "ffmpeg")

    @staticmethod
    def _manual_hint() -> str:
        import sys
        if sys.platform == "darwin":
            return "brew install ffmpeg"
        return ("apt: sudo apt install ffmpeg  "
                "•  dnf: sudo dnf install ffmpeg  "
                "•  pacman: sudo pacman -S ffmpeg")


# ── aria2c (внешний загрузчик yt-dlp) ────────────────────────────────────────

class Aria2cTool(GitHubReleaseTool):
    """
    Один бинарник aria2c. Релизы — на GitHub, в zip-архиве сборки под Windows
    (aria2-X.Y.Z-win-64bit-buildN.zip → внутри папки лежит aria2c.exe).
    Авто-установка только на Windows; на остальных ОС — подсказка пакетного менеджера.

    И версия, и установка опираются на releases/latest API: имя ассета содержит
    версию, поэтому прямого «latest»-URL на zip нет — нужный ассет ищется в JSON.
    """

    name = "aria2c"
    _TAG_RE     = re.compile(r"(\d+\.\d+(?:\.\d+)?)")
    _VERSION_RE = re.compile(r"version\s+([0-9.]+)", re.IGNORECASE)

    def default_config(self) -> ToolConfig:
        return Aria2cConfig(
            release_url  = DEFAULT_ARIA2_RELEASE_URL,
            binaries     = {
                self.name: BinaryDef(filename="aria2c",
                                     version_probe=CommandSpec(("--version",)),
                                     is_primary=True),
            },
        )

    def parse_version(self, binary: BinaryDef, output: str) -> str:
        # Первая строка вида "aria2 version 1.37.0".
        lines = output.splitlines()
        if not lines:
            return ""
        first = safe_str(lines[0])
        m = self._VERSION_RE.search(first) or self._TAG_RE.search(first)
        return safe_str(m.group(1)) if m else ""

    def tag_version(self, tag: str):
        m = self._TAG_RE.search(tag)          # "release-1.37.0" → "1.37.0"
        return safe_str(m.group(1)) if m else VersionError.UNKNOWN

    async def install(self, ctx: InstallContext) -> None:
        if os.name != "nt":
            raise ManualInstallRequired(self._manual_hint())
        # Имя ассета содержит версию — прямого «latest»-URL на zip нет.
        url = await self.release_asset_url(
            ctx, lambda name: "win-64bit" in name and name.endswith(".zip"))
        primary = self.primary_binary(ctx.state)
        await install_zip(ctx, url, {f"{primary.filename}.exe"}, "aria2")

    @staticmethod
    def _manual_hint() -> str:
        import sys
        if sys.platform == "darwin":
            return "brew install aria2"
        return ("apt: sudo apt install aria2  "
                "•  dnf: sudo dnf install aria2  "
                "•  pacman: sudo pacman -S aria2")


# ── Реестр по умолчанию ───────────────────────────────────────────────────────

def build_default_tools() -> list[BaseTool]:
    """Список инструментов приложения. Порядок = порядок отображения в настройках."""
    return [YtDlpTool(), DenoTool(), FfmpegTool(), Aria2cTool()]


DEFAULT_TOOLS: list[BaseTool] = build_default_tools()


def default_tools_config() -> Dict[str, ToolConfig]:
    """
    Дефолтная конфигурация всех инструментов — собирается из самих инструментов.
    Единый источник истины: правится только default_config() конкретного инструмента.
    """
    return {tool.name: tool.default_config() for tool in DEFAULT_TOOLS}
