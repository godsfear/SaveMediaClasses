"""
services.py — контейнер зависимостей приложения.

Services создаётся один раз в app.py и передаётся в экраны.
Добавление новой зависимости: поле в Services — подписи экранов не меняются.

Что входит:
  Инфраструктура  — bus, config_mgr, tools, tool_resolver, dm, thumbs, downloads, notifier
  Персистентность — db (история загрузок)
  Состояние       — state (изменяемый dataclass, это нормально)
  Окружение       — paths (единый источник путей), safe_update

Что НЕ входит:
  page            — Flet-специфика, остаётся параметром экранов
  UI-виджеты      — не сервисы
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from events import EventBus
from i18n import Locale
from managers.config_manager import ConfigManager
from managers.download_manager import DownloadManager
from managers.app_activity import AppActivity
from managers.download_orchestrator import DownloadOrchestrator
from managers.download_repository import DownloadRepository
from managers.history_service import HistoryService
from managers.notifiers import Notifier, platform_notifier
from managers.providers import ProviderRegistry
from managers.thumbnails import ThumbnailService
from managers.tools_manager import ToolsManager
from managers.tool_resolver import ToolResolver
from paths import AppPaths
from state import AppState, RuntimeCache


@dataclass
class Services:
    # ── Окружение ─────────────────────────────────────────────────────────────
    paths:       AppPaths
    safe_update: Callable[[], None]

    # ── Инфраструктура ────────────────────────────────────────────────────────
    bus:        EventBus
    config_mgr: ConfigManager
    tools:      ToolsManager
    tool_resolver: ToolResolver
    providers:  ProviderRegistry
    dm:         DownloadManager
    thumbs:     ThumbnailService
    # Оркестратор загрузок: проверки перед запуском, постановка в dm,
    # сопутствующие записи в БД/превью. Экраны зовут его, а не dm/db напрямую.
    downloads:  DownloadOrchestrator
    # Операции над историей для экранов (удаление с остановкой живой задачи…).
    history:    HistoryService
    # Доставка системных уведомлений (реализация под ОС; в тестах — двойник).
    notifier:   Notifier

    # ── Персистентность ──────────────────────────────────────────────────────
    db: DownloadRepository

    # ── Состояние приложения ──────────────────────────────────────────────────
    state: AppState
    # Служебное состояние между запусками (cache.json): версии инструментов,
    # время проверки, выбор управляемых копий.
    cache: RuntimeCache

    # ── Занятость ─────────────────────────────────────────────────────────────
    # Чем занято приложение: выход, самообновление и обновление инструментов
    # спрашивают одно и то же.
    activity: AppActivity

    # ── Фабричный метод ───────────────────────────────────────────────────────

    @staticmethod
    def create(
        paths: AppPaths,
        safe_update: Callable[[], None],
        task_runner: Callable[..., Any],
    ) -> "Services":
        """Собирает все зависимости в правильном порядке.
        paths — единый источник путей (определяется один раз в main.py; там же
        настраиваются лог и Locale). task_runner — планировщик coroutine
        (в app.py: page.run_task)."""

        os.makedirs(paths.tools_dir, exist_ok=True)

        bus        = EventBus()
        # Дефолты инструментов — из реестра (слой state реестра не знает).
        from managers.tool_registry import default_tools_config
        config_mgr = ConfigManager(paths.config_file, paths.cache_file, default_tools_config,
                                   languages=Locale)
        state      = config_mgr.load()
        cache      = config_mgr.load_cache()
        tool_resolver = ToolResolver(paths, state.tooling.detectors)
        # Fallback-копии, выбранные прошлой проверкой: при восстановлении версий
        # из кэша проверки нет, и без этого запускались бы системные.
        for filename in cache.managed_overrides:
            tool_resolver.prefer_managed(filename)
        tools      = ToolsManager(paths, tool_resolver)
        db         = DownloadRepository(db_path=paths.db_file, bus=bus)
        providers  = ProviderRegistry(paths, tool_resolver)
        dm         = DownloadManager(
            providers=providers,
            bus=bus,
            task_runner=task_runner,
            max_parallel=lambda: state.max_parallel,
        )
        thumbs     = ThumbnailService(providers=providers, bus=bus, db=db, state=state)
        activity   = AppActivity(dm.has_running_processes)
        downloads  = DownloadOrchestrator(bus=bus, state=state, dm=dm, db=db,
                                          thumbs=thumbs, task_runner=task_runner,
                                          providers=providers,
                                          installing=lambda: activity.app_installing)

        return Services(
            paths=paths,
            safe_update=safe_update,
            bus=bus,
            config_mgr=config_mgr,
            tools=tools,
            tool_resolver=tool_resolver,
            providers=providers,
            dm=dm,
            thumbs=thumbs,
            downloads=downloads,
            history=HistoryService(db, dm, str(paths.torrents_dir)),
            notifier=platform_notifier(paths),
            db=db,
            state=state,
            cache=cache,
            activity=activity,
        )
