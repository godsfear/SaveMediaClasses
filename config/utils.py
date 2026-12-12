"""
config/utils.py — примитивные хелперы без зависимостей от остального проекта:
безопасные преобразования, hex-цвета, разбор URL.
"""

import math
import re
import os
from typing import Any, Dict


def normalize_hex(value: object) -> str | None:
    """Цвет темы в единой форме: 6 hex-знаков в верхнем регистре без «#»;
    непригодное — None. Одна форма везде (config.json, палитра, ввод), иначе
    сравнение с дефолтом и наборами расходится из-за регистра."""
    h = safe_str(value).strip().lstrip("#").upper()
    return h if len(h) == 6 and all(c in "0123456789ABCDEF" for c in h) else None


def hex_to_flet(hex_str: str) -> str:
    h = normalize_hex(hex_str)
    return f"#{h}" if h else "#FFFFFF"


def is_valid_hex(value: str) -> bool:
    return normalize_hex(value) is not None


def download_display_name(url: str) -> str:
    """Человекочитаемое имя загрузки из URL.

    magnet — параметр dn (display name), он же реальное имя торрента;
    остальные ссылки возвращаются как есть (для yt-dlp имя берётся из метаданных
    отдельно, у прямых http-ссылок имя файла и так видно в самом URL)."""
    from urllib.parse import urlparse, parse_qs, unquote
    u = safe_str(url).strip()
    if u.lower().startswith("magnet:"):
        try:
            dn = parse_qs(urlparse(u).query).get("dn", [""])[0]
            if dn:
                return unquote(dn)
        except ValueError:
            pass  # некорректный magnet (urlparse) — показываем ссылку как есть
    # Локальный .torrent/.metalink — показываем имя файла, а не весь путь.
    if u.lower().endswith((".torrent", ".metalink")):
        return os.path.basename(u.replace("\\", "/")) or u
    return u


def magnet_btih(url: str) -> str:
    """BitTorrent info-hash (btih) из magnet-ссылки в нижнем регистре; '' если нет.

    Лежит прямо в URL: magnet:?xt=urn:btih:<HASH>&... — отдельно хранить не нужно.
    Идентифицирует содержимое торрента независимо от трекеров (tr) и имени (dn),
    поэтому годится как ключ дедупликации повторных загрузок."""
    import re
    m = re.search(r"xt=urn:btih:([0-9a-zA-Z]+)", safe_str(url), re.IGNORECASE)
    if not m:
        return ""
    value = m.group(1)
    if len(value) == 32:
        # base32 (BEP 9 допускает) — тот же SHA-1, что 40 знаков hex: приводим
        # к hex, иначе .torrent и hex-ссылка того же контента не совпадут.
        import base64
        import binascii
        try:
            return base64.b32decode(value.upper()).hex()
        except binascii.Error:
            pass
    return value.lower()


def parse_url_lines(raw: str) -> list:
    """Разобрать многострочный текст в список ссылок: по строке на ссылку, без
    пустых и дубликатов (порядок сохраняется). Разделитель — только перевод
    строки: URL и пути к .torrent-файлам могут содержать пробелы.
    Используется полем URL главного экрана и слежением за буфером обмена."""
    seen = set()
    urls = []
    for line in (raw or "").splitlines():
        u = line.strip()
        # «Копировать как путь» Проводника берёт путь в кавычки (R142).
        if len(u) >= 2 and u[0] == u[-1] == '"':
            u = u[1:-1].strip()
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    return urls


# Учётные данные в URL: «схема://логин:пароль@» → «схема://***@». Userinfo —
# до ПОСЛЕДНЕГО «@» в authority (до «/?#», пробела, кавычки): «@» в пароле
# не обрывает маску на полпути.
# Схема — не длиннее 32 знаков: без ограничения поиск с каждой позиции
# длинного слова через «-» шёл за квадратичное время (URL в 1 МБ — минуты, R144).
_URL_CREDENTIALS = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]{0,31}://)[^/?#\s'\"]*@")
# Секреты в параметрах ссылки: ключи частных трекеров (passkey, rutracker —
# pk, uk, Gazelle — authkey/torrent_pass; по ним качают от имени
# пользователя), токены, подписи, сессии (R133). Имя с pass/key/token/auth/
# sig/secret/session где угодно — лишняя маска в логе безвредна.
_SECRET_PARAMS = re.compile(
    r"([?&;](?:pk|uk|[\w.-]*(?:pass|key|token|auth|sig|secret|session)[\w.-]*)=)"
    r"[^&;#\s'\"]*", re.IGNORECASE)


def redact_url(text: str) -> str:
    """Скрыть логин и пароль и секретные параметры (passkey, token, …) во всех
    URL текста (лог, хвост вывода и сообщение в истории: лог прикладывают к
    баг-репортам). Ссылку записи истории не маскируем — по ней повтор."""
    return _SECRET_PARAMS.sub(r"\1***", _URL_CREDENTIALS.sub(r"\1***@", text))


def redact_proxy(address: str) -> str:
    """Адрес прокси без логина и пароля — и со схемой, и без неё
    («user:pw@host:port» — так его вводят в поле настроек)."""
    text = safe_str(address)
    if "://" in text:
        return redact_url(text)
    return "***@" + text.rpartition("@")[2] if "@" in text else text


def safe_str(value: Any) -> str:
    return "" if value is None else str(value)


def safe_int(value: Any, default: int = 0) -> int:
    """Целое или default. OverflowError — бесконечность (json читает 1e999
    как inf): ручная правка не должна ронять запуск."""
    if value is None or value == "": return default
    try:
        return int(float(str(value)))
    except (ValueError, TypeError, OverflowError):
        return default


def safe_float(value: Any, default: float = 0.0) -> float:
    """Конечное число или default: мусор, NaN и бесконечность из конфига не проходят."""
    try:
        result = float(value)
    except (ValueError, TypeError):
        return default
    return result if math.isfinite(result) else default


def safe_bool(value: Any, default: bool) -> bool:
    """true/false из конфига: bool или строка "true"/"false"; иное — default
    (bool("false") — True, а ручная правка "0" выключать не должна включать)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return default


def get_fallback_bool(source_dict: Dict[str, Any], key: str, default_bool: bool) -> bool:
    return safe_bool(source_dict.get(key), default_bool)


# Схемы прокси. http/https/socks5/socks5h понимают все (httpx с socksio и
# yt-dlp); socks4/socks4a — только yt-dlp: сетевые запросы приложения (версии,
# обновление, превью) с ними сообщат ошибку, aria2c откажет (supports_proxy).
# Отбрасывать socks4 нельзя: у кого yt-dlp качал через него, остались бы без прокси.
PROXY_SCHEMES = ("http", "https", "socks5", "socks5h", "socks4", "socks4a")


def normalize_proxy(raw: str) -> str:
    """Проверить и привести адрес прокси к виду scheme://host:port.

    '' → '' (прокси не задан); 'host:port' → 'http://host:port'; схема — из
    PROXY_SCHEMES. Мусор → ValueError с понятным текстом: невалидный адрес
    нельзя молча игнорировать — трафик пошёл бы мимо прокси."""
    from urllib.parse import urlsplit
    text = safe_str(raw).strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in PROXY_SCHEMES:
        raise ValueError(f"unsupported proxy scheme: {parts.scheme}")
    host = parts.hostname
    if not host:
        raise ValueError("proxy host is empty")
    if any(c.isspace() or c in "\\/@?#" for c in host):
        raise ValueError(f"invalid proxy host: {host!r}")
    _ = parts.port                    # ValueError, если порт не число/вне диапазона
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("proxy address must be scheme://[user:pass@]host[:port]")
    # «@» в пароле — %40: разбор по последнему «@» здесь и в redact_url,
    # а инструменты (httpx, yt-dlp, aria2c) раскодируют его обратно.
    userinfo, at, hostport = parts.netloc.rpartition("@")
    netloc = f"{userinfo.replace('@', '%40')}@{hostport}" if at else hostport
    return f"{scheme}://{netloc}"



def proxy_url(enabled: bool, address: str) -> str | None:
    """Адрес прокси для сетевых вызовов; None — без прокси. Единое правило для
    настроек (AppState.effective_proxy) и снимков загрузок. Адрес без схемы
    (старые записи истории) приводится, как в настройках; негодный отдаётся
    как есть: инструмент сообщит ошибку, а не пойдёт мимо прокси."""
    if not enabled:
        return None
    try:
        return normalize_proxy(address) or None
    except ValueError:
        return safe_str(address).strip() or None

def dict_diff(current: Dict[str, Any], default: Dict[str, Any],
              atomic: frozenset[str] | set[str] = frozenset()) -> Dict[str, Any]:
    """Что в current отличается от default (рекурсивно по словарям).

    Ключ, равный дефолту, опускается — так config.json хранит только выбор
    пользователя, а непереопределённое обновляется вместе с релизом (загрузчики
    from_dict дополняют недостающее дефолтами). Списки и прочие значения
    сравниваются целиком. Вложенный словарь, где нет какого-то ключа дефолта
    (удалённый аргумент в optional_args), пишется целиком: diff не умеет
    выразить удаление, а слияние с дефолтом при чтении вернуло бы ключ.
    Словари под ключами atomic (читаются заменой, а не слиянием — optional_args)
    пишутся целиком при любом отличии."""
    diff: Dict[str, Any] = {}
    for key, value in current.items():
        if key not in default:
            diff[key] = value
        elif isinstance(value, dict) and isinstance(default[key], dict):
            if key in atomic:
                if value != default[key]:
                    diff[key] = value
                continue
            if default[key].keys() - value.keys():
                diff[key] = value
                continue
            nested = dict_diff(value, default[key], atomic)
            if nested:
                diff[key] = nested
        elif value != default[key] or (isinstance(value, bool)
                                       != isinstance(default[key], bool)):
            diff[key] = value           # True == 1 в Python, но это разные значения
    return diff
