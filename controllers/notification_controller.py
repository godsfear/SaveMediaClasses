"""
NotificationController — системные уведомления о финале загрузки.

Ответственность (только решение, без доставки):
  - По DownloadCompletedEvent показать «завершено/ошибка», НО только когда окно
    свёрнуто или не в фокусе (на виду пользователь и так видит карточку).
  - Текст: имя загрузки из БД (meta.title) с фолбэком на URL, перевод из Locale.
Доставка по платформам — Notifier (managers/notifiers.py), внедряется снаружи.
Трей во Flet 0.85 невозможен (нет tray-API) — уведомления его и заменяют.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app_logging import get_logger
from config import download_display_name
from events import DownloadCompletedEvent, EventBus, WindowStateEvent
from i18n import Locale
from managers.notifiers import APP_TITLE, Notifier

if TYPE_CHECKING:
    from managers.download_repository import DownloadRepository
    from state import AppState


class NotificationController:

    def __init__(self, bus: EventBus, state: "AppState",
                 db: "DownloadRepository", notifier: Notifier) -> None:
        self._state    = state
        self._db       = db
        self._notifier = notifier
        self._log      = get_logger("app")
        # Видимость окна отслеживается по WindowStateEvent (его шлёт
        # WindowController из window.on_event). Свойства window.focused/
        # minimized НЕ годятся: Flet не обновляет их с Flutter-стороны —
        # они вечно показывают начальные True/False, и тосты глушились бы всегда.
        # None = состояние ещё неизвестно → уведомляем (лучше лишний тост,
        # чем молча неработающая функция).
        self._in_view: bool | None = None
        bus.on(WindowStateEvent,       self._on_window_state)
        bus.on(DownloadCompletedEvent, self._on_completed)

    # ── Обработка события ─────────────────────────────────────────────────────

    def _on_window_state(self, e: WindowStateEvent) -> None:
        self._in_view = e.in_view

    def _on_completed(self, e: DownloadCompletedEvent) -> None:
        if not self._state.notify_on_complete:
            return
        # Глушим уведомление только когда ДОСТОВЕРНО известно, что окно на виду.
        if self._in_view is True:
            self._log.debug("notification suppressed: window in view")
            return
        s    = Locale.load(self._state.language)
        name = self._download_name(e.task_id)
        text = (s.fmt("notify_done", name=name) if e.success
                else s.fmt("notify_failed", name=name))
        self._log.debug("showing notification: %s", text)
        try:
            self._notifier.show(text)
        except Exception:
            # Нет notify-send / PowerShell недоступен — уведомление не критично.
            self._log.debug("System notification failed", exc_info=True)

    def _download_name(self, task_id: str) -> str:
        try:
            rec = self._db.get(task_id)
            if rec is not None:
                meta = rec.meta or {}
                return (meta.get("title") or meta.get("fulltitle")
                        or download_display_name(rec.url) or rec.url)
        except Exception:
            self._log.debug("Failed to resolve download name for toast", exc_info=True)
        return APP_TITLE
