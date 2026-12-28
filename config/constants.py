"""
config/constants.py — константы приложения: интервалы, лимиты, сетевые
параметры, дефолтные URL и CLI-аргументы инструментов.

Только значения (без классов и логики) — модуль ни от чего не зависит.
"""

import os

# ── Константы приложения ──────────────────────────────────────────────────────

CHECK_INTERVAL_SECONDS = 6 * 3600
DEFAULT_MAX_PARALLEL   = 5       # одновременных загрузок по умолчанию (settings.max_parallel)
MAX_PARALLEL_CEILING   = 50      # верхняя граница клампа (защита от опечатки в config.json)
# Срок хранения истории: больше ста лет — то же, что «не чистить», а огромное
# значение переполняло бы вычисление даты.
HISTORY_KEEP_DAYS_MAX  = 36500
CLIPBOARD_POLL_SECONDS = 1.0     # период опроса буфера обмена (слежение за ссылками)
CLIPBOARD_MAX_CHARS    = 4000    # длиннее — это документ, а не ссылки; игнорируем
ERROR_TAIL_LINES       = 20      # сколько последних строк вывода хранить для диагностики ошибки
CARD_LINGER_SECONDS    = 3       # сколько карточка висит после финала/паузы перед удалением
SEED_LOG_INTERVAL_SECONDS = 600  # как часто логировать строку раздачи aria2 (SEED спамит ~1/с)
PERSIST_DEBOUNCE_SECONDS  = 1.0  # пауза тишины перед записью config.json (правка цвета
                                 # шлёт SettingsChangedEvent на каждый символ)

# ── Сетевые константы (chunk / timeout) ──────────────────────────────────────
DOWNLOAD_CHUNK_SIZE    = 16_384  # байт/итерацию при скачивании инструментов
THUMBNAIL_TIMEOUT      = 15.0    # секунд — общий async-таймаут скачивания thumbnail
THUMBNAIL_SOCK_TIMEOUT = 10      # секунд — connect-таймаут httpx для thumbnail
# Пакетные менеджеры (winget, uv) и self-update (deno upgrade) качают сами и
# ставят — это минуты, а не сетевой таймаут фазы. Обрыв на середине мог
# оставить системный пакет полуустановленным.
PACKAGE_CHECK_TIMEOUT   = 120.0  # секунд — winget upgrade (список обновлений)
PACKAGE_UPGRADE_TIMEOUT = 900.0  # секунд — обновление системной копии целиком

DEFAULT_PROXY_ADDRESS = "socks5://127.0.0.1:1080"
# Аргументы yt-dlp для видео: контейнер склейки. Отдельно от поля «Дополнительные
# аргументы»: из поля их легко было стереть по ошибке. Формата (-f)
# здесь НЕТ — им владеют пресеты качества (DEFAULT_QUALITY_PRESETS): при "best"
# yt-dlp использует свой встроенный дефолт bestvideo*+bestaudio/best.
DEFAULT_VIDEO_ARGS    = "--merge-output-format mp4"
# Прежние дефолты поля (контейнер; формат + контейнер) — для миграции конфигов.
_LEGACY_YT_DLP_ARGS   = ("--merge-output-format mp4",
                         "-f bestvideo+bestaudio/best --merge-output-format mp4")

DEFAULT_YT_API_URL          = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"
DEFAULT_YT_DOWNLOAD_URL     = (
    "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
    if os.name == "nt" else
    "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp"
)
DEFAULT_FFMPEG_VERSION_URL  = "https://www.gyan.dev/ffmpeg/builds/release-version"
DEFAULT_FFMPEG_DOWNLOAD_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

# aria2 публикует релизы на GitHub. Имя ассета содержит версию
# (aria2-X.Y.Z-win-64bit-buildN.zip), поэтому стабильного "latest"-URL на сам
# zip нет: и проверка версии, и установка идут через releases/latest API —
# Aria2cTool.install() сам находит нужный ассет в ответе. Отсюда один URL.
DEFAULT_ARIA2_RELEASE_URL   = "https://api.github.com/repos/aria2/aria2/releases/latest"

# Deno нужен yt-dlp для решения JavaScript-проверок YouTube. И проверка, и
# установка используют releases/latest API: имя архива зависит от ОС/архитектуры.
DEFAULT_DENO_RELEASE_URL    = "https://api.github.com/repos/denoland/deno/releases/latest"

# Фиксированные CLI-флаги aria2c для скачивания. ВАЖНО (от них зависит логика
# приложения): --summary-interval=0 (парсинг прогресса по \r-строке без спама),
# --auto-save-interval=1 (контрольный .aria2 актуален для pause/resume),
# --continue=true (докачка), --seed-time=0 (не сидировать торрент после докачки).
# Для торрент/metalink-ссылок Aria2cProvider.build_command дополнительно
# добавляет --check-integrity=true (структурно, в коде): докачка брошенной
# загрузки без контрольного .aria2 идёт по хешам кусков, а не с нуля.
# --follow-torrent=mem: скачанный по http(s) .torrent aria2 держит в памяти, а не
# кладёт рядом с результатом (иначе «результат» — два элемента и папка загрузки).
# --follow-metalink=mem — то же для .metalink по ссылке.
DEFAULT_ARIA2_ARGS          = ("--summary-interval=0 --console-log-level=warn "
                               "--continue=true --auto-file-renaming=false "
                               "--allow-overwrite=true --auto-save-interval=1 --seed-time=0 "
                               "--follow-torrent=mem --follow-metalink=mem")
# Подпапка временных загрузок в папке назначения: <папка>/.part/<id> — общая
# для загрузчиков (у aria2c имя настраивается, у yt-dlp — всегда это).
PART_DIRNAME                = ".part"
DEFAULT_ARIA2_PART_DIRNAME  = PART_DIRNAME
# Флаги РАЗДАЧИ (seed): проверить уже скачанные файлы и раздавать без лимита по
# ratio (0.0 = без лимита), пока пользователь не остановит. --check-integrity нужен,
# т.к. контрольный .aria2 удаляется после докачки (его перемещаем/чистим).
# Флаги 1.0.0–1.3.1 (без --follow-torrent=mem): снимок старого дефолта в
# конфиге и записях истории — не выбор пользователя.
_LEGACY_ARIA2_ARGS          = ("--summary-interval=0 --console-log-level=warn "
                               "--continue=true --auto-file-renaming=false "
                               "--allow-overwrite=true --auto-save-interval=1 --seed-time=0")
# Флаги 1.4.0–1.7.1 (без --follow-metalink=mem) — тоже прежний дефолт.
_LEGACY_ARIA2_ARGS_1_4      = _LEGACY_ARIA2_ARGS + " --follow-torrent=mem"
# Все прежние дефолты флагов скачивания: в записях истории и в конфиге
# заменяются текущим.
LEGACY_ARIA2_ARGS_ALL       = (_LEGACY_ARIA2_ARGS, _LEGACY_ARIA2_ARGS_1_4)
_LEGACY_ARIA2_SEED_ARGS     = ("--summary-interval=0 --console-log-level=warn "
                               "--check-integrity=true --seed-ratio=0.0 --bt-detach-seed-only=false")
DEFAULT_ARIA2_SEED_ARGS     = ("--summary-interval=0 --console-log-level=warn "
                               "--check-integrity=true --seed-ratio=0.0 --bt-detach-seed-only=false "
                               "--follow-torrent=mem")

# Браузеры для cookies (--cookies-from-browser): (ключ, i18n-ключ имени).
# Единый реестр: дропдаун в настройках и переключатель главного экрана строятся
# из него — добавление браузера не требует правок в экранах. Только те, что
# принимает yt-dlp (README yt-dlp, --cookies-from-browser; safari — только
# macOS): другой браузер yt-dlp отвергает при разборе опций, и падала бы каждая
# загрузка (R125 — «yandex»).
# Браузеры, которые предлагали прежние версии, а yt-dlp не принимает: такой
# выбор в config.json сбрасывается с сообщением. Неизвестное этой версии
# (добавлено более новой, ручная правка) — не трогаем: его мог начать
# принимать обновлённый yt-dlp.
RETIRED_COOKIE_BROWSERS = frozenset({"yandex"})
COOKIE_BROWSERS = [
    ("none",     "cookies_none"),
    ("chrome",   "cookies_chrome"),
    ("firefox",  "cookies_firefox"),
    ("edge",     "cookies_edge"),
    ("opera",    "cookies_opera"),
    ("brave",    "cookies_brave"),
    ("vivaldi",  "cookies_vivaldi"),
    ("chromium", "cookies_chromium"),
    ("whale",    "cookies_whale"),
]

# Что «Открыть файл» в истории открывает ассоциацией Windows: медиа, субтитры,
# документы, архивы. Остальное (exe, scr, lnk, url, chm, скрипты, неизвестное)
# скачано из сети и могло бы запуститься — для него только «Открыть папку».
# Файл без расширения — тоже нет (ShellExecute нашёл бы <имя>.exe рядом);
# папку многофайлового торрента открывает проверка is_dir.
OPENABLE_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".webm", ".avi", ".mov", ".m4v", ".flv", ".wmv", ".mpg", ".mpeg",
    ".ts", ".3gp", ".mp3", ".m4a", ".aac", ".opus", ".ogg", ".oga", ".flac", ".wav",
    ".wma", ".alac", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif",
    ".srt", ".vtt", ".ass", ".ssa", ".lrc", ".pdf", ".txt", ".epub", ".fb2", ".djvu",
    ".zip", ".7z", ".rar", ".tar", ".gz",
})
