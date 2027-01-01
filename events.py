"""
events.py — типизированные события приложения + EventBus.

Правила:
  - Каждое событие — frozen dataclass (неизменяемо, безопасно передавать между слоями).
  - EventBus.emit() синхронный: все обработчики вызываются в том же asyncio-тике,
    откуда пришёл emit(). Это безопасно для Flet — page.update() можно вызывать
    прямо в обработчике.
  - Подписка через bus.on(EventType, handler) — возвращает функцию отписки.
  - Один EventBus на всё приложение, создаётся в Services.create и раздаётся
    через DI-контейнер (svc.bus).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, TYPE_CHECKING, Type, TypeVar

from app_logging import get_logger

if TYPE_CHECKING:
    from managers.snapshot import DownloadSnapshot

E = TypeVar("E")


# ── Загрузки ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class DownloadProgressEvent:
    task_id: str
    pct:     float
    detail:  "ProgressDetail"


@dataclass(frozen=True)
class ProgressDetail:
    """Части строки прогресса — карточка собирает их на языке интерфейса
    (R141): размеры как у инструмента («166MiB», «~10.00MiB»), скорость в
    секунду, оставшееся время в секундах. raw — строка инструмента, если
    разобрать не удалось."""
    done:  str = ""
    total: str = ""
    speed: str = ""
    eta:   int | None = None
    fragment: tuple[int, int] | None = None   # (готово, всего) у потоковых видео
    raw:   str = ""

@dataclass(frozen=True)
class DownloadPostprocessingEvent:
    task_id: str

@dataclass(frozen=True)
class DownloadCompletedEvent:
    task_id:      str
    success:      bool
    message:      str        # технический текст для БД (на английском)
    error_code:   int | None = None  # код возврата процесса (только при success=False)
    error_detail: str = ""           # текст ошибки ОС (только при сбое запуска)
    error_kind:   str = ""           # стабильный семантический код для локализации UI
    output_tail:  str = ""           # последние строки вывода процесса (только при сбое)
    file_path:    str = ""           # путь к скачанному файлу (только при success=True)

@dataclass(frozen=True)
class DownloadAcceptedEvent:
    """Загрузка принята в работу (провайдер найден, задача поставлена в менеджер).
    Источник — DownloadOrchestrator; MainScreen по нему рисует карточку.
    Отличие от DownloadStartedEvent: тот несёт снимок для записи в БД и
    эмитится менеджером уже внутри задачи, этот — факт принятия для UI."""
    task_id:  str
    title:    str
    source:   str
    pausable: bool = False

@dataclass(frozen=True)
class DownloadStartedEvent:
    """Эмитируется в момент старта загрузки — содержит полный снимок параметров.
    DownloadRepository использует его для записи в БД."""
    task_id:  str
    snapshot: "DownloadSnapshot"   # импорт под TYPE_CHECKING (модуль снимка лёгкий, но не тянем менеджеры в события)
    source:   str = "yt-dlp"
    content_key: str = ""          # ключ контента от провайдера (btih торрента) или ''

@dataclass(frozen=True)
class DownloadCancelledEvent:
    task_id: str

@dataclass(frozen=True)
class DownloadPausedEvent:
    """Загрузка поставлена на паузу — БД переводит запись в статус 'incomplete'."""
    task_id: str

@dataclass(frozen=True)
class DownloadParkedEvent:
    """Пауза затянулась: задача выгружена из активных и живёт в истории
    ('incomplete'), откуда её можно возобновить. Карточка уходит с экрана."""
    task_id: str

@dataclass(frozen=True)
class DownloadResumedEvent:
    """Загрузка снята с паузы и снова идёт — БД возвращает статус 'running'."""
    task_id: str

@dataclass(frozen=True)
class ResumeDownloadEvent:
    """Запрос из истории: возобновить незавершённую (или повторить неудачную)
    загрузку. Обрабатывает DownloadOrchestrator (реконструирует снимок и
    запускает), навигация переключает на главный экран. Несёт всё для
    реконструкции (params — снимок без url) + имя для карточки."""
    task_id: str
    url:     str
    source:  str
    params:  dict
    title:   str = ""

@dataclass(frozen=True)
class DownloadSeedingEvent:
    """Началась раздача торрента — БД переводит запись в статус 'seeding'."""
    task_id: str

@dataclass(frozen=True)
class SeedStoppedEvent:
    """Раздача закончилась: остановлена пользователем или упал процесс.
    Контент скачан и не меняется — запись снова 'completed', а путь к файлу и
    время завершения загрузки остаются прежними. Это НЕ завершение загрузки:
    уведомление «скачано» не показывается."""
    task_id: str
    error:   str = ""   # непусто — раздача упала (процесс/ОС), а не остановлена

@dataclass(frozen=True)
class ThumbnailReadyEvent:
    """Превью загрузки получено (ThumbnailService) — карточка может показать картинку."""
    task_id: str
    data:    bytes

@dataclass(frozen=True)
class ClipboardUrlEvent:
    """В буфере обмена появились ссылки на загрузку (слежение включено).
    MainScreen добавляет их строками в поле URL."""
    urls: tuple


# ── Внешние инструменты ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class ToolsCheckedEvent:
    """Эмитируется после завершения проверки версий. unchecked — инструменты,
    чью удалённую версию узнать не удалось (нет сети, лимит GitHub API):
    тогда время проверки не сдвигается."""
    needs_update: bool
    unchecked: tuple[str, ...] = ()
    proxy_failed: bool = False      # не удалось из-за неотвечающего прокси

@dataclass(frozen=True)
class StatusMessageEvent:
    """Сообщение для строки статуса окна (видна на всех экранах): статус
    инструментов, отказ загрузки или раздачи, итог обновления и т.п. Несёт
    ключ и параметры (Msg), а не готовый текст: перевод — при отрисовке, и
    смена языка переводит уже показанное. Цвет — из severity и токенов темы."""
    msg: "Msg"


@dataclass(frozen=True)
class ToolsRestoredEvent:
    """Эмитируется при старте если проверка была недавно.
    Восстанавливает виджеты из сохранённого state без обращения к сети."""
    needs_update:     bool
    versions:         dict   # Dict[str, VersionState], ключ — имя бинарника
    mins_until_check: int


# ── Детальные события инструментов (для SettingsScreen) ───────────────────────

@dataclass(frozen=True)
class Msg:
    """Сообщение для UI без перевода: ключ Strings + параметры + серьёзность.
    Параметры могут быть VersionError (переводится как статус) или вложенным
    Msg — экран переводит их при каждой отрисовке, поэтому смена языка
    перерисовывает и уже показанные сообщения."""
    key:      str
    params:   tuple[tuple[str, Any], ...] = ()
    severity: str = "info"   # "ok" | "warning" | "error" | "info"

    @staticmethod
    def of(key: str, severity: str = "info", **params: Any) -> "Msg":
        return Msg(key, tuple(params.items()), severity)


@dataclass(frozen=True)
class ToolRow:
    """Строка инструмента в панели: текст и токен цвета темы."""
    msg:   Msg
    token: str = "text_muted_color"


@dataclass(frozen=True)
class ToolsPanelState:
    """UI-модель панели инструментов — единственный источник её отображения.
    mode: "check" | "update" (кнопка доступна) | "checking" | "updating" (занята)."""
    mode:     str = "check"
    message:  Msg = Msg("status_waiting")
    progress: float | None = None
    progress_visible: bool = False
    rows:     tuple[tuple[str, ToolRow], ...] = ()

    @property
    def busy(self) -> bool:
        return self.mode in ("checking", "updating")

    def row(self, binary: str) -> ToolRow | None:
        return dict(self.rows).get(binary)


@dataclass(frozen=True)
class ToolsPanelStateEvent:
    """Новое состояние панели инструментов — экран перерисовывает её целиком."""
    state: ToolsPanelState


# ── Жизненный цикл приложения / настройки ────────────────────────────────────
# Заменяют ранее внедрявшиеся колбэки (set_on_*, on_save, on_close).
# Источник лишь сообщает о намерении; оркестрация — в обработчиках app.py.

@dataclass(frozen=True)
class SettingsChangedEvent:
    """Что-то в состоянии изменилось и должно быть сохранено на диск.
    Эмитируется при смене настроек, выборе папки, переключении прокси, изменении окна."""
    pass

@dataclass(frozen=True)
class ThemeChangedEvent:
    """Изменён цвет темы — нужно переприменить тему ко всем экранам."""
    pass

@dataclass(frozen=True)
class LanguageChangedEvent:
    """Сменён язык — нужно перестроить все текстовые метки UI."""
    pass

@dataclass(frozen=True)
class DownloadPathChangedEvent:
    """Сменилась папка загрузки (выбор в диалоге). MainScreen перевыводит свою
    метку из state — без прямого доступа контроллера к виджетам экрана."""
    pass

@dataclass(frozen=True)
class ToolsActionRequestedEvent:
    """Пользователь нажал кнопку Check/Update в настройках. Экран лишь сообщает
    о намерении; маршрутизацию (check или update) выполняет ToolsController."""
    pass

@dataclass(frozen=True)
class CookiesChangedEvent:
    """Изменён выбор браузера для cookies (в настройках).
    MainScreen перевыводит состояние своего переключателя из state — без
    прямого доступа одного экрана к виджетам другого."""
    pass

@dataclass(frozen=True)
class WindowStateEvent:
    """Окно стало видимым (фокус/разворачивание) или ушло с глаз (свёрнуто/
    потеряло фокус). Источник — WindowController (он владеет window.on_event);
    потребитель — уведомления: тост не нужен, когда окно и так перед глазами.
    Flet 0.86 синхронизирует window.focused/minimized/maximized с Flutter
    только на событиях окна (не на resize/move), поэтому моментом смены
    видимости служит само событие."""
    in_view: bool

@dataclass(frozen=True)
class AppClosingEvent:
    """Окно закрывается — подписчикам пора освободить ресурсы (dispose)."""
    pass


# ── Шина ──────────────────────────────────────────────────────────────────────

class EventBus:
    """
    Минималистичная синхронная шина событий.

    Использование:
        bus = EventBus()

        # Подписка
        unsub = bus.on(DownloadProgressEvent, handler)

        # Отписка
        unsub()

        # Публикация
        bus.emit(DownloadProgressEvent(task_id=..., pct=0.5, detail=ProgressDetail(...)))
    """

    def __init__(self) -> None:
        self._handlers: Dict[type, List[Callable]] = {}
        self._log = get_logger("app")

    def on(self, event_type: Type[E], handler: Callable[[E], None]) -> Callable:
        """Подписаться на событие. Возвращает функцию отписки; повторный вызов
        ничего не делает (иначе снял бы другую подписку того же обработчика)."""
        self._handlers.setdefault(event_type, []).append(handler)
        done = False

        def unsubscribe():
            nonlocal done
            if done:
                return
            done = True
            try:
                self._handlers[event_type].remove(handler)
            except (KeyError, ValueError):
                self._log.exception("Unsubscribe failed")
        return unsubscribe

    def emit(self, event: object) -> None:
        """Синхронно вызвать всех подписчиков данного типа события."""
        for handler in list(self._handlers.get(type(event), [])):
            try:
                handler(event)
            except Exception:
                # Один упавший обработчик не должен ломать остальных
                self._log.exception("Event handler failed for %s", type(event).__name__)
