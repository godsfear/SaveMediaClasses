"""
AppState — единственный источник истины для всего состояния приложения.

Правило: виджеты отображают состояние, но не хранят его.
- Читать из state, записывать в state.
- ConfigManager.save() сериализует state → JSON.
- ConfigManager.load() десериализует JSON → state.
"""

from dataclasses import dataclass, field
from typing import Dict

from config import (
    ThemeConfig, NamedTheme, WindowConfig, TimeoutsConfig,
    ToolConfig, YtDlpConfig, Aria2cConfig, VersionState, ToolingConfig,
    DEFAULT_DOWNLOAD_PATH, DEFAULT_PROXY_ADDRESS, DEFAULT_MAX_PARALLEL,
)
from i18n import Locale
# Импорт реестра прямой: managers/__init__ пуст (см. его docstring), поэтому
# цепочка state → tool_registry → config ациклична и безопасна.
from managers.tool_registry import DEFAULT_TOOLS, default_tools_config


def _tool_default(name: str) -> ToolConfig:
    """Дефолтный конфиг конкретного инструмента из реестра — fallback для аксессоров."""
    for tool in DEFAULT_TOOLS:
        if tool.name == name:
            return tool.default_config()
    return ToolConfig()


@dataclass
class AppState:
    # ── Настройки загрузки ────────────────────────────────────────────────────
    download_path: str  = field(default_factory=lambda: DEFAULT_DOWNLOAD_PATH)
    proxy_enabled: bool = False
    proxy_address: str  = field(default_factory=lambda: DEFAULT_PROXY_ADDRESS)
    # Выбранный загрузчик: "auto" (по типу ссылки) | "yt-dlp" | "aria2c". Запоминается.
    download_tool: str  = "auto"
    # Лимит одновременных загрузок; применяется на лету (DownloadManager читает
    # его динамически). Персистится в settings.max_parallel.
    max_parallel:  int  = DEFAULT_MAX_PARALLEL
    # Слежение за буфером обмена: скопированные ссылки добавляются в поле URL.
    clipboard_watch: bool = False
    # Срок хранения истории, дней; 0 = хранить всё. Чистка — при старте и при
    # смене настройки; статусы incomplete/running/seeding не удаляются.
    history_keep_days: int = 0
    # Системные уведомления о завершении/сбое загрузки (только когда окно
    # свёрнуто или не в фокусе — на виду статус и так показывается).
    notify_on_complete: bool = True

    # ── Мета-состояние ────────────────────────────────────────────────────────
    last_check_time:   float = 0.0
    last_needs_update: bool  = False
    # Бинарники, для которых проверка выбрала managed-копию вместо устаревшей
    # системной (ToolResolver.prefer_managed), — восстанавливаются при старте.
    managed_overrides: list[str] = field(default_factory=list)

    # ── Инструменты: СТАТИЧЕСКИЙ конфиг (URL, имена, команды) ─────────────────
    tools: Dict[str, ToolConfig] = field(default_factory=default_tools_config)

    # ── Способы системной установки: команды package manager + detectors ─────
    tooling: ToolingConfig = field(default_factory=ToolingConfig)

    # ── Инструменты: RUNTIME-состояние версий, ключ — имя бинарника ───────────
    # (yt-dlp, deno, ffmpeg, ffplay, ffprobe, aria2c). Отделено от конфига; заполняется
    # проверкой версий, персистится в секции "tool_versions" config.json.
    tool_versions: Dict[str, VersionState] = field(default_factory=dict)

    # ── Тема: режим (отдельная ось) + две всегда-живые палитры ───────────────
    # theme_mode выбирает активную палитру; редактируются независимо. Именованные
    # наборы (saved_themes) — отдельные снимки, каждый помнит свой mode.
    theme_mode:  str         = "dark"
    theme_dark:  ThemeConfig = field(default_factory=ThemeConfig.dark_default)
    theme_light: ThemeConfig = field(default_factory=ThemeConfig.light_default)
    saved_themes: Dict[str, NamedTheme] = field(default_factory=dict)

    # ── Геометрия и язык ──────────────────────────────────────────────────────
    window:   WindowConfig = field(default_factory=WindowConfig)
    language: str          = field(default_factory=Locale.default_language)

    # ── Сетевые таймауты ──────────────────────────────────────────────────────
    timeouts: TimeoutsConfig = field(default_factory=TimeoutsConfig)

    # ── Прокси ────────────────────────────────────────────────────────────────
    # Инвариант: proxy_address — '' или адрес, прошедший normalize_proxy (его
    # держат границы: ConfigManager.load и экран настроек).

    def effective_proxy(self) -> str | None:
        """Адрес прокси для сетевых вызовов; None — без прокси. Единственный
        источник для httpx, yt-dlp, aria2c, winget и HTTP(S)_PROXY."""
        return (self.proxy_address or None) if self.proxy_enabled else None

    # ── Активная палитра по режиму (совместимость со всеми чтениями .theme) ───
    @property
    def theme(self) -> ThemeConfig:
        return self.theme_light if self.theme_mode == "light" else self.theme_dark

    # ── Типобезопасный доступ к конфигам инструментов ─────────────────────────
    # Имена инструментов локализованы здесь, а не разбросаны строками по UI.
    # При отсутствии/неверном типе ключа — настоящий дефолт инструмента из
    # реестра (с реальными URL), а не пустышка.

    @property
    def ytdlp(self) -> YtDlpConfig:
        cfg = self.tools.get("yt-dlp")
        if isinstance(cfg, YtDlpConfig):
            return cfg
        return _tool_default("yt-dlp")  # type: ignore[return-value]

    @property
    def ffmpeg(self) -> ToolConfig:
        cfg = self.tools.get("ffmpeg")
        return cfg if isinstance(cfg, ToolConfig) else _tool_default("ffmpeg")

    @property
    def deno(self) -> ToolConfig:
        cfg = self.tools.get("deno")
        return cfg if isinstance(cfg, ToolConfig) else _tool_default("deno")

    @property
    def aria2c(self) -> Aria2cConfig:
        cfg = self.tools.get("aria2c")
        if isinstance(cfg, Aria2cConfig):
            return cfg
        return _tool_default("aria2c")  # type: ignore[return-value]
