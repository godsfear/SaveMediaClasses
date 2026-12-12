import logging
import logging.handlers
import os

from config.utils import redact_url


LOG_FORMAT = "%(asctime)s [%(levelname)s] [%(source)s] %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

APP_LOGGER = "savemedia"


class SourceFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "source"):
            # Записи сторонних библиотек (flet, asyncio, concurrent.futures…)
            # подписываем именем их логгера — иначе не понять, откуда ошибка.
            own = record.name == APP_LOGGER or record.name.startswith(APP_LOGGER + ".")
            record.source = "app" if own else record.name
        return True


# Запись лога длиннее — обрезается (огромный URL или вывод инструмента).
_MAX_RECORD = 64 * 1024


class LinePrefixFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Всё, что попадает в файл (сообщения и трассы), — без паролей в URL;
        # огромная запись обрезается ПОСЛЕ маскировки (разрез внутри адреса
        # оставил бы начало пароля).
        text = redact_url(super().format(record))
        if len(text) > _MAX_RECORD:
            text = f"{text[:_MAX_RECORD]} …[+{len(text) - _MAX_RECORD} chars]"
        lines = text.splitlines()
        if len(lines) <= 1:
            return text

        prefix = (
            f"{self.formatTime(record, self.datefmt)} "
            f"[{record.levelname}] [{getattr(record, 'source', 'app')}] "
        )
        return "\n".join([lines[0], *[prefix + line for line in lines[1:]]])


def configure_logging(log_path: str) -> logging.Handler:
    """Файловый лог процесса — вызывать один раз при старте (main.py), до Flet.

    Обработчик висит на КОРНЕВОМ логгере: в файл попадают и свои записи
    (savemedia.*, от INFO), и предупреждения/ошибки сторонних библиотек — в т. ч.
    исключения фоновых задач page.run_task, которые Flet пробрасывает через
    done-callback concurrent.futures. Повторный вызов заменяет только свой
    обработчик (чужие, например pytest caplog, не трогает)."""
    abs_path = os.path.abspath(log_path)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_savemedia", False):
            if getattr(handler, "baseFilename", None) == abs_path:
                return handler
            root.removeHandler(handler)
            handler.close()

    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    # Долгие загрузки и раздачи пишут в лог часами — ограничиваем размер.
    handler = logging.handlers.RotatingFileHandler(
        abs_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    handler._savemedia = True
    handler.addFilter(SourceFilter())
    handler.setFormatter(LinePrefixFormatter(LOG_FORMAT, LOG_DATE_FORMAT))
    root.addHandler(handler)
    root.setLevel(logging.WARNING)                     # сторонние библиотеки
    logging.getLogger(APP_LOGGER).setLevel(logging.INFO)  # своё
    return handler


def get_logger(source: str = "app") -> logging.LoggerAdapter:
    return logging.LoggerAdapter(logging.getLogger(APP_LOGGER), {"source": source})
