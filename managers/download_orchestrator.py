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
    DownloadAcceptedEvent, DownloadParkedEvent, DownloadPausedEvent, Msg, ResumeDownloadEvent,
    StatusMessageEvent,
)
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
    """Итог пакетного запуска. refusal — самая важная причина среди непринятых
    ссылок (см. _REFUSAL_PRIORITY): экран называет её, а не «неверную ссылку»."""
    started:  int
    leftover: list[str]
    refusal:  "SubmitOutcome | None" = None
    # Среди запущенных — торрент через HTTP-прокси: пиры видят настоящий IP (R127).
    proxy_trackers_only: bool = False


# Какую причину назвать, если в пакете не пошла ни одна ссылка: та, что
# пользователь исправит первой (поставить инструмент важнее, чем ждать слот).
_REFUSAL_PRIORITY = ("app_installing", "cleaning_temp", "no_exe", "proxy_unsupported",
                     "at_capacity", "already_active", "invalid")


@dataclass(frozen=True)
class SubmitOutcome:
    """Исход постановки загрузки. status:
    "started" | "invalid" | "at_capacity" | "already_active" | "duplicate" | "no_exe"
    | "proxy_unsupported" | "content_missing" (раздача: файлов нет на диске)
    | "no_seeder" | "app_installing" (ставится обновление SaveMedia)
    | "cleaning_temp" (идёт очистка временных папок) | "record_gone" (запись
    удалили, пока шла проверка перед раздачей — без сообщения).
    prev — запись истории для "duplicate" (экран показывает диалог подтверждения);
    tool — провайдер, которому ушла бы ссылка (для сообщения "no_exe")."""
    status:  str
    task_id: str | None = None
    prev:    Any = None
    tool:    str = ""
    limit:   int = 0          # лимит параллельных (для "at_capacity")
    # "started": торрент через HTTP-прокси — прокси только для трекеров (R127).
    proxy_trackers_only: bool = False
    # "proxy_unsupported" для торрента: совет «укажите HTTP-прокси» неверен.
    torrent: bool = False

    def msg(self) -> Msg | None:
        """Сообщение пользователю об отказе — один перевод исходов на всё
        приложение (главный экран, пакет, повтор, раздача). None — сообщать
        нечего (запущено; повтор — диалог экрана)."""
        if self.status == "started":
            return Msg.of("proxy_trackers_only", "warning") if self.proxy_trackers_only else None
        texts = {
            "invalid":           Msg.of("err_url_invalid", "error"),
            "at_capacity":       Msg.of("err_max_parallel", "warning", n=self.limit),
            "already_active":    Msg.of("err_already_active", "warning"),
            "no_exe":            Msg.of("status_tool_missing", "warning",
                                        tool=self.tool or "yt-dlp"),
            "proxy_unsupported": Msg.of("err_proxy_unsupported_torrent" if self.torrent
                                        else "err_proxy_unsupported", "error", tool=self.tool),
            "content_missing":   Msg.of("seed_content_missing", "warning"),
            "content_changed":   Msg.of("seed_content_changed", "warning"),
            "seed_unchecked":    Msg.of("seed_unchecked", "warning"),
            "no_seeder":         Msg.of("seed_no_seeder", "warning"),
            "app_installing":    Msg.of("err_app_installing", "warning"),
            "cleaning_temp":     Msg.of("err_cleaning_temp", "warning"),
        }
        return texts.get(self.status)


class DownloadOrchestrator:

    def __init__(self, bus: "EventBus", state: "AppState", dm: "DownloadManager",
                 db: "DownloadRepository | None", thumbs: "ThumbnailService",
                 task_runner: Callable[..., Any], providers: "ProviderRegistry",
                 installing: Callable[[], bool] = lambda: False) -> None:
        """task_runner — планировщик coroutine (в app.py: page.run_task);
        нужен для фонового получения превью."""
        self._providers   = providers
        # Запускается установщик SaveMedia — приложение вот-вот закроется:
        # новые загрузки оборвались бы.
        self._installing  = installing
        # Идёт очистка временных папок (в потоке): новая загрузка могла бы
        # лечь в папку, которую очистка уже собралась удалить.
        self._cleaning    = False
        # Записи, чей контент сейчас проверяется перед раздачей (двойной клик).
        self._seed_checks: set[str] = set()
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
        if blocked := self._blocked():
            return SubmitOutcome(blocked)
        if not self._providers.get(tool).is_valid_url(url):
            return SubmitOutcome("invalid")
        if self._dm.at_capacity:
            return SubmitOutcome("at_capacity", limit=self._dm.max_parallel)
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
        started, leftover, refusals, trackers_only = 0, [], [], False
        for url in urls:
            tool = self.resolve_tool(url, selected)
            provider = self._providers.get(tool)
            refusal = None
            if blocked := self._blocked():
                refusal = SubmitOutcome(blocked)
            elif not provider.is_valid_url(url):
                refusal = SubmitOutcome("invalid")
            elif self._dm.at_capacity:
                refusal = SubmitOutcome("at_capacity", limit=self._dm.max_parallel)
            elif self._dm.is_active_url(url):
                refusal = SubmitOutcome("already_active")
            else:
                snapshot = self._snapshot(url, tool)
                if not provider.supports_proxy(snapshot.proxy_url):
                    refusal = SubmitOutcome("proxy_unsupported", tool=tool,
                                            torrent=provider.is_torrent(url))
                elif self.launch(snapshot, tool, provider.display_name(url)) is None:
                    refusal = SubmitOutcome("no_exe", tool=tool)
                else:
                    trackers_only |= provider.proxy_trackers_only(snapshot)
            if refusal is None:
                started += 1
            else:
                leftover.append(url)
                refusals.append(refusal)
        refusals.sort(key=lambda o: _REFUSAL_PRIORITY.index(o.status))
        return BatchOutcome(started, leftover, refusals[0] if refusals else None,
                            proxy_trackers_only=trackers_only)

    def _blocked(self) -> str | None:
        """Новые загрузки сейчас нельзя: установщик закроет приложение или идёт
        очистка временных папок."""
        if self._installing():
            return "app_installing"
        if self._cleaning:
            return "cleaning_temp"
        return None

    def _start(self, url: str, tool: str) -> SubmitOutcome:
        # start_anyway (после диалога повтора) идёт сюда, минуя submit: пока
        # был открыт диалог, ссылку могли запустить (второй диалог) или слоты
        # занять — две загрузки на одну .part недопустимы.
        if blocked := self._blocked():
            return SubmitOutcome(blocked)
        if self._dm.at_capacity:
            return SubmitOutcome("at_capacity", limit=self._dm.max_parallel)
        if self._dm.is_active_url(url):
            return SubmitOutcome("already_active")
        provider = self._providers.get(tool)
        snapshot = self._snapshot(url, tool)
        if not provider.supports_proxy(snapshot.proxy_url):
            # Отказ, а не загрузка напрямую: пользователь включил прокси.
            return SubmitOutcome("proxy_unsupported", tool=tool, torrent=provider.is_torrent(url))
        task_id = self.launch(snapshot, tool, provider.display_name(url))
        if task_id is None:
            return SubmitOutcome("no_exe", tool=tool)
        return SubmitOutcome("started", task_id=task_id, tool=tool,
                             proxy_trackers_only=provider.proxy_trackers_only(snapshot))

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
        if blocked := self._blocked():
            self._report(SubmitOutcome(blocked))
            return
        if self._dm.is_paused(e.task_id):
            self._dm.resume(e.task_id)
            return
        # Та же проверка, что в submit: два процесса на одну ссылку делят .part.
        if self._dm.is_active_url(e.url):
            self._log.info("Resume skipped, URL is already downloading: %s", e.url)
            self._report(SubmitOutcome("already_active"))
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
            self._report(SubmitOutcome("proxy_unsupported", tool=tool,
                                       torrent=provider.is_torrent(e.url)))
            return
        if self.launch(snapshot, tool, e.title or provider.display_name(e.url)) is None:
            # exe не найден — прежняя запись остаётся в истории.
            self._log.warning("Resume failed, %s executable not found: %s", tool, e.url)
            self._report(SubmitOutcome("no_exe", tool=tool))
            return
        # Торрент через HTTP-прокси — предупредить (R127).
        self._report(SubmitOutcome("started", tool=tool,
                                   proxy_trackers_only=provider.proxy_trackers_only(snapshot)))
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

    _PARK_RETRY_SECONDS = 0.5

    async def _park_if_still_paused(self, task_id: str, gen: int) -> None:
        """Задача, простоявшая на паузе card_fade секунд, уходит из активных в
        историю (как завершённая карточка): слот и экран не заняты «вечной» паузой."""
        await asyncio.sleep(self._state.timeouts.card_fade)
        # Не возобновили за это время — карточка уходит в историю, как только
        # процесс паузы вышел (taskkill, антивирус: бывает не сразу).
        while self._pause_gen.get(task_id) == gen and self._dm.is_paused(task_id):
            if self._dm.drop(task_id):
                self._pause_gen.pop(task_id, None)
                self._bus.emit(DownloadParkedEvent(task_id))
                return
            await asyncio.sleep(self._PARK_RETRY_SECONDS)
        if self._pause_gen.get(task_id) == gen:     # возобновили или отменили
            self._pause_gen.pop(task_id, None)

    def has_running_processes(self) -> bool:
        """Живые загрузки или раздачи — перезапуск и замена бинарников подождут."""
        return self._dm.has_running_processes()

    # ── Раздача ───────────────────────────────────────────────────────────────

    async def seed(self, rec: "DownloadRecord") -> SubmitOutcome:
        """Запустить раздачу скачанного торрента фоном с тем же task_id (запись
        перейдёт в 'seeding'). Снимок — из params, но прокси/cookies текущие
        (как у повтора); контент ищется там, где он реально лежит (при конфликте
        имён — «name (N)»), а не в исходной папке загрузки. Перед стартом —
        проверка, что контент цел (провайдер, без записи): иначе раздача
        докачала бы недостающее и перезаписала бы изменённое."""
        # Раздаёт тот, кто умеет (запись могла прийти от неизвестного/другого
        # провайдера): загрузчик без раздачи просто скачал бы ссылку заново.
        if self._installing():
            return SubmitOutcome("app_installing")
        tool = next((k for k in (rec.source, *self._providers.keys)
                     if k in self._providers and self._providers.get(k).SUPPORTS_SEED), "")
        if not tool:
            return SubmitOutcome("no_seeder")
        # Двойной «Раздать»: второй процесс с тем же task_id заменил бы первый в
        # менеджере — тот раздавал бы без кнопки «стоп» до выхода.
        if self._dm.is_active(rec.task_id) or rec.task_id in self._seed_checks:
            return SubmitOutcome("already_active", task_id=rec.task_id, tool=tool)
        # Контента нет на диске (удалён, перемещён): с проверкой целостности
        # aria2c молча скачал бы торрент заново целиком — без карточки и слота.
        if not rec.file_path or not await asyncio.to_thread(os.path.exists, rec.file_path):
            return SubmitOutcome("content_missing", tool=tool)
        provider = self._providers.get(tool)
        snapshot = DownloadSnapshot.from_params(
            rec.url, rec.params, provider.Options).with_live(self._state)
        snapshot = replace(snapshot, seed=True, download_path=provider.seed_dir(
            snapshot.download_path, rec.file_path))
        if not provider.supports_proxy(snapshot.proxy_url):
            return SubmitOutcome("proxy_unsupported", tool=tool, torrent=provider.is_torrent(rec.url))
        if rec.task_id in self._seed_checks:      # двойной клик во время проверки
            return SubmitOutcome("already_active", task_id=rec.task_id, tool=tool)
        self._seed_checks.add(rec.task_id)
        self._bus.emit(StatusMessageEvent(Msg.of("seed_checking")))
        try:
            check = await self._providers.create(tool).check_seed_content(
                snapshot, rec.file_path, rec.content_hash)
        finally:
            self._seed_checks.discard(rec.task_id)
        if check.verdict == "changed":
            return SubmitOutcome("content_changed", tool=tool)
        if check.verdict == "unchecked":
            return SubmitOutcome("seed_unchecked", tool=tool)
        # Запись удалили, пока шла проверка: раздача вернула бы её в историю.
        if self._db.get(rec.task_id) is None:
            return SubmitOutcome("record_gone", tool=tool)
        # Раздача — с проверенного локального .torrent (magnet не ищет
        # метаданные заново); ссылка записи остаётся url снимка.
        snapshot = replace(snapshot, seed_torrent=check.torrent)
        # Пока шла проверка, могли начать установку обновления или раздачу.
        if self._installing():
            return SubmitOutcome("app_installing")
        if self._dm.is_active(rec.task_id):
            return SubmitOutcome("already_active", task_id=rec.task_id, tool=tool)
        if self._dm.add(snapshot, provider_key=tool, task_id=rec.task_id) is None:
            return SubmitOutcome("no_exe", tool=tool)
        return SubmitOutcome("started", task_id=rec.task_id, tool=tool,
                             proxy_trackers_only=provider.proxy_trackers_only(snapshot))

    def stop_seed(self, task_id: str) -> None:
        """Остановить раздачу (запись вернётся в 'completed')."""
        self._dm.cancel(task_id)

    def _report(self, outcome: SubmitOutcome) -> None:
        """Отказ повтора из истории — строкой статуса: пользователь попадает на
        главный экран и должен видеть, почему загрузки нет. Перевод — у экрана."""
        msg = outcome.msg()
        if msg is not None:
            self._bus.emit(StatusMessageEvent(msg))

    # ── Обслуживание ──────────────────────────────────────────────────────────

    async def clean_temp(self) -> tuple[int, int]:
        """Удалить брошенные временные папки всех провайдеров, кроме активных
        загрузок. Возвращает (удалено папок, освобождено байт).

        Список активных снимается здесь, в цикле событий (задачи добавляются и
        снимаются только в нём), а обход и удаление гигабайт — в потоке: окно
        и вывод идущих загрузок не замирают."""
        exclude = self._dm.active_temp_dirs()
        providers = [(cls, cls.Options.from_state(self._state))
                     for cls in (self._providers.get(key) for key in self._providers.keys)]
        self._cleaning = True
        try:
            return await asyncio.to_thread(self._clean_temp_files, exclude,
                                           self._state.download_path, providers)
        finally:
            self._cleaning = False

    @staticmethod
    def _clean_temp_files(exclude: set[str], download_path: str,
                          providers: list) -> tuple[int, int]:
        removed = freed = 0
        for cls, options in providers:
            r, f = cls.clean_temp(download_path, exclude, options)
            removed, freed = removed + r, freed + f
        return removed, freed
