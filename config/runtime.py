"""
config/runtime.py — персистируемые настройки окружения: геометрия окна
и сетевые таймауты.
"""

from dataclasses import dataclass
from typing import Any, Dict

from config.constants import (
    CARD_LINGER_SECONDS, THUMBNAIL_SOCK_TIMEOUT, THUMBNAIL_TIMEOUT,
)
from config.utils import safe_int


@dataclass
class WindowConfig:
    """Сохранённая геометрия окна. Чистые данные: где мониторы — знает
    WindowController (ОС), сюда приходит лишь прямоугольник для clamped_to.

    placement — нормальный прямоугольник окна (left, top, right, bottom) из
    Win32 GetWindowPlacement в физических пикселях: верен и у свёрнутого или
    развёрнутого окна, а SetWindowPlacement сам возвращает его на видимый
    монитор. width/height/left/top — логическая геометрия Flet: для запуска
    из исходников и конфигов до появления placement."""
    width:  int = 600
    height: int = 650
    left:   int = 100
    top:    int = 100
    maximized: bool = False
    placement: tuple[int, int, int, int] | None = None

    def to_dict(self) -> Dict[str, Any]:
        return {"width": self.width, "height": self.height,
                "left": self.left,  "top":    self.top,
                "maximized": self.maximized,
                "placement": list(self.placement) if self.placement else None}

    @staticmethod
    def _rect(raw: Any) -> "tuple[int, int, int, int] | None":
        if not isinstance(raw, (list, tuple)) or len(raw) != 4:
            return None
        try:
            left, top, right, bottom = (int(v) for v in raw)
        except (TypeError, ValueError):
            return None
        return (left, top, right, bottom) if right > left and bottom > top else None

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "WindowConfig":
        defaults = WindowConfig()
        d = d if isinstance(d, dict) else {}   # null/список в config.json не роняет старт
        width  = safe_int(d.get("width"),  defaults.width)
        height = safe_int(d.get("height"), defaults.height)
        return WindowConfig(
            width  = width  if width  > 0 else defaults.width,
            height = height if height > 0 else defaults.height,
            # Координаты бывают отрицательными: монитор слева/сверху от основного.
            left   = safe_int(d.get("left"), defaults.left),
            top    = safe_int(d.get("top"),  defaults.top),
            maximized = d.get("maximized") is True,
            placement = WindowConfig._rect(d.get("placement")),
        )

    def clamped_to(self, area: tuple[int, int, int, int]) -> "WindowConfig":
        """Вписать окно в прямоугольник (x, y, ширина, высота) — рабочую
        область монитора: размер не больше области, окно целиком внутри."""
        x, y, w, h = area
        width, height = min(self.width, w), min(self.height, h)
        return WindowConfig(
            width  = width,
            height = height,
            left   = min(max(self.left, x), x + w - width),
            top    = min(max(self.top, y), y + h - height),
        )


@dataclass
class TimeoutsConfig:
    """Сетевые таймауты (секунды), персистятся в config.json — раньше были
    захардкожены в коде (tools_manager, providers)."""
    connect:           float = 5.0    # connect httpx при проверке версий инструментов
    read:              float = 8.0    # read при проверке версий (он же общий лимит запроса)
    version_probe:     float = 5.0    # локальный вызов настроенной version_probe
    tool_download:     float = 30.0   # общий таймаут скачивания инструментов
    thumbnail_connect: float = THUMBNAIL_SOCK_TIMEOUT   # connect при загрузке превью
    thumbnail_read:    float = THUMBNAIL_TIMEOUT        # read при загрузке превью
    thumbnail_meta:    float = 20.0   # таймаут yt-dlp --dump-single-json (метаданные превью)
    card_fade:         float = CARD_LINGER_SECONDS      # задержка карточки до удаления (0 = сразу)

    def to_dict(self) -> Dict[str, float]:
        return {
            "connect":           self.connect,
            "read":              self.read,
            "version_probe":     self.version_probe,
            "tool_download":     self.tool_download,
            "thumbnail_connect": self.thumbnail_connect,
            "thumbnail_read":    self.thumbnail_read,
            "thumbnail_meta":    self.thumbnail_meta,
            "card_fade":         self.card_fade,
        }

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "TimeoutsConfig":
        r = TimeoutsConfig()
        d = d if isinstance(d, dict) else {}
        def _f(key: str, default: float, allow_zero: bool = False) -> float:
            try:
                v = float(d.get(key))
                return v if (v >= 0 if allow_zero else v > 0) else default
            except (TypeError, ValueError):
                return default
        return TimeoutsConfig(
            connect           = _f("connect",           r.connect),
            read              = _f("read",              r.read),
            version_probe     = _f("version_probe",     r.version_probe),
            tool_download     = _f("tool_download",     r.tool_download),
            thumbnail_connect = _f("thumbnail_connect", r.thumbnail_connect),
            thumbnail_read    = _f("thumbnail_read",    r.thumbnail_read),
            thumbnail_meta    = _f("thumbnail_meta",    r.thumbnail_meta),
            card_fade         = _f("card_fade",         r.card_fade, allow_zero=True),
        )
