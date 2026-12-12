"""
ui_utils.py — мелкие UI-хелперы, общие для экранов.

Здесь живёт то, что раньше дублировалось в экранах и не принадлежит ни одному
из них: открытие пути системным способом и форматирование дат/длительностей
для карточек. Цветовые токены темы — в config (SEVERITY_TOKENS и др.), не здесь.
"""

from __future__ import annotations

import datetime
import os
import subprocess
import sys
from typing import Any, Callable, Optional

from app_logging import get_logger


def open_path(path: str, kind: str = "file") -> bool:
    """Открыть путь системным способом: папку — проводником, файл —
    ассоциированным приложением (плеер, редактор и т.п.). False — не открыт.

    Вид цели проверяется в момент клика — между отрисовкой кнопки и кликом
    на месте папки мог оказаться файл (с расширением .exe):
      "folder" — только папка;
      "file"   — файл из OPENABLE_EXTENSIONS или папка (многофайловый торрент);
      "log"    — журнал .log.
    Папка — с завершающим разделителем: для пути без расширения ShellExecute
    ищет рядом <имя>.exe/.cmd/.lnk и запускает их, даже если папка есть."""
    from config.constants import OPENABLE_EXTENSIONS
    try:
        path = os.path.normpath(path)
        ext = os.path.splitext(path)[1].lower()
        if os.path.isdir(path) and kind in ("folder", "file"):
            path = os.path.join(path, "")
        elif not os.path.isfile(path) or not (
                (kind == "file" and ext in OPENABLE_EXTENSIONS)
                or (kind == "log" and ext == ".log")):
            get_logger("app").warning("Not opening %s as %s", path, kind)
            return False
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        get_logger("app").exception("Failed to open path: %s", path)
        return False
    return True


def fmt_ts(ts: Optional[float], s) -> str:
    """Unix-время → короткая дата для карточек ('—' если времени нет).
    Месяцы — из перевода (s.date_months): %b давал английские на любом языке."""
    if not ts:
        return "—"
    try:
        dt = datetime.datetime.fromtimestamp(ts)
    except (OverflowError, OSError, ValueError):
        return "—"
    months = s.date_months.split()
    month = months[dt.month - 1] if len(months) == 12 else f"{dt.month:02d}"
    return f"{dt.day:02d} {month} {dt.year}  {dt:%H:%M}"


def fmt_duration(started: Optional[float], finished: Optional[float], s) -> str:
    """Длительность '  •  Xм Yс' между двумя метками ('' если неприменимо);
    единицы — из перевода (раньше «м/с» были на любом языке)."""
    if not started or not finished:
        return ""
    secs = int(finished - started)
    if secs < 1:
        return ""
    if secs < 60:
        return "  •  " + s.fmt("duration_sec", s=secs)
    return "  •  " + s.fmt("duration_min_sec", m=secs // 60, s=secs % 60)


class ProgressThrottle:
    """Пропускать обновление прогресса не чаще, чем на шаг (1% по умолчанию).

    Загрузки шлют прогресс на каждый чанк (16–64 КБ) — перерисовка страницы на
    каждый из них тормозит весь интерфейс. None (неопределённый прогресс) и
    достижение 100% проходят всегда; reset() — перед новой операцией."""

    def __init__(self, step: float = 0.01) -> None:
        self._step = step
        self._last: float | None = None

    def reset(self) -> None:
        self._last = None

    def should_emit(self, pct: float | None) -> bool:
        if pct is None or pct >= 1.0 or self._last is None or abs(pct - self._last) >= self._step:
            self._last = pct
            return True
        return False


def bind_field(control: Any, commit: Callable[[Any], None],
               on_commit: Callable[[], None], event: str = "on_change") -> None:
    """Правка поля сразу пишется в состояние: commit(значение), затем on_commit()
    (обычно SettingsChangedEvent — запись файла отложена ConfigPersister'ом).

    Виджет — не буфер правки: действие, прочитавшее state сразу после ввода
    (проверка инструментов, загрузка), видит уже введённое значение."""
    def handler(_e: Any) -> None:
        commit(control.value)
        on_commit()
    setattr(control, event, handler)
