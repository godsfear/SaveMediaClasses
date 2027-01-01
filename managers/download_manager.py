"""
DownloadManager — владеет очередью загрузок.

Не знает про yt-dlp, aria2c или любой другой конкретный инструмент.
Работает только через DownloadProvider и ProviderRegistry.
"""

import asyncio
import contextlib
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Optional, TYPE_CHECKING

from app_logging import get_logger
from config import (
    SEED_LOG_INTERVAL_SECONDS, DEFAULT_MAX_PARALLEL, MAX_PARALLEL_CEILING,
    ERROR_TAIL_LINES, redact_url,
)
from managers.snapshot import DownloadSnapshot
from events import (
    EventBus,
    SettingsChangedEvent,
    DownloadStartedEvent,
    DownloadProgressEvent,
    DownloadPostprocessingEvent,
    DownloadCompletedEvent,
    DownloadCancelledEvent,
    DownloadPausedEvent,
    DownloadResumedEvent,
    DownloadSeedingEvent,
    SeedStoppedEvent,
    AppClosingEvent,
)

if TYPE_CHECKING:
    from managers.providers import Attempt, DownloadProvider, ProviderRegistry

# (async_fn, *args) — в Flet: page.run_task
TaskRunner = Callable[..., Any]


# ── Внутреннее состояние одной задачи ────────────────────────────────────────

@dataclass
class DownloadTask:
    task_id:   str
    snapshot:  DownloadSnapshot
    provider:  "DownloadProvider"
    cancelled: bool  = False
    paused:    bool  = False   # на паузе: процесс убит, partial цел, задача ждёт resume
    seed:      bool  = False   # задача-раздача: завершение/стоп → запись снова 'completed'
    # Попытка дошла до процесса и ещё не вернулась из _run (взяла слот, прошла
    # проверки). Без живой попытки (ждёт слота, пауза после выхода) отмену
    # некому довести до конца — её финализирует сам cancel().
    live:      bool  = False
    # Номер актуальной попытки (растёт на resume и при закрытии приложения).
    # Попытка с устаревшим номером завершается молча — итог решает актуальная.
    attempt:   int   = 0
    _last_pct: float = -1.0   # последний эмитированный прогресс; -1 = ещё не было
    _last_readout_log: float = -1e9   # monotonic последней залогированной сводки (троттлинг)
    # Кольцевой буфер последних НЕ-прогрессных строк вывода — диагностика при сбое.
    _tail: deque = field(default_factory=lambda: deque(maxlen=ERROR_TAIL_LINES), repr=False)
    _handle:   Optional[asyncio.Task] = field(default=None, repr=False)
    # Попытки одной задачи строго последовательны: новая ждёт выхода прежней
    # (у них общие provider._proc и .part-папка).
    _lock:     asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


# ── Менеджер ──────────────────────────────────────────────────────────────────

class DownloadManager:

    def __init__(self,
                 providers: "ProviderRegistry",
                 bus: EventBus,
                 task_runner: TaskRunner,
                 max_parallel: Optional[Callable[[], int]] = None) -> None:
        """
        providers — реестр провайдеров (create(key) → новый экземпляр на загрузку).
        task_runner — планировщик async-задач (в app.py: page.run_task).
        max_parallel — поставщик текущего лимита одновременных загрузок
            (в Services: lambda: state.max_parallel). Читается динамически:
            смена настройки применяется без пересоздания менеджера.
        """
        self._providers          = providers
        self._task_runner        = task_runner
        self._bus                = bus
        self._log                = get_logger("app")

        # Слоты параллельности. Семафор не подходит: его ёмкость фиксируется
        # при создании, а лимит меняется в настройках на лету. Вместо него —
        # счётчик + Event: ожидающие перепроверяют условие при каждом сигнале.
        self._max_parallel_fn = max_parallel or (lambda: DEFAULT_MAX_PARALLEL)
        self._running   = 0                  # задач внутри _run (между acquire/release)
        self._slot_free = asyncio.Event()
        # Лимит могли увеличить — разбудить ожидающих перепроверить условие.
        self._bus.on(SettingsChangedEvent, lambda _e: self._slot_free.set())
        self._bus.on(AppClosingEvent, lambda _e: self.shutdown())

        self._active: Dict[str, DownloadTask] = {}

    def _make_provider(self, provider_key: Optional[str]) -> "DownloadProvider":
        """Создать провайдер по ключу; неизвестный/пустой ключ → провайдер по умолчанию."""
        return self._providers.create(provider_key)

    # ── Слоты параллельности ──────────────────────────────────────────────────

    @property
    def max_parallel(self) -> int:
        """Текущий лимит одновременных загрузок (кламп на случай мусора в конфиге)."""
        try:
            n = int(self._max_parallel_fn())
        except (TypeError, ValueError):
            n = DEFAULT_MAX_PARALLEL
        return max(1, min(MAX_PARALLEL_CEILING, n))

    async def _acquire_slot(self) -> None:
        """Дождаться свободного слота. Лимит перечитывается на каждой проверке."""
        while self._running >= self.max_parallel:
            self._slot_free.clear()
            await self._slot_free.wait()
        self._running += 1

    def _release_slot(self) -> None:
        self._running -= 1
        self._slot_free.set()

    @contextlib.asynccontextmanager
    async def _slot(self):
        """Слот как контекст-менеджер (бывший asyncio.Semaphore в _run)."""
        await self._acquire_slot()
        try:
            yield
        finally:
            self._release_slot()

    # ── Публичный API ─────────────────────────────────────────────────────────

    @property
    def active_count(self) -> int:
        """Загрузки в счёт лимита параллельности. Паузные не качаются, а раздачи
        бессрочны (seed-ratio 0) и слот не занимают — иначе пять раздач
        навсегда блокировали бы новые загрузки."""
        return sum(1 for t in self._active.values() if not t.paused and not t.seed)

    def has_running_processes(self) -> bool:
        """Есть живые задачи — качаются, ждут слота или раздают (aria2c держит
        файлы). Перезапуск/замена бинарников прервали бы их. Паузные — нет,
        если их процесс уже вышел (taskkill бывает не мгновенным)."""
        return any(not t.paused or t.live for t in self._active.values())

    @property
    def at_capacity(self) -> bool:
        return self.active_count >= self.max_parallel

    def is_active(self, task_id: str) -> bool:
        """Задача ещё живёт (качается, ждёт слота, на паузе или раздаёт)."""
        return task_id in self._active

    def is_active_url(self, url: str) -> bool:
        """Уже идёт загрузка с этим URL? Нельзя качать тот же URL дважды
        одновременно: совпадут временные .part-папки (детерминированы по URL) и
        процессы подерутся за файлы."""
        return any(t.snapshot.url == url for t in self._active.values())

    def active_temp_dirs(self) -> set[str]:
        """Временные папки активных загрузок (чтобы ручная очистка их не трогала)."""
        return {
            pd for t in self._active.values()
            if (pd := t.provider.temp_dir_for(t.snapshot))
        }

    def add(self, snapshot: DownloadSnapshot, provider_key: Optional[str] = None,
            task_id: Optional[str] = None) -> Optional[str]:
        """Запустить загрузку (или раздачу, если snapshot.seed) выбранным провайдером.
        task_id можно передать (возобновление/раздача переиспользуют запись истории).
        Возвращает task_id или None если exe не найден."""
        provider = self._make_provider(provider_key)
        if not provider.resolve_exe():
            return None

        task_id  = task_id or str(uuid.uuid4())
        task     = DownloadTask(task_id=task_id, snapshot=snapshot, provider=provider,
                                seed=snapshot.seed)
        self._active[task_id] = task
        # Запись истории — при принятии, а не при старте процесса: meta и превью
        # приходят раньше свободного слота и иначе ушли бы в UPDATE без строки.
        self._bus.emit(DownloadStartedEvent(task_id=task_id, snapshot=snapshot,
                                            source=provider.SOURCE_NAME,
                                            content_key=provider.content_key(snapshot.url)))
        if snapshot.seed:   # запись истории сразу помечается раздающейся
            self._bus.emit(DownloadSeedingEvent(task_id=task_id))
        task._handle = self._task_runner(self._run, task, task.attempt)
        return task_id

    def cancel(self, task_id: str) -> None:
        task = self._active.get(task_id)
        if not task or task.cancelled:
            return
        task.cancelled = True
        if task.live:
            # Итог (отмена или успешный выход, если процесс успел) решит _run.
            task.provider.cancel()
            return
        # Ждёт слота или стоит на паузе с уже вышедшим процессом: финализируем
        # сразу — иначе отмена висела бы до освобождения слота.
        task.paused = False
        self._finalize(task, SeedStoppedEvent(task_id=task_id) if task.seed
                       else DownloadCancelledEvent(task_id=task_id))

    def shutdown(self) -> None:
        """Закрытие приложения: убить процессы всех задач — на Windows дочерние
        загрузчики переживают родителя и продолжали бы качать/раздавать.
        Событий не шлём: подписчики уже освобождаются, а записи 'running'
        при следующем старте станут 'incomplete' (DownloadRepository)."""
        for task in self._active.values():
            task.attempt += 1   # текущие попытки завершатся молча
            task.provider.cancel()

    def pause(self, task_id: str) -> None:
        """Поставить на паузу: убить процесс (partial и .aria2 остаются для докачки).
        Задача остаётся в _active в состоянии paused до resume(). БД → 'incomplete'."""
        task = self._active.get(task_id)
        if task and not task.cancelled and not task.paused:
            task.paused = True
            task.provider.cancel()
            self._bus.emit(DownloadPausedEvent(
                task_id=task_id))

    def resume(self, task_id: str) -> None:
        """Снять с паузы: перезапустить загрузку (та же .part/<id> + --continue).
        БД → 'running'."""
        task = self._active.get(task_id)
        if task and task.paused and not task.cancelled:
            task.paused = False
            task.attempt += 1   # прежняя попытка могла ещё не выйти — она уступит новой
            task._last_pct = -1.0   # первую сводку докачки — сообщить, даже на том же %
            task._tail.clear()      # «Подробности» сбоя — вывод только новой попытки
            self._bus.emit(DownloadResumedEvent(
                task_id=task_id))
            task._handle = self._task_runner(self._run, task, task.attempt)

    def is_paused(self, task_id: str) -> bool:
        """Задача жива в этой сессии и стоит на паузе (ждёт resume).
        Единый источник истины о паузе — UI и оркестратор не ведут своих списков."""
        task = self._active.get(task_id)
        return bool(task and task.paused and not task.cancelled)

    def drop(self, task_id: str) -> bool:
        """Выгрузить ПАУЗНУЮ задачу из активных — она «припаркована» в истории
        (статус incomplete) и будет возобновлена реконструкцией. Только после
        выхода процесса: он мог ещё успеть завершиться успешно (итог тогда за
        _run). True — выгрузили."""
        task = self._active.get(task_id)
        if task and task.paused and not task.live:
            return self._finish(task)
        return False

    # ── Внутренняя логика ─────────────────────────────────────────────────────

    async def _run(self, task: DownloadTask, attempt: int = 0) -> None:
        # Блокировка задачи и слот — раздельно: отменённая, пока ждала выхода
        # прежней попытки, финализируется сразу, а не после чужой загрузки,
        # занявшей освободившийся слот.
        async with task._lock:
            # Папка загрузки — в потоке (сетевой диск не замораживает окно) и до
            # проверок ниже: пауза, отмена и закрытие за это время учтены ими.
            if task.snapshot.download_path:
                try:
                    await asyncio.to_thread(os.makedirs, task.snapshot.download_path,
                                            exist_ok=True)
                except Exception:
                    self._log.exception("Failed to create download directory: %s",
                                        task.snapshot.download_path)
            if not self._settle_or_continue(task, attempt):
                return
            # Раздача слот не берёт (см. active_count).
            async with contextlib.nullcontext() if task.seed else self._slot():
                if not self._settle_or_continue(task, attempt):    # пока ждали слот
                    return
                task.live = True
                try:
                    await self._attempt(task, attempt)
                finally:
                    task.live = False

    def _settle_or_continue(self, task: DownloadTask, attempt: int) -> bool:
        """Продолжать ли попытку: True — не устарела, задача не финализирована и
        не на паузе. Отменённую — ФИНАЛИЗИРУЕТ здесь же (процесс не запускаем) и
        возвращает False: это не «просто проверка»."""
        if attempt != task.attempt or self._active.get(task.task_id) is not task:
            return False   # устаревшая попытка или задача уже финализирована
        if task.cancelled:
            # Отменили, пока попытка ждала выхода прежней (пауза → «продолжить»
            # → отмена) или слота. Раздачу остановили до старта — контент цел,
            # это не отмена загрузки (иначе запись 'cancelled').
            self._finalize(task, SeedStoppedEvent(task_id=task.task_id) if task.seed
                           else DownloadCancelledEvent(task_id=task.task_id))
            return False
        return not task.paused   # пауза — ждём resume()

    async def _attempt(self, task: DownloadTask, attempt: int) -> None:
        """Одна попытка с процессом: от сборки команды до итога."""
        provider = task.provider
        snap     = task.snapshot
        tool_log = get_logger(provider.SOURCE_NAME)   # вывод инструмента — в его лог

        returncode = 0
        job: Attempt | None = None    # попытка провайдера: argv и её состояние

        def on_line(line: str) -> None:
            if attempt != task.attempt:
                return
            # Провайдер собирает своё (итоговый путь и т.п.) до конца: процесс
            # мог успеть завершиться успешно и после паузы/отмены.
            provider.observe_line(job, line)
            pct = provider.parse_progress(job, line)
            if pct is None:
                # Строки-сводки без процента (~1/с: раздача, фаза метаданных
                # magnet, торрент без пиров) логируем редко — иначе застрявший
                # magnet за сутки вытеснил бы из лога всё полезное. Остальное
                # (ошибки/notice) — как обычно, в том числе после паузы/отмены.
                if provider.is_readout(line):
                    now = time.monotonic()
                    if now - task._last_readout_log < SEED_LOG_INTERVAL_SECONDS:
                        return
                    task._last_readout_log = now
                # Хвост для диагностики при сбое (уходит в историю) — без паролей в URL.
                task._tail.append(redact_url(line))
                tool_log.info(line)
            if task.cancelled or task.paused:
                return   # события UI — только у идущей загрузки
            # abs(): прогресс может и убывать (новый файл/поток у yt-dlp,
            # смена фазы у торрента) — иначе бар застревает на прежнем максимуме.
            if pct is not None and abs(pct - task._last_pct) >= 0.01:
                task._last_pct = pct
                detail = provider.format_status(line)
                if detail.raw:
                    detail = replace(detail, raw=detail.raw[:80])
                self._bus.emit(DownloadProgressEvent(
                    task_id=task.task_id, pct=pct, detail=detail))
            elif any(tag in line for tag in provider.post_processing_tags()):
                self._bus.emit(DownloadPostprocessingEvent(task_id=task.task_id))

        def on_finish(rc: int) -> None:
            nonlocal returncode
            returncode = rc

        try:
            # Сборка команды — тоже внутри: её сбой должен финализировать задачу,
            # иначе она навсегда осталась бы в _active.
            job = provider.build_command(provider.resolve_exe(), snap)
            await provider.run(job, on_line, on_finish)
        except Exception as err:
            if attempt != task.attempt:
                return
            self._log.exception("Download process failed: %s", snap.url)
            if task.cancelled and not task.seed:
                # Сбой процесса после отмены — это отмена, а не ошибка загрузки.
                self._finalize(task, DownloadCancelledEvent(task_id=task.task_id))
                return
            if task.seed:
                # Сбой раздачи не ошибка контента — запись остаётся завершённой.
                self._finalize(task, SeedStoppedEvent(task_id=task.task_id,
                                                      error=f"OS error: {err}"))
                return
            if task.paused:
                return   # пауза во время сбоя (переноса результата) — ждём resume()
            self._finalize(task, DownloadCompletedEvent(
                task_id=task.task_id, success=False,
                message=f"OS error: {err}", error_detail=str(err),
                output_tail="\n".join(task._tail),
            ))
            return

        # Пока процесс умирал, задачу сняли с паузы или закрывается приложение —
        # итог решает новая попытка (или следующий старт); задачу могли и
        # финализировать (выгрузка паузной в историю).
        if attempt != task.attempt or self._active.get(task.task_id) is not task:
            return

        # Раздача закончилась — контент цел, запись снова 'completed'. Код
        # возврата важен, только если её не останавливали (taskkill даёт ≠ 0).
        if task.seed:
            error = ""
            if not task.cancelled and returncode != 0:
                error = f"Exit code {returncode}"
                tool_log.error("Seeding stopped with return code %s", returncode)
            self._finalize(task, SeedStoppedEvent(task_id=task.task_id, error=error))
            return

        # Успешный выход побеждает паузу и отмену: процесс успел докачать
        # (и провайдер уже перенёс результат) — это завершение.
        if returncode != 0:
            if task.cancelled:
                self._finalize(task, DownloadCancelledEvent(task_id=task.task_id))
                return
            # Пауза: процесс убит, задачу НЕ финализируем — она ждёт resume().
            # Выход из `async with` освобождает слот; partial цел в .part.
            if task.paused:
                return
        task.paused = False

        success = returncode == 0
        output_tail = "" if success else "\n".join(task._tail)
        error_kind = "" if success else provider.failure_reason(
            output_tail, proxied=bool(task.snapshot.proxy_url))
        # Технический текст для БД; перевод для UI строится в main_screen по
        # error_kind — семантику сбоя знает провайдер, а не менеджер.
        message = "" if success else (
            f"Exit code {returncode}" + (f" ({error_kind})" if error_kind else ""))
        if not success:
            tool_log.error("Process finished with return code %s", returncode)
        self._finalize(task, DownloadCompletedEvent(
            task_id=task.task_id, success=success, message=message,
            error_code=returncode if not success else None,
            error_kind=error_kind,
            output_tail=output_tail,
            file_path=job.final_path if success else "",
        ))

    def _finish(self, task: DownloadTask) -> bool:
        """Снять задачу из активных. True — сняли мы (итог за нами); False —
        её уже финализировали (повторного итогового события не будет)."""
        if self._active.get(task.task_id) is not task:
            return False
        del self._active[task.task_id]
        return True

    def _finalize(self, task: DownloadTask, event: object) -> None:
        """Итог задачи: снять и сообщить — ровно один раз."""
        if self._finish(task):
            self._bus.emit(event)

