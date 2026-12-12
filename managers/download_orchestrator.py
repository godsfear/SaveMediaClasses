"""
managers/download_orchestrator.py — оркестрация запуска загрузок.

Решения уровня приложения, ранее жившие в MainScreen:
  • выбор провайдера для ссылки (auto → ProviderRegistry.resolve_for_url);
  • проверки перед запуском: валидность URL, свободные слоты, дубль активной
    загрузки, повтор уже скачанного (по истории);
  • сборка снимка параметров и постановка задачи в DownloadManager;
  • сопутствующие записи: meta.title для провайдеров без метаданных, запуск
    получения превью, замена incomplete-записи при возобновлении из истории.

Не знает про виджеты. Исходы возвращает вызывающему (SubmitOutcome) — экран
переводит их в локализованные сообщения; о принятой задаче сообщает шиной
(DownloadAcceptedEvent) — карточку рисует подписанный MainScreen. Диалог
подтверждения повтора — UI-решение: оркестратор возвращает "duplicate" с
прежней записью, а после согласия пользователя экран зовёт start_anyway().
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable

from app_logging import get_logger
from events import (
    DownloadAcceptedEvent, DownloadParkedEvent, DownloadPausedEvent, ResumeDownloadEvent,
    StatusMessageEvent,
)
from i18n import Locale
from managers.snapshot import DownloadSnapshot

if TYPE_CHECKING:
    from events import EventBus
    from managers.download_manager import DownloadManager
    from managers.download_repository import DownloadRepository
    from managers.models import DownloadRecord
    from managers.providers import ProviderRegistry
    from managers.thumbnails import ThumbnailService
    from state import AppState


@dataclass(frozen=True)
class BatchOutcome:
    """Итог пакетного запуска. proxy_refused_tool — провайдер, которому
    отказали из-за прокси (непусто, если хотя бы одна ссылка не пошла по этой
    причине) — чтобы экран назвал настоящую причину, а не «неверный URL»."""
    started:  int
    leftover: list[str]
    proxy_refused_tool: str = ""


@dataclass(frozen=True)
class SubmitOutcome:
    """Исход постановки загрузки. status:
    "started" | "invalid" | "at_capacity" | "already_active" | "duplicate" | "no_exe"
    | "proxy_unsupported" | "content_missing" (раздача: файлов нет на диске).
    prev — запись истории для "duplicate" (экран показывает диалог подтверждения);
    tool — провайдер, которому ушла бы ссылка (для сообщения "no_exe")."""
    status:  str
    task_id: str | None = None
    prev:    Any = None
    tool:    str = ""


class DownloadOrchestrator:

    def __init__(self, bus: "EventBus", state: "AppState", dm: "DownloadManager",
                 db: "DownloadRepository | None", thumbs: "ThumbnailService",
                 task_runner: Callable[..., Any], providers: "ProviderRegistry") -> None:
        """task_runner — планировщик coroutine (в app.py: page.run_task);
        нужен для фонового получения превью."""
        self._providers   = providers
        self._bus         = bus
        self._state       = state
        self._dm          = dm
        self._db          = db
        self._thumbs      = thumbs
        self._task_runner = task_runner
        self._log         = get_logger("app")
        # Возобновление/повтор из истории обрабатывается здесь; навигация
        # (переключение на главный экран) остаётся за подпиской в app.py.
        bus.on(ResumeDownloadEvent, self._on_resume_download)
        bus.on(DownloadPausedEvent, self._on_paused)
        # Номер последней паузы задачи: таймер прежней паузы (задачу успели
        # возобновить и снова поставить на паузу) её не трогает.
        self._pause_gen: dict[str, int] = {}

    # ── Выбор провайдера и имени ──────────────────────────────────────────────

    @property
    def tools(self) -> tuple[str, ...]:
        """Ключи провайдеров — варианты выбора загрузчика (кроме "auto")."""
        return self._providers.keys

    def resolve_tool(self, url: str, selected: str) -> str:
        """Конкретный провайдер для ссылки: "auto" решает реестр, иначе — выбор."""
        return self._providers.resolve_for_url(url) if selected == "auto" else selected

    def is_valid_url(self, url: str, selected: str) -> bool:
        """Валидна ли ссылка для провайдера, который её получит."""
        return self._providers.get(self.resolve_tool(url, selected)).is_valid_url(url)

    def _snapshot(self, url: str, tool: str) -> DownloadSnapshot:
        return DownloadSnapshot.from_state(self._state, url, self._providers.get(tool).Options)

    def describe(self, rec: "DownloadRecord") -> DownloadSnapshot:
        """Снимок записи истории (params любого формата) — для тегов и папки."""
        return DownloadSnapshot.from_params(rec.url, rec.params,
                                            self._providers.get(rec.source).Options)

    def supports_metadata(self, tool: str) -> bool:
        return self._providers.get(tool).SUPPORTS_METADATA

    # ── Постановка загрузок ───────────────────────────────────────────────────

    def submit(self, url: str, selected: str) -> SubmitOutcome:
        """Одна ссылка: полный набор проверок, включая повтор по истории
        (по URL/контент-хешу, без учёта source)."""
        tool = self.resolve_tool(url, selected)
        if not self._providers.get(tool).is_valid_url(url):
            return SubmitOutcome("invalid")
        if self._dm.at_capacity:
            return SubmitOutcome("at_capacity")
        if self._dm.is_active_url(url):
            return SubmitOutcome("already_active")
        prev = (self._db.find_completed(url, self._providers.get(tool).content_key(url))
                if self._db is not None else None)
        if prev is not None:
            return SubmitOutcome("duplicate", prev=prev)
        return self._start(url, tool)

    def start_anyway(self, url: str, selected: str) -> SubmitOutcome:
        """Запуск после подтверждения повтора — проверка истории пропускается."""
        return self._start(url, self.resolve_tool(url, selected))

    def submit_batch(self, urls: list[str], selected: str) -> BatchOutcome:
        """Пачка ссылок: запускаем валидные, остальные возвращаем как leftover.
        Проверку повтора по истории в пакете не делаем — N подтверждений подряд
        хуже, чем повторная загрузка."""
        started, leftover, proxy_refused = 0, [], ""
        for url in urls:
            tool = self.resolve_tool(url, selected)
            provider = self._providers.get(tool)
            if (self._dm.at_capacity
                    or not provider.is_valid_url(url)
                    or self._dm.is_active_url(url)):
                leftover.append(url)
                continue
            snapshot = self._snapshot(url, tool)
            if not provider.supports_proxy(snapshot.proxy_url):
                leftover.append(url)
                proxy_refused = tool
                continue
            if self.launch(snapshot, tool, provider.display_name(url)) is None:
                leftover.append(url)
                continue
            started += 1
        return BatchOutcome(started, leftover, proxy_refused)

    def _start(self, url: str, tool: str) -> SubmitOutcome:
        provider = self._providers.get(tool)
        snapshot = self._snapshot(url, tool)
        if not provider.supports_proxy(snapshot.proxy_url):
            # Отказ, а не загрузка напрямую: пользователь включил прокси.
            return SubmitOutcome("proxy_unsupported", tool=tool)
        task_id = self.launch(snapshot, tool, provider.display_name(url))
        if task_id is None:
            return SubmitOutcome("no_exe", tool=tool)
        return SubmitOutcome("started", task_id=task_id, tool=tool)

    def launch(self, snapshot: DownloadSnapshot, tool: str, title: str) -> str | None:
        """Запустить загрузку по готовому снимку: задача в менеджер + событие для
        UI. Общий путь для нового скачивания и возобновления из истории.
        None — исполняемый файл провайдера не найден."""
        provider = self._providers.get(tool)
        task_id = self._dm.add(snapshot, provider_key=tool)
        if task_id is None:
            return None
        # Провайдер без метаданных (aria2c) — имя в историю как meta.title.
        if not provider.SUPPORTS_METADATA and self._db is not None:
            self._db.save_meta(task_id, {"title": title})
        self._bus.emit(DownloadAcceptedEvent(
            task_id=task_id, title=title, source=tool,
            pausable=provider.SUPPORTS_PAUSE,
        ))
        # Превью качает сервис; готовая картинка придёт ThumbnailReadyEvent.
        if provider.SUPPORTS_METADATA:
            self._task_runner(self._thumbs.fetch, task_id, snapshot, tool)
        return task_id

    # ── Возобновление из истории ──────────────────────────────────────────────

    def _on_resume_download(self, e: ResumeDownloadEvent) -> None:
        """Возобновление/повтор из истории. Если задача ещё жива в этой сессии
        НА ПАУЗЕ — просто снять с паузы (вид карточки обновит DownloadResumedEvent);
        иначе реконструировать снимок и запустить заново (докачка идёт через
        детерминированную .part)."""
        if self._dm.is_paused(e.task_id):
            self._dm.resume(e.task_id)
            return
        # Та же проверка, что в submit: два процесса на одну ссылку делят .part.
        if self._dm.is_active_url(e.url):
            self._log.info("Resume skipped, URL is already downloading: %s", e.url)
            self._report("err_already_active")
            return
        tool = e.source if e.source in self._providers else self._providers.default
        provider = self._providers.get(tool)
        try:
            # Прокси и «живые» опции (cookies) — из текущих настроек: после сбоя
            # их могли поправить; формат, путь и шаблоны — из исходного снимка.
            snapshot = DownloadSnapshot.from_params(
                e.url, e.params, provider.Options).with_live(self._state)
        except Exception:
            self._log.warning("Failed to rebuild snapshot for resume: %s", e.url, exc_info=True)
            snapshot = self._snapshot(e.url, tool)
        if not provider.supports_proxy(snapshot.proxy_url):
            # Запись остаётся «незавершённой»: после смены прокси её можно
            # возобновить (докачка из той же .part).
            self._log.warning("Resume refused, %s cannot use proxy %s", tool, snapshot.proxy_url)
            self._report_proxy_refusal(tool)
            return
        if self.launch(snapshot, tool, e.title or provider.display_name(e.url)) is None:
            # exe не найден — прежняя запись остаётся в истории.
            self._log.warning("Resume failed, %s executable not found: %s", tool, e.url)
            self._report("status_tool_missing", tool=tool)
            return
        # Старую запись заменила новая (новый task_id) — не плодим дубли.
        if self._db is not None:
            self._db.delete(e.task_id)

    # ── Управление идущими задачами (фасад менеджера для экранов) ─────────────

    @property
    def at_capacity(self) -> bool:
        return self._dm.at_capacity

    @property
    def max_parallel(self) -> int:
        return self._dm.max_parallel

    def cancel(self, task_id: str) -> None:
        self._dm.cancel(task_id)

    def is_paused(self, task_id: str) -> bool:
        return self._dm.is_paused(task_id)

    def toggle_pause(self, task_id: str) -> None:
        """Пауза ↔ продолжение; вид карточки обновят Paused/ResumedEvent."""
        if self._dm.is_paused(task_id):
            self._dm.resume(task_id)
        else:
            self._dm.pause(task_id)

    def _on_paused(self, e: DownloadPausedEvent) -> None:
        gen = self._pause_gen[e.task_id] = self._pause_gen.get(e.task_id, 0) + 1
        self._task_runner(self._park_if_still_paused, e.task_id, gen)

    async def _park_if_still_paused(self, task_id: str, gen: int) -> None:
        """Задача, простоявшая на паузе card_fade секунд, уходит из активных в
        историю (как завершённая карточка): слот и экран не заняты «вечной» паузой."""
        await asyncio.sleep(self._state.timeouts.card_fade)
        if self._pause_gen.get(task_id) != gen:     # с тех пор была новая пауза
            return
        self._pause_gen.pop(task_id, None)
        # Не возобновили за это время и процесс вышел — карточка уходит в историю.
        if self._dm.is_paused(task_id) and self._dm.drop(task_id):
            self._bus.emit(DownloadParkedEvent(task_id))

    def has_running_processes(self) -> bool:
        """Живые загрузки или раздачи — перезапуск и замена бинарников подождут."""
        return self._dm.has_running_processes()

    # ── Раздача ───────────────────────────────────────────────────────────────

    def seed(self, rec: "DownloadRecord") -> SubmitOutcome:
        """Запустить раздачу скачанного торрента фоном с тем же task_id (запись
        перейдёт в 'seeding'). Снимок — из params, но прокси/cookies текущие
        (как у повтора); контент ищется там, где он реально лежит (при конфликте
        имён — «name (N)»), а не в исходной папке загрузки."""
        # Раздаёт тот, кто умеет (запись могла прийти от неизвестного/другого
        # провайдера): загрузчик без раздачи просто скачал бы ссылку заново.
        tool = next((k for k in (rec.source, *self._providers.keys)
                     if k in self._providers and self._providers.get(k).SUPPORTS_SEED), "")
        if not tool:
            return SubmitOutcome("no_seeder")
        # Двойной «Раздать»: второй процесс с тем же task_id заменил бы первый в
        # менеджере — тот раздавал бы без кнопки «стоп» до выхода.
        if self._dm.is_active(rec.task_id):
            return SubmitOutcome("already_active", task_id=rec.task_id, tool=tool)
        # Контента нет на диске (удалён, перемещён): с проверкой целостности
        # aria2c молча скачал бы торрент заново целиком — без карточки и слота.
        if not rec.file_path or not os.path.exists(rec.file_path):
            return SubmitOutcome("content_missing", tool=tool)
        provider = self._providers.get(tool)
        snapshot = DownloadSnapshot.from_params(
            rec.url, rec.params, provider.Options).with_live(self._state)
        snapshot = replace(snapshot, seed=True, download_path=provider.seed_dir(
            snapshot.download_path, rec.file_path))
        if not provider.supports_proxy(snapshot.proxy_url):
            return SubmitOutcome("proxy_unsupported", tool=tool)
        if self._dm.add(snapshot, provider_key=tool, task_id=rec.task_id) is None:
            return SubmitOutcome("no_exe", tool=tool)
        return SubmitOutcome("started", task_id=rec.task_id, tool=tool)

    def stop_seed(self, task_id: str) -> None:
        """Остановить раздачу (запись вернётся в 'completed')."""
        self._dm.cancel(task_id)

    def _report_proxy_refusal(self, tool: str) -> None:
        self._report("err_proxy_unsupported", "error", tool=tool)

    def _report(self, key: str, severity: str = "warning", **params) -> None:
        """Отказ повтора из истории — строкой статуса: пользователь попадает на
        главный экран и должен видеть, почему загрузки нет."""
        s = Locale.load(self._state.language)
        self._bus.emit(StatusMessageEvent(s.fmt(key, **params), severity))

    # ── Обслуживание ──────────────────────────────────────────────────────────

    def clean_temp(self) -> tuple[int, int]:
        """Удалить брошенные временные папки всех провайдеров, кроме активных
        загрузок. Возвращает (удалено папок, освобождено байт)."""
        exclude = self._dm.active_temp_dirs()
        removed = freed = 0
        for key in self._providers.keys:
            cls = self._providers.get(key)
            r, f = cls.clean_temp(self._state.download_path, exclude,
                                  cls.Options.from_state(self._state))
            removed, freed = removed + r, freed + f
        return removed, freed
