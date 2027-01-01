"""
Locale — загрузчик языковых файлов из locale/*.json в типизированный dataclass.

Использование:
    from i18n import Locale
    strings = Locale.load()
    print(strings.btn_check)

Добавить новый язык: положить locale/<code>.json с теми же ключами.
Добавить новую строку: добавить поле в Strings + ключ во все JSON-файлы.
"""

import ctypes
import json
import sys
import os
from dataclasses import dataclass, fields

from app_logging import get_logger

_log = get_logger("i18n")


@dataclass
class Strings:
    # Заголовки секций
    section_network:      str = ""
    section_downloaders:  str = ""
    section_cookies:      str = ""
    section_ytdlp:        str = ""
    section_ytdlp_urls:   str = ""
    section_aria2:        str = ""
    section_aria2_urls:   str = ""
    section_deps:         str = ""
    section_deps_urls:    str = ""
    section_theme:        str = ""
    section_modes:        str = ""
    section_appearance:   str = ""

    # Группы цветов
    theme_group_controls: str = ""
    theme_group_text:     str = ""
    theme_group_surfaces: str = ""
    theme_group_status:   str = ""

    # Поля темы
    color_accent:         str = ""
    color_header:         str = ""
    color_switch:         str = ""
    color_text:           str = ""
    color_text_secondary: str = ""
    color_text_muted:     str = ""
    color_progress:       str = ""
    color_button:         str = ""
    color_button_text:    str = ""
    color_appbar:         str = ""
    color_bottom_bar:     str = ""
    color_card:           str = ""
    color_surface:        str = ""
    color_border:         str = ""
    color_bg:             str = ""
    color_status_ok:      str = ""
    color_status_error:   str = ""
    color_status_warning: str = ""
    color_status_running: str = ""

    # Режим и наборы тем
    theme_mode_dark:         str = ""
    theme_mode_light:        str = ""
    theme_mode_tooltip:      str = ""
    theme_saved_label:       str = ""
    btn_theme_save:          str = ""
    btn_theme_apply:         str = ""
    btn_theme_delete:        str = ""
    theme_save_dialog_title: str = ""
    theme_name_label:        str = ""
    btn_cancel:              str = ""
    btn_ok:                  str = ""
    btn_close:               str = ""
    btn_back:                str = ""
    btn_delete:              str = ""
    btn_replace:             str = ""
    btn_reset:               str = ""
    color_palette_tooltip:   str = ""
    theme_reset_confirm:     str = ""
    theme_delete_confirm:    str = ""  # "{name}"
    theme_overwrite_confirm: str = ""  # "{name}"
    history_delete_confirm:  str = ""  # "{name}"
    history_delete_confirm_unfinished: str = ""  # "{name}"

    # Поля настроек
    proxy_label:        str = ""
    yt_args_label:      str = ""
    max_parallel_label: str = ""
    switch_clean:       str = ""
    switch_playlist:    str = ""
    switch_metadata:    str = ""
    switch_source:      str = ""

    # Куки
    cookies_label:      str = ""
    cookies_none:       str = ""
    cookies_chrome:     str = ""
    cookies_firefox:    str = ""
    cookies_edge:       str = ""
    cookies_opera:      str = ""
    cookies_brave:      str = ""
    cookies_vivaldi:    str = ""
    cookies_chromium:   str = ""
    cookies_whale:      str = ""
    cookies_switch_off: str = ""
    cookies_switch_on:  str = ""  # содержит {browser}

    # Язык
    language_label:     str = ""

    # Кнопки
    btn_check:          str = ""
    btn_update:         str = ""
    btn_checking:       str = ""
    btn_updating:       str = ""
    btn_reset_theme:    str = ""
    theme_hint:         str = ""

    # Статусы
    status_waiting:     str = ""
    status_checking:    str = ""
    status_ok:          str = ""
    status_updates:     str = ""
    status_all_ok:      str = ""  # {mins}
    status_has_updates: str = ""  # {mins}
    status_prep:        str = ""
    status_done_ok:     str = ""
    status_done_errors: str = ""
    status_critical:    str = ""  # {err}

    # Инструменты
    tool_dash:          str = ""  # {name}
    tool_versions:      str = ""  # {name} {loc} {rem}
    tool_querying:      str = ""  # {name} {loc}

    # Инструменты — отображаемые статусы (перевод sentinel-значений из tools_manager)
    tool_status_missing:      str = ""  # "Not installed" / "Отсутствует"
    tool_status_error:        str = ""  # "[Error]" / "[Ошибка]"
    tool_status_call_error:   str = ""  # "[Call error]" / "[Ошибка вызова]"
    tool_name_status:         str = ""  # {name}, {status}
    tool_status_timeout:      str = ""  # "[No response]" / "[Не ответил]"
    tool_status_needs_python: str = ""  # "[Needs Python 3]" / "[Нужен Python 3]"

    # Статусы обновления инструментов (показываются во время update_all)
    tool_update_downloading: str = ""  # "downloading..."
    tool_update_ok:          str = ""  # "updated successfully"
    tool_update_error:       str = ""  # "error: {detail}"
    tool_update_busy:        str = ""  # "waiting for downloads to finish"
    tool_update_via_manager: str = ""  # "update it with {hint}"
    update_dev_latest:       str = ""  # "{version}" — последний релиз (запуск из исходников)
    seed_content_missing:    str = ""
    seed_no_seeder:          str = ""
    config_proxy_required:   str = ""
    config_cookies_browser_unsupported: str = ""  # {detail} — сохранённый браузер
    config_download_dir_profile_root:   str = ""  # {detail} — сохранённая папка
    download_dir_profile_root:          str = ""  # {path} — выбранная папка
    config_newer_schema:     str = ""  # "{detail}" — путь к config.json
    config_save_failed:      str = ""  # "{detail}" — путь к config.json
    history_issue_title:     str = ""
    history_reset:           str = ""  # "{detail}" — куда отложена испорченная база
    data_moved:              str = ""  # "{src}", "{dst}" — откуда и куда скопированы данные
    data_moved_aside:        str = ""  # то же и "{aside}" — куда отложена своя история профиля
    data_copy_failed:        str = ""  # "{src}", "{dst}" — копия не удалась
    data_stale:              str = ""  # "{src}" — новее, но только чтение; "{dst}" — используется
    status_tools_unchecked:  str = ""  # "{names}" — чьи версии проверить не удалось
    data_conflict:           str = ""  # "{src}" — используется; "{dst}" — куда отложен профиль
    data_foreign_profile:    str = ""  # "{src}" — портативная (только чтение); "{dst}" — чужой профиль
    err_cleaning_temp:       str = ""
    history_unavailable:     str = ""  # "{detail}" — путь к базе
    tool_update_manual:      str = ""  # "install manually: {hint}" (non-Windows ffmpeg)

    # Загрузки — финальные сообщения в карточке
    download_completed:  str = ""  # "Download complete!" / "Загрузка завершена!"
    download_error_os:           str = ""  # "OS error: {detail}"
    download_error_code:         str = ""  # "Error (code {code})"
    download_error_youtube_auth: str = ""

    # Обновление SaveMedia (строка статуса при старте и кнопка в About)
    update_check:        str = ""
    update_checking:     str = ""
    update_latest:       str = ""
    update_available:    str = ""  # {version}
    update_install:      str = ""  # {version}
    update_open_page:    str = ""  # {version}
    update_downloading:  str = ""
    update_busy:         str = ""
    update_failed:       str = ""  # {detail}
    update_check_failed: str = ""

    # Окно «О программе»
    about_tooltip:       str = ""
    about_subtitle:      str = ""
    about_features:      str = ""  # пункты через перевод строки

    # URL поля
    url_yt_api:          str = ""
    url_yt_download:     str = ""
    url_deno_release:    str = ""
    url_ffmpeg_version:  str = ""
    url_ffmpeg_download: str = ""
    url_aria2_release:   str = ""

    # Выбор загрузчика на главном экране (yt-dlp / aria2c)
    downloader_label:    str = ""
    downloader_auto:     str = ""

    # Качество видео (пресеты yt-dlp); ключи пресетов (1080p и т.п.) не переводятся
    quality_label:       str = ""
    quality_best:        str = ""

    # Субтитры (дропдаун на главном экране); пункты-языки берут имена из локалей
    subs_label:          str = ""
    subs_off:            str = ""
    subs_auto:           str = ""
    subs_all:            str = ""

    # Пакетная загрузка (несколько ссылок строками + файлы-задания)
    btn_add_files:       str = ""
    files_select_text:   str = ""
    batch_started:       str = ""   # {n}
    batch_skipped:       str = ""   # {n} {m}

    # Слежение за буфером обмена (тумблер в тулбаре)
    clipboard_on:        str = ""
    clipboard_off:       str = ""
    clipboard_added:     str = ""

    # История: поиск и срок хранения
    history_search_hint: str = ""
    section_history:     str = ""
    history_keep_label:  str = ""
    history_keep_forever: str = ""
    history_keep_n_days: str = ""   # {n}
    history_shorten_confirm: str = ""   # {n} — сколько записей будет удалено
    btn_history_shorten:  str = ""

    # Системные уведомления о финале загрузки
    notify_label:        str = ""
    notify_done:         str = ""   # {name}
    notify_failed:       str = ""   # {name}

    # Очистка временных папок aria2c
    btn_clean_temp:      str = ""
    clean_temp_confirm:  str = ""
    clean_temp_result:   str = ""  # {n} {size}
    clean_temp_empty:    str = ""

    # main_screen
    header_folder:        str = ""
    header_download:      str = ""
    header_queue:         str = ""
    folder_not_selected:  str = ""
    url_label:            str = ""
    url_hint:             str = ""
    btn_clear:            str = ""
    btn_download:         str = ""
    btn_download_tooltip: str = ""
    btn_open_log:         str = ""
    switch_audio_only:    str = ""
    switch_cookies:       str = ""
    status_postprocessing: str = ""
    status_cancelled:     str = ""
    status_paused:        str = ""
    btn_pause:            str = ""
    btn_resume:           str = ""
    btn_retry:            str = ""
    btn_error_details:    str = ""
    btn_open_file:        str = ""
    status_tools_ok:      str = ""
    status_tools_update:  str = ""
    status_tool_missing:  str = ""  # {tool}
    err_url_empty:        str = ""
    err_url_invalid:      str = ""
    err_max_parallel:     str = ""  # {n}
    err_already_active:   str = ""
    err_startup:          str = ""  # {error}, {log}
    date_months:          str = ""  # 12 коротких названий через пробел
    duration_sec:         str = ""  # {s}
    duration_min_sec:     str = ""  # {m}, {s}
    already_running:      str = ""
    close_confirm_title:  str = ""
    update_installer_blocked: str = ""
    update_ready_busy:        str = ""
    update_installing:        str = ""
    update_install_now:       str = ""
    update_redownload:       str = ""
    update_wait_tools:       str = ""
    update_closing:          str = ""
    seed_checking:           str = ""
    seed_content_changed:    str = ""
    seed_unchecked:          str = ""
    err_app_installing:      str = ""
    close_confirm_tools_title: str = ""
    close_confirm_tools:     str = ""
    update_install_now_confirm: str = ""
    update_failed_title:  str = ""
    update_install_failed: str = ""  # {code}, {log}
    update_not_started:   str = ""  # {log}
    close_confirm_text:   str = ""
    btn_exit_anyway:      str = ""
    btn_close_unsaved:    str = ""
    folder_missing:       str = ""  # {path}
    size_units:           str = ""  # пять единиц через пробел: байт … ТБ
    size_units_binary:    str = ""  # B KiB MiB GiB TiB — как в выводе yt-dlp/aria2c
    decimal_point:        str = ""
    progress_speed:       str = ""  # {speed}
    progress_eta:         str = ""  # {time} — сколько осталось
    progress_fragment:    str = ""  # {done}, {total} — фрагменты потокового видео
    exit_save_failed:     str = ""  # {detail} — путь к config.json
    config_issue_title:   str = ""
    config_broken:        str = ""  # {detail}
    config_unreadable:    str = ""  # {detail}
    config_proxy_invalid: str = ""  # {detail}
    proxy_invalid:        str = ""
    proxy_required:       str = ""
    err_proxy_unreachable: str = ""
    err_proxy_unsupported: str = ""  # {tool}
    err_proxy_unsupported_torrent: str = ""  # {tool}
    proxy_trackers_only:   str = ""
    err_check_downloader: str = ""
    dup_warning_title:    str = ""
    dup_warning:          str = ""  # {when}

    # history_screen
    header_history:       str = ""
    history_empty:        str = ""
    filter_all:           str = ""
    filter_completed:     str = ""
    filter_failed:        str = ""
    filter_cancelled:     str = ""
    filter_incomplete:    str = ""
    filter_seeding:       str = ""
    btn_refresh:          str = ""
    btn_open_folder:      str = ""
    btn_delete_record:    str = ""
    status_completed:     str = ""
    status_failed:        str = ""
    status_running:       str = ""
    status_incomplete:    str = ""
    status_seeding:       str = ""
    btn_seed:             str = ""
    btn_seed_stop:        str = ""
    seed_no_path:         str = ""
    seed_failed:          str = ""  # {name}, {error}
    tag_mp3:              str = ""
    tag_proxy:            str = ""
    tag_proxy_trackers:   str = ""
    tag_cookies:          str = ""
    tag_playlist:         str = ""
    stats_text:           str = ""  # {total} {ok} {fail} {avg}
    stats_avg:            str = ""  # {n}

    # app.py
    proxy_on:             str = ""
    proxy_off:            str = ""
    proxy_tooltip:        str = ""
    nav_history:          str = ""
    appbar_history:       str = ""
    appbar_settings:      str = ""
    appbar_main:          str = ""
    btn_folder:           str = ""
    btn_exit:             str = ""
    folder_select_text:   str = ""

    def fmt(self, key: str, **kwargs) -> str:
        """Получить строку по имени поля и подставить kwargs через format."""
        text = getattr(self, key, key)
        if kwargs:
            try:
                text = text.format(**kwargs)
            except (KeyError, ValueError, IndexError):
                # Ошибка в переводе (плейсхолдер не совпал) — показываем строку
                # как есть, но фиксируем: это баг локали.
                _log.warning("Locale string %r: bad placeholders", key, exc_info=True)
        return text


class Locale:
    DEFAULT_LANG = "en"
    _cache: dict = {}
    _available_cache: list | None = None  # кэш списка доступных языков
    _paths = None  # AppPaths, внедряется через configure() в композиционном корне

    @classmethod
    def configure(cls, paths) -> None:
        """Внедрить единый источник путей (вызывается один раз в main.py)."""
        cls._paths = paths

    @classmethod
    def _locale_dir(cls):
        """Папка с locale/*.json из внедрённых путей (тесты — conftest.py)."""
        if cls._paths is None:
            raise RuntimeError("Locale.configure(paths) не вызван")
        return cls._paths.locale_dir

    @classmethod
    def load(cls, lang: str | None = None) -> Strings:
        """
        Загрузить locale/<lang>.json и вернуть Strings.
        Если lang не указан, используется язык системной локали.
        При отсутствии файла — fallback на английский.
        """
        lang = cls.default_language() if lang is None else cls.resolve_language(lang)

        if lang in cls._cache:
            return cls._cache[lang]

        locale_dir = cls._locale_dir()
        path = os.path.join(locale_dir, f"{lang}.json")

        if not os.path.exists(path):
            if lang != cls.DEFAULT_LANG:
                return cls.load(cls.DEFAULT_LANG)
            return Strings()

        try:
            # utf-8-sig: BOM оставляют Блокнот и PowerShell 5.1.
            with open(path, encoding="utf-8-sig") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("locale is not a JSON object")
        except (OSError, ValueError, UnicodeDecodeError):
            _log.warning("Locale %s could not be read", path, exc_info=True)
            # Английский — а не пустой интерфейс без единой подписи. В кэш: load
            # зовут на каждое событие прогресса, файл не перечитываем.
            result = cls.load(cls.DEFAULT_LANG) if lang != cls.DEFAULT_LANG else Strings()
            cls._cache[lang] = result
            return result

        # Заполняем только известные поля — лишние ключи в JSON игнорируются
        known = {f.name for f in fields(Strings)}
        kwargs = {k: v for k, v in data.items() if k in known}
        result = Strings(**kwargs)

        # Пустые поля заполняем английскими значениями (fallback для неполных переводов)
        if lang != cls.DEFAULT_LANG:
            en = cls.load(cls.DEFAULT_LANG)
            for f in fields(Strings):
                if not getattr(result, f.name):
                    setattr(result, f.name, getattr(en, f.name))

        cls._cache[lang] = result
        return result

    @classmethod
    def default_language(cls) -> str:
        """Вернуть доступный язык для системной локали или английский."""
        return cls.resolve_language(cls._system_language_code())

    @classmethod
    def resolve_language(cls, lang: str | None) -> str:
        """Сопоставить код языка с файлами locale/*.json и откатиться на en."""
        requested = cls._normalize_language_code(lang)
        available = {code for code, _ in cls.available()}
        by_normalized = {
            cls._normalize_language_code(code).lower(): code
            for code in available
            if cls._normalize_language_code(code)
        }

        if requested:
            key = requested.lower()
            if key in by_normalized:
                return by_normalized[key]

            base = key.split("_", 1)[0]
            if base in by_normalized:
                return by_normalized[base]

        return cls.DEFAULT_LANG

    @classmethod
    def _system_language_code(cls) -> str | None:
        if sys.platform == "win32":
            code = cls._windows_user_locale()
            if code:
                return code

        for var_name in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"):
            value = os.environ.get(var_name)
            if value:
                code = cls._normalize_language_code(value)
                if code:
                    return code

        return None

    @staticmethod
    def _windows_user_locale() -> str | None:
        try:
            buffer = ctypes.create_unicode_buffer(85)
            length = ctypes.windll.kernel32.GetUserDefaultLocaleName(buffer, len(buffer))
            return buffer.value if length else None
        except Exception:
            return None

    @staticmethod
    def _normalize_language_code(value: str | None) -> str:
        if not value:
            return ""

        code = str(value).strip()
        if not code:
            return ""

        code = code.split(":", 1)[0]
        code = code.split(".", 1)[0]
        code = code.split("@", 1)[0]
        code = code.replace("-", "_")

        if code.lower() in {"c", "posix"}:
            return ""

        return code

    @classmethod
    def available(cls) -> list[tuple[str, str]]:
        """
        Вернуть список (code, native_name) доступных языков.
        Имя читается из самого JSON (ключ '_name' если есть, иначе code).
        Результат кэшируется — файлы читаются только при первом вызове.
        """
        if cls._available_cache is not None:
            return cls._available_cache
        locale_dir = cls._locale_dir()
        result = []
        try:
            for fname in sorted(os.listdir(locale_dir)):
                if fname.endswith(".json"):
                    code = fname[:-5]
                    try:
                        with open(os.path.join(locale_dir, fname), encoding="utf-8-sig") as f:
                            data = json.load(f)
                        name = data.get("_name", code)
                    except Exception:
                        name = code
                    result.append((code, name))
        except OSError:
            _log.warning("Failed to list locales in %s", locale_dir, exc_info=True)
        cls._available_cache = result
        return result
