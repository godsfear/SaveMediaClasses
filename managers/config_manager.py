"""
ConfigManager — config.json (настройки) и cache.json (служебное состояние).

Схема 2 (с 1.3.0): config.json хранит только ОТЛИЧИЯ от дефолтов кода —
выбор пользователя; непереопределённое (URL, флаги, команды) обновляется
вместе с релизом. Загрузчики from_dict дополняют недостающее дефолтами.
Схема 1 (≤ 1.2.x) — полный снимок с кэшем внутри: при загрузке мигрирует
(резервная копия config.json.v1.bak, кэш → cache.json, бывшие дефолты
отбрасываются при первом сохранении).
"""

import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Protocol

from app_logging import get_logger
from managers.infra.backup import aside_path
from config import (
    ThemeConfig, NamedTheme, WindowConfig, TimeoutsConfig, ToolConfig, VersionState,
    ToolingConfig, RETIRED_COOKIE_BROWSERS,
    MAX_PARALLEL_CEILING, HISTORY_KEEP_DAYS_MAX, _LEGACY_YT_DLP_ARGS,
    _LEGACY_ARIA2_SEED_ARGS, LEGACY_ARIA2_ARGS_ALL,
    safe_str, safe_int, safe_float, safe_bool, normalize_proxy, dict_diff, redact_proxy,
)
from paths import is_unsafe_download_dir
from state import AppState, RuntimeCache

CONFIG_SCHEMA = 2
# Подмена файла конфига: повторы против коротких блокировок (антивирус).
_REPLACE_ATTEMPTS, _REPLACE_PAUSE = 3, 0.05

# Значения, бывшие дефолтами в прошлых релизах: в конфиге схемы 1 они — не
# выбор пользователя, а снимок старого дефолта. При миграции отбрасываются,
# чтобы действовал текущий дефолт.
_LEGACY_DEFAULTS: dict[tuple[str, ...], tuple[Any, ...]] = {
    # До 2026-08: full-сборка ffmpeg (~200 МБ) вместо essentials.
    ("tools", "ffmpeg", "download_url"):
        ("https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-full.zip",),
    # Формат (до 2026-07) и контейнер в аргументах yt-dlp: теперь их задают
    # пресеты качества и parameters.video.
    ("tools", "yt-dlp", "parameters", "extra_args", "value"): _LEGACY_YT_DLP_ARGS,
    # До 1.4.0: проверка winget с --proxy (см. config/tooling.py).
    ("tooling", "package_managers", "winget", "check", "optional_args"):
        ({"proxy_url": ["--proxy", "{proxy_url}"]},),
}

# Старые дефолты, которые надо снимать и в схеме 2: их туда записали 1.4.0/1.5.0,
# мигрируя конфиг ≤ 1.2.x (1.3.x записать их не мог — они совпадали с его
# дефолтом, и dict_diff их опускал).
_LEGACY_DEFAULTS_ANY_SCHEMA: dict[tuple[str, ...], tuple[Any, ...]] = {
    # Прежние дефолты флагов скачивания aria2c (до 1.4.0 — без
    # --follow-torrent=mem, 1.4–1.7.1 — без --follow-metalink=mem).
    ("tools", "aria2c", "parameters", "download"): LEGACY_ARIA2_ARGS_ALL,
    ("tools", "aria2c", "parameters", "seed"):     (_LEGACY_ARIA2_SEED_ARGS,),
    # До 1.8.0: детектор winget без папки пакетов в PATH.
    ("tooling", "detectors", "winget", "path_fragment"): ("/microsoft/winget/links/",),
}


# Неизвестные ключи config.json текущей схемы (новая версия, ручная правка)
# сохраняются на любой глубине словарей с фиксированными ключами. Под этими
# ключами — словари с ключами пользователя (пресеты, аргументы, наборы темы,
# менеджеры пакетов): «неизвестное» там — удалённое им, его не возвращаем;
# бинарники, которых код не знает (ffplay), не переносятся.
_USER_KEYED = frozenset({"optional_args", "presets", "saved", "package_managers",
                         "detectors", "binaries"})
# Ключи корня, которые читает load(), но не пишет save(): переходные ключи
# темы (сохранённые, они вернули бы старые цвета) и служебные.
_ROOT_KNOWN = frozenset({"schema", "language", "theme_mode", "theme_dark", "theme_light",
                         "saved_themes"})


def _unknown_tree(raw: Dict[str, Any], default: Dict[str, Any]) -> Dict[str, Any]:
    """Ключи raw, которых нет в default, — рекурсивно по словарям с
    фиксированными ключами (кроме _USER_KEYED)."""
    unknown: Dict[str, Any] = {}
    for key, value in raw.items():
        if key not in default:
            unknown[key] = value
        elif (isinstance(value, dict) and isinstance(default[key], dict)
              and key not in _USER_KEYED):
            nested = _unknown_tree(value, default[key])
            if nested:
                unknown[key] = nested
    return unknown


def _merge_unknown(diff: Dict[str, Any], unknown: Dict[str, Any]) -> Dict[str, Any]:
    """Вернуть неизвестные ключи в сохраняемое (своё — главнее)."""
    merged = dict(diff)
    for key, value in unknown.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_unknown(merged[key], value)
        elif key not in merged:
            merged[key] = value
    return merged


def _drop_legacy(raw: Dict[str, Any], table: dict[tuple[str, ...], tuple[Any, ...]]) -> None:
    """Убрать из сырого конфига значения, равные старым дефолтам (действует текущий)."""
    for path, old_values in table.items():
        node: Any = raw
        for key in path[:-1]:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict) and node.get(path[-1]) in old_values:
            del node[path[-1]]


def _same_path(value: Any, path: str) -> bool:
    """Строка value — тот же путь, что path (регистр и разделители не важны)."""
    if not isinstance(value, str) or not value.strip():
        return False
    return _norm_path(value.strip()) == _norm_path(path)


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _registry_tool_defaults() -> Dict[str, ToolConfig]:
    from managers.tool_registry import default_tools_config
    return default_tools_config()


@dataclass(frozen=True)
class ConfigLoadIssue:
    """Что пошло не так при загрузке — чтобы сообщить пользователю.

    kind="broken"        — файл не разобран и отложен в detail (backup/*.broken-<время>);
                           загружены дефолты, сохранение работает.
    kind="unreadable"    — файл есть, но прочитать его не удалось (detail — он сам);
                           загружены дефолты, сохранение ЗАБЛОКИРОВАНО, чтобы не
                           затереть настройки пользователя дефолтами.
    kind="proxy_invalid" — сохранённый адрес прокси непригоден (detail — он сам);
                           прокси выключен и адрес сброшен, остальное загружено."""
    kind: str
    detail: str


# ── Настройки AppState (блок "settings") — ОДИН список для чтения и записи ──
# ключ → чтение(значение из файла, дефолт). Нет ключа — дефолт.

def _str_or_default(value: Any, default: str) -> str:
    return default if value is None or value == "" else str(value)


_SETTINGS: dict[str, Callable[[Any, Any], Any]] = {
    "download_path":      _str_or_default,
    # Пустой адрес — выбор пользователя (очистил поле), а не «нет значения»:
    # иначе после перезапуска кнопка в шапке включила бы прокси на удалённый адрес.
    "proxy_address":      lambda value, default: safe_str(value),
    "proxy_enabled":      safe_bool,
    "download_tool":      _str_or_default,
    "max_parallel":       lambda value, default: max(1, min(MAX_PARALLEL_CEILING,
                                                            safe_int(value, default))),
    "clipboard_watch":    safe_bool,
    "history_keep_days":  lambda value, default: max(0, min(HISTORY_KEEP_DAYS_MAX,
                                                            safe_int(value, default))),
    "notify_on_complete": safe_bool,
}


def settings_to_dict(state: AppState) -> Dict[str, Any]:
    return {key: getattr(state, key) for key in _SETTINGS}


def settings_from_dict(cfg: Dict[str, Any], defaults: AppState) -> Dict[str, Any]:
    """Значения настроек для AppState(**...): прочитанные или дефолтные."""
    return {key: read(cfg[key], getattr(defaults, key)) if key in cfg
            else getattr(defaults, key) for key, read in _SETTINGS.items()}


class Languages(Protocol):
    """Каталог языков интерфейса (в приложении — i18n.Locale)."""

    def default_language(self) -> str:
        """Язык «из коробки» (в приложении — язык ОС)."""
        ...

    def resolve_language(self, code: str) -> str:
        """Сохранённый код → доступный язык."""
        ...


class ConfigManager:

    def __init__(self, config_file: str, cache_file: str | None = None,
                 tool_defaults: Callable[[], Dict[str, ToolConfig]] | None = None,
                 *, languages: Languages) -> None:
        """tool_defaults — дефолтные конфиги инструментов (реестр); по умолчанию
        реестр приложения, тесты могут подставить свой. languages — каталог
        языков: менеджер не знает про файлы локалей (managers ↛ i18n)."""
        self.config_file = config_file
        self.cache_file = cache_file or str(Path(config_file).with_name("cache.json"))
        self._tool_defaults = tool_defaults or _registry_tool_defaults
        self._languages = languages
        self._log = get_logger("app")
        # Кэш из конфига схемы 1 (до появления cache.json) — забирает load_cache.
        self._legacy_cache: RuntimeCache | None = None
        # Итог последней load(): None — всё в порядке. Публикует его app.py,
        # когда интерфейс готов (шина синхронная, подписчиков ещё нет).
        self.load_issues: list[ConfigLoadIssue] = []
        self._save_blocked = False
        self._failed_paths: set = set()    # запись не удалась — повтор без пауз
        # Ключи config.json текущей схемы, которых эта версия не знает (новый
        # выпуск той же схемы, ручная правка): save() возвращает их на место.
        self._unknown: dict[str, Any] = {}

    # ── Загрузка ──────────────────────────────────────────────────────────────

    def defaults(self) -> AppState:
        """Настройки «из коробки» — с дефолтами инструментов из реестра."""
        return AppState(tools=self._tool_defaults(), language=self._languages.default_language())

    def load(self) -> AppState:
        """Читает config.json и возвращает заполненный AppState.
        При любой ошибке возвращает AppState с дефолтами."""
        defaults = self.defaults()
        self._unknown = {}
        raw = self._read_raw()
        if raw is None:
            return defaults
        schema = safe_int(raw.get("schema"), 1)
        if schema <= CONFIG_SCHEMA:
            _drop_legacy(raw, _LEGACY_DEFAULTS_ANY_SCHEMA)
        if schema < CONFIG_SCHEMA:
            self._migrate_v1(raw)
        elif schema > CONFIG_SCHEMA:
            # Файл более новой версии (откат релиза): читаем, что понимаем, но
            # не перезаписываем — иначе её настройки пропали бы молча.
            self._log.warning("Config schema %s is newer than %s: saving disabled",
                              schema, CONFIG_SCHEMA)
            self._save_blocked = True
            self.load_issues.append(ConfigLoadIssue("newer_schema", str(self.config_file)))

        cfg = raw.get("settings", {}) if isinstance(raw.get("settings"), dict) else {}
        if schema == CONFIG_SCHEMA:
            # Только уровни с фиксированными ключами: в словарях с ключами
            # пользователя (theme.saved, optional_args) «неизвестное» — это
            # удалённое им, и запомнить его значило бы вернуть удалённое.
            # Переходные ключи темы load() ещё читает (_load_themes) — это не
            # «неизвестное»: сохранённые, они вернули бы старые цвета.
            self._unknown = _unknown_tree(
                {k: v for k, v in raw.items() if k not in _ROOT_KNOWN},
                self._serialize(defaults))
        settings = settings_from_dict(cfg, defaults)
        if is_unsafe_download_dir(settings["download_path"]):
            # Корень профиля или папка конфига yt-dlp папкой загрузки — нельзя
            # (R143): скачанное могло бы подменить конфиг и плагины yt-dlp.
            self._log.warning("Unsafe download folder: %s", settings["download_path"])
            self.load_issues.append(ConfigLoadIssue("download_dir_profile_root",
                                                    settings["download_path"]))
            settings["download_path"] = defaults.download_path
        raw_proxy = settings["proxy_address"]
        try:
            settings["proxy_address"] = normalize_proxy(raw_proxy)
        except ValueError:
            # Невалидный адрес нельзя ни использовать (сеть падала бы), ни молча
            # игнорировать при включённом прокси (трафик пошёл бы мимо него).
            self._log.warning("Invalid proxy address in config: %r", redact_proxy(raw_proxy))
            settings.update(proxy_enabled=False, proxy_address="")
            self.load_issues.append(ConfigLoadIssue("proxy_invalid", redact_proxy(raw_proxy)))
        if settings["proxy_enabled"] and not settings["proxy_address"]:
            # Включён, но без адреса (ручная правка) — трафик шёл бы напрямую
            # при индикаторе «ВКЛ».
            settings["proxy_enabled"] = False
            self.load_issues.append(ConfigLoadIssue("proxy_required", ""))

        tools_raw = raw.get("tools", {})
        tools = {}
        for tool_name, tool_default in defaults.tools.items():
            raw_tool = tools_raw.get(tool_name, {}) if isinstance(tools_raw, dict) else {}
            if isinstance(raw_tool, dict):
                # Полиморфно: подкласс выбирается по типу дефолта (YtDlpConfig / базовый ToolConfig).
                tools[tool_name] = type(tool_default).from_dict(raw_tool, tool_default)
            else:
                tools[tool_name] = tool_default
        self._drop_unsupported_cookie_browser(tools)

        theme_mode, theme_dark, theme_light, saved_themes = self._load_themes(raw)

        return AppState(
            **settings,
            tools         = tools,
            tooling       = ToolingConfig.from_dict(
                raw.get("tooling", {}) if isinstance(raw.get("tooling"), dict) else {},
                defaults.tooling,
            ),
            theme_mode   = theme_mode,
            theme_dark   = theme_dark,
            theme_light  = theme_light,
            saved_themes = saved_themes,
            window   = WindowConfig.from_dict(raw.get("window", {})),
            language = self._languages.resolve_language(
                safe_str(raw.get("language")) or defaults.language),
            timeouts = TimeoutsConfig.from_dict(raw.get("timeouts", {})),
        )

    def _drop_unsupported_cookie_browser(self, tools: Dict[str, Any]) -> None:
        """Браузер cookies, который предлагали прежние версии, а yt-dlp не
        знает («yandex»), ронял каждую загрузку (yt-dlp отвергает его при
        разборе опций, код 2) — выключаем с сообщением (R125). Проверяется
        только имя: профиль, связка ключей и контейнер
        (BROWSER[+KEYRING][:PROFILE][::CONTAINER]) — как есть."""
        cookies = getattr(getattr(tools.get("yt-dlp"), "parameters", None), "cookies", None)
        browser = safe_str(getattr(cookies, "browser", "")).strip()
        if not browser or browser == "none":
            return
        name = re.split(r"[+:]", browser, maxsplit=1)[0].lower()
        if name in RETIRED_COOKIE_BROWSERS:
            self._log.warning("Unsupported cookie browser in config: %r", browser)
            cookies.browser = "none"
            self.load_issues.append(ConfigLoadIssue("cookies_browser_unsupported", browser))

    @staticmethod
    def _load_themes(raw: Dict[str, Any]):
        """Загрузить режим + две палитры + именованные наборы из блока "theme".

        Поддерживаются три формата (мягкая миграция):
          • новый      — "theme": {mode, dark, light, saved};
          • переходный — ключи theme_mode/theme_dark/theme_light/saved_themes в корне;
          • старейший  — "theme" = одна палитра (становится тёмной)."""
        block = raw.get("theme")
        block = block if isinstance(block, dict) else {}
        is_container = any(k in block for k in ("mode", "dark", "light", "saved"))

        if is_container:
            src_mode, src_dark = block.get("mode"), block.get("dark")
            src_light, src_saved = block.get("light"), block.get("saved")
            legacy_single: Dict[str, Any] = {}
        else:
            src_mode, src_dark = raw.get("theme_mode"), raw.get("theme_dark")
            src_light, src_saved = raw.get("theme_light"), raw.get("saved_themes")
            legacy_single = block   # старый одиночный "theme" → тёмная палитра

        mode = safe_str(src_mode) or "dark"
        mode = "light" if mode == "light" else "dark"

        dark_raw = src_dark if isinstance(src_dark, dict) else legacy_single
        theme_dark = ThemeConfig.from_dict(dark_raw)

        theme_light = (ThemeConfig.from_dict(src_light, ThemeConfig.light_default())
                       if isinstance(src_light, dict) else ThemeConfig.light_default())

        saved: Dict[str, NamedTheme] = {}
        if isinstance(src_saved, dict):
            for name, entry in src_saved.items():
                if isinstance(entry, dict):
                    saved[name] = NamedTheme.from_dict(entry)
        return mode, theme_dark, theme_light, saved

    @staticmethod
    def _load_tool_versions(raw: Dict[str, Any], tools_raw: Any) -> Dict[str, VersionState]:
        """Загрузить runtime-версии из секции "tool_versions".

        Мягкая миграция: если секции нет (старый формат), собрать версии из
        legacy-полей tools.*.current/latest/status и tools.*.binaries.*.* —
        чтобы при первом запуске не терять отображение и не форсить пере-проверку.
        """
        tv_raw = raw.get("tool_versions")
        if isinstance(tv_raw, dict):
            return {
                name: VersionState.from_dict(d)
                for name, d in tv_raw.items() if isinstance(d, dict)
            }

        versions: Dict[str, VersionState] = {}
        if isinstance(tools_raw, dict):
            for tool_name, raw_tool in tools_raw.items():
                if not isinstance(raw_tool, dict):
                    continue
                if any(k in raw_tool for k in ("current", "latest", "status")):
                    versions[tool_name] = VersionState.from_dict(raw_tool)
                legacy_bins = raw_tool.get("binaries", {})
                if isinstance(legacy_bins, dict):
                    for bin_name, bin_data in legacy_bins.items():
                        if isinstance(bin_data, dict) and any(
                            k in bin_data for k in ("current", "latest", "status")
                        ):
                            versions[bin_name] = VersionState.from_dict(bin_data)
        return versions

    # ── Сохранение ────────────────────────────────────────────────────────────

    def save(self, state: AppState) -> bool:
        """AppState → config.json: только отличия от дефолтов (схема 2).
        False — записать не удалось (файл только для чтения, занят). Запрет
        записи (нечитаемый файл, новая схема) — не сбой: о нём уже сказано при
        старте."""
        if self._save_blocked:
            self._log.warning("Config not saved: %s is unreadable or from a newer version",
                              self.config_file)
            return True
        diff = dict_diff(self._serialize(state), self._serialize(self.defaults()),
                         # extra_args — целиком: выключенный текст без "state"
                         # прочитался бы как включённый (конфиги ≤ 1.10).
                         atomic={"optional_args", "extra_args"})
        diff = _merge_unknown(diff, self._unknown)
        # Язык — всегда: его дефолт зависит от языка ОС, и выбор, совпавший с
        # ним, иначе не сохранился бы (смена языка Windows меняла бы и наш).
        data = {"schema": CONFIG_SCHEMA, **diff, "language": state.language}
        # Без изменений — не перезаписываем: время изменения config.json —
        # признак «данные менялись» при выборе папки данных (paths.py).
        if self._same_as_on_disk(self.config_file, data):
            return True
        return self._write_json(self.config_file, data)

    @staticmethod
    def _same_as_on_disk(path, data: Dict[str, Any]) -> bool:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read() == json.dumps(data, ensure_ascii=False, indent=4)
        except (OSError, UnicodeDecodeError):
            return False

    @staticmethod
    def language_of(config_file) -> str | None:
        """Язык из config.json без полной загрузки (сообщение «уже запущено»
        до старта приложения); None — не задан или файл не читается."""
        try:
            with open(config_file, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        lang = raw.get("language") if isinstance(raw, dict) else None
        return lang if isinstance(lang, str) and lang else None

    def load_cache(self) -> RuntimeCache:
        """cache.json → RuntimeCache. Нет файла — кэш из конфига схемы 1 (если
        только что мигрировали) или пустой; битый — пустой: это не настройки,
        проверка инструментов просто пройдёт заново."""
        if not os.path.exists(self.cache_file):
            return self._legacy_cache or RuntimeCache()
        try:
            with open(self.cache_file, "r", encoding="utf-8-sig") as f:
                return RuntimeCache.from_dict(json.load(f))
        except (OSError, ValueError, UnicodeDecodeError):
            self._log.warning("Cache could not be read, starting fresh: %s",
                              self.cache_file, exc_info=True)
            return RuntimeCache()

    def save_cache(self, cache: RuntimeCache) -> bool:
        return self._write_json(self.cache_file, cache.to_dict())

    @staticmethod
    def _serialize(state: AppState) -> Dict[str, Any]:
        return {
            "settings": settings_to_dict(state),
            "tools":    {k: v.to_dict() for k, v in state.tools.items()},
            "tooling":  state.tooling.to_dict(),
            "window":   state.window.to_dict(),
            "timeouts": state.timeouts.to_dict(),
            "theme": {
                "mode":  state.theme_mode,
                "dark":  state.theme_dark.to_dict(),
                "light": state.theme_light.to_dict(),
                "saved": {k: v.to_dict() for k, v in state.saved_themes.items()},
            },
            "language": state.language,
        }

    def _write_json(self, path, data: Dict[str, Any]) -> bool:
        """Записать через временный файл + os.replace: оборванная запись (сбой
        диска, убитый процесс) не оставит пользователя без файла. Подмену
        повторяем: антивирус или индексатор ненадолго держат файл. False — не
        записано, .tmp убран."""
        tmp_path = f"{path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=4)
                # Данные на диске ДО подмены: иначе сбой питания после replace
                # может оставить пустой/рваный файл.
                f.flush()
                os.fsync(f.fileno())
            # После известного сбоя — без пауз: запись идёт в потоке интерфейса,
            # и каждая правка при недоступном файле подтормаживала бы окно.
            attempts = 1 if path in self._failed_paths else _REPLACE_ATTEMPTS
            for attempt in range(attempts):
                try:
                    os.replace(tmp_path, path)
                    self._failed_paths.discard(path)
                    return True
                except PermissionError:
                    if attempt + 1 == attempts:
                        raise
                    time.sleep(_REPLACE_PAUSE)
        except OSError:
            self._log.exception("Failed to save %s", path)
            self._failed_paths.add(path)
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return False

    # ── Миграция схемы 1 → 2 ──────────────────────────────────────────────────

    def _migrate_v1(self, raw: Dict[str, Any]) -> None:
        """Конфиг ≤ 1.2.x: резервная копия (для отката на старую версию), кэш —
        в RuntimeCache, снимки прошлых дефолтов — прочь. Сам файл перепишется
        в схеме 2 при первом сохранении."""
        backup = f"{self.config_file}.v1.bak"
        if not os.path.exists(backup):
            try:
                shutil.copy2(self.config_file, backup)
            except OSError:
                self._log.warning("Failed to back up %s", self.config_file, exc_info=True)
        cfg = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
        # Схема 1 хранила всё — и прежний дефолт папки загрузки (%USERPROFILE%\\
        # Downloads): это снимок, а не выбор — пусть действует текущий
        # (перенесённые «Загрузки»).
        if _same_path(cfg.get("download_path"), os.path.join(os.path.expanduser("~"), "Downloads")):
            del cfg["download_path"]
        overrides = cfg.get("managed_overrides")
        # Бинарники, которых в приложении больше нет (ffplay), — не переносим.
        known = {name for tool in self._tool_defaults().values() for name in tool.binaries}
        versions = self._load_tool_versions(raw, raw.get("tools", {}))
        self._legacy_cache = RuntimeCache(
            tool_versions={k: v for k, v in versions.items() if k in known},
            last_check_time=safe_float(cfg.get("last_check_time"), 0.0),
            last_needs_update=safe_bool(cfg.get("last_needs_update"), False),
            managed_overrides=[n for n in overrides if isinstance(n, str)]
                              if isinstance(overrides, list) else [],
        )
        _drop_legacy(raw, _LEGACY_DEFAULTS)

    # ── Приватное ─────────────────────────────────────────────────────────────

    def _read_raw(self) -> Dict[str, Any] | None:
        """Сырые данные config.json; None — файла нет или он непригоден.

        Файл пользователя никогда не перезаписывается молча: непригодный
        откладывается в сторону, нечитаемый — блокирует сохранение."""
        self.load_issues = []
        self._save_blocked = False
        if not os.path.exists(self.config_file):
            return None
        try:
            # utf-8-sig: BOM оставляют Блокнот и PowerShell 5.1 (Set-Content -Encoding UTF8).
            with open(self.config_file, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except (ValueError, UnicodeDecodeError):   # JSONDecodeError — подкласс ValueError
            self._log.warning("Config is not valid JSON: %s", self.config_file, exc_info=True)
            return self._quarantine()
        except OSError:
            self._log.warning("Config could not be read: %s", self.config_file, exc_info=True)
            self._block_saving()
            return None
        if not isinstance(data, dict):
            self._log.warning("Config is not a JSON object: %s", self.config_file)
            return self._quarantine()
        return data

    def _quarantine(self) -> None:
        """Отложить непригодный файл в backup/ (config.json.broken-<время>) для
        разбора/восстановления."""
        try:
            broken = aside_path(str(self.config_file), "broken")
            os.replace(self.config_file, broken)
        except OSError:
            self._log.warning("Failed to move aside %s", self.config_file, exc_info=True)
            self._block_saving()
            return None
        self.load_issues.append(ConfigLoadIssue("broken", broken))
        return None

    def _block_saving(self) -> None:
        self._save_blocked = True
        self.load_issues.append(ConfigLoadIssue("unreadable", str(self.config_file)))
