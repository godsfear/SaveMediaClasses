"""
AppState — настройки приложения (то, что выбирает пользователь).
RuntimeCache — служебное состояние (версии инструментов, время проверки):
отдельный файл cache.json, его потеря безвредна.

Правило: виджеты отображают состояние, но не хранят его.
- Читать из state, записывать в state.
- ConfigManager.save() пишет в config.json только ОТЛИЧИЯ от дефолтов кода;
  ConfigManager.load() дополняет их дефолтами.

Слой state не знает реестр инструментов: дефолты инструментов (с URL)
внедряет ConfigManager (Services.create → tool_registry).
"""

from dataclasses import dataclass, field
from typing import Any, Dict

from paths import DEFAULT_DOWNLOAD_PATH
from config import (
    ThemeConfig, NamedTheme, WindowConfig, TimeoutsConfig,
    ToolConfig, YtDlpConfig, Aria2cConfig, VersionState, ToolingConfig,
    DEFAULT_PROXY_ADDRESS, DEFAULT_MAX_PARALLEL,
    proxy_url, safe_bool, safe_float,
)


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

    # ── Инструменты: СТАТИЧЕСКИЙ конфиг (URL, имена, команды) ─────────────────
    # Заполняет ConfigManager дефолтами реестра; пустой — только в тестах.
    tools: Dict[str, ToolConfig] = field(default_factory=dict)

    # ── Способы системной установки: команды package manager + detectors ─────
    tooling: ToolingConfig = field(default_factory=ToolingConfig)

    # ── Тема: режим (отдельная ось) + две всегда-живые палитры ───────────────
    # theme_mode выбирает активную палитру; редактируются независимо. Именованные
    # наборы (saved_themes) — отдельные снимки, каждый помнит свой mode.
    theme_mode:  str         = "dark"
    theme_dark:  ThemeConfig = field(default_factory=ThemeConfig.dark_default)
    theme_light: ThemeConfig = field(default_factory=ThemeConfig.light_default)
    saved_themes: Dict[str, NamedTheme] = field(default_factory=dict)

    # ── Геометрия и язык ──────────────────────────────────────────────────────
    window:   WindowConfig = field(default_factory=WindowConfig)
    # «Из коробки» — язык ОС: его подставляет ConfigManager (внедрённый
    # default_language); сам AppState от глобального Locale не зависит.
    language: str          = "en"

    # ── Сетевые таймауты ──────────────────────────────────────────────────────
    timeouts: TimeoutsConfig = field(default_factory=TimeoutsConfig)

    # ── Прокси ────────────────────────────────────────────────────────────────
    # Инвариант: proxy_address — '' или адрес, прошедший normalize_proxy (его
    # держат границы: ConfigManager.load и экран настроек).

    def effective_proxy(self) -> str | None:
        """Адрес прокси для сетевых вызовов; None — без прокси. Единственный
        источник для httpx, yt-dlp, aria2c и HTTP(S)_PROXY команд обновления.
        winget им не пользуется: у него свои настройки прокси (--proxy требует
        разрешения администратора и не понимает SOCKS). Правило — общее со
        снимками загрузок (config.utils.proxy_url)."""
        return proxy_url(self.proxy_enabled, self.proxy_address)

    # ── Активная палитра по режиму (совместимость со всеми чтениями .theme) ───
    @property
    def theme(self) -> ThemeConfig:
        return self.theme_light if self.theme_mode == "light" else self.theme_dark

    # ── Типобезопасный доступ к конфигам инструментов ─────────────────────────
    # Нет конфига (или не того типа) — создаётся в самом state, чтобы запись
    # через аксессор не терялась во временном объекте.

    def _tool(self, name: str, kind: type) -> Any:
        cfg = self.tools.get(name)
        if not isinstance(cfg, kind):
            cfg = self.tools[name] = kind()
        return cfg

    @property
    def ytdlp(self) -> YtDlpConfig:
        return self._tool("yt-dlp", YtDlpConfig)

    @property
    def ffmpeg(self) -> ToolConfig:
        return self._tool("ffmpeg", ToolConfig)

    @property
    def deno(self) -> ToolConfig:
        return self._tool("deno", ToolConfig)

    @property
    def aria2c(self) -> Aria2cConfig:
        return self._tool("aria2c", Aria2cConfig)


@dataclass
class RuntimeCache:
    """Служебное состояние между запусками — не настройки (cache.json)."""
    # Версии бинарников по последней проверке, ключ — имя бинарника
    # (yt-dlp, deno, ffmpeg, ffprobe, aria2c).
    tool_versions: Dict[str, VersionState] = field(default_factory=dict)
    last_check_time:   float = 0.0
    last_needs_update: bool  = False
    # Бинарники, для которых проверка выбрала managed-копию вместо устаревшей
    # системной (ToolResolver.prefer_managed), — восстанавливаются при старте.
    managed_overrides: list[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool_versions":     {k: v.to_dict() for k, v in self.tool_versions.items()},
            "last_check_time":   self.last_check_time,
            "last_needs_update": self.last_needs_update,
            "managed_overrides": list(self.managed_overrides),
        }

    @staticmethod
    def from_dict(d: Any) -> "RuntimeCache":
        d = d if isinstance(d, dict) else {}
        versions = d.get("tool_versions")
        overrides = d.get("managed_overrides")
        return RuntimeCache(
            tool_versions={name: VersionState.from_dict(v)
                           for name, v in (versions or {}).items() if isinstance(v, dict)}
                          if isinstance(versions, dict) else {},
            last_check_time=safe_float(d.get("last_check_time"), 0.0),
            last_needs_update=safe_bool(d.get("last_needs_update"), False),
            managed_overrides=[n for n in overrides if isinstance(n, str)]
                              if isinstance(overrides, list) else [],
        )
