import asyncio
import time
import flet as ft

from app_logging import get_logger
from config import CHECK_INTERVAL_SECONDS, PERSIST_DEBOUNCE_SECONDS, hex_to_flet
from controllers import (
    ClipboardController, NavigationController, NotificationController,
    ThemeController, ToolsController, WindowController,
)
from events import (
    ToolsCheckedEvent, ToolsRestoredEvent,
    SettingsChangedEvent, LanguageChangedEvent, ThemeChangedEvent,
    ResumeDownloadEvent, AppClosingEvent,
)
from i18n import Locale
from managers.config_persister import ConfigPersister
from paths import AppPaths
from screens.history_screen import HistoryScreen
from screens.main_screen import MainScreen
from screens.settings_screen import SettingsScreen
from services import Services


_SESSION_CLOSED_MARKERS = ("session", "disconnect", "closed", "connection reset", "pipe")

def _is_session_closed(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _SESSION_CLOSED_MARKERS)


class SaveMediaApp:

    def __init__(self, paths: AppPaths) -> None:
        self._paths = paths

    async def main(self, page: ft.Page) -> None:
        log = get_logger("app")
        try:
            await self._run(page, log)
        except Exception as exc:
            # Окно стартует скрытым (hide_window_on_start): без этого сбой при
            # старте оставил бы невидимый процесс без единого признака ошибки.
            shown = self._show_startup_error(page, exc, log)
            if not shown and _is_session_closed(exc):
                # Окно закрыли, пока шёл старт, — это не сбой. Решаем по факту
                # (показать не удалось), а не только по тексту: текст ошибки
                # настоящего сбоя тоже может содержать «closed».
                log.debug("Startup interrupted: session closed (%s)", exc)
            else:
                log.exception("Startup failed")

    def _show_startup_error(self, page: ft.Page, exc: Exception, log) -> bool:
        """Показать ошибку старта в окне. True — показано."""
        try:
            text = Locale.load().fmt("err_startup", error=exc, log=self._paths.log_file)
        except Exception:
            text = f"SaveMedia failed to start: {exc}\n\nLog: {self._paths.log_file}"
        try:
            # Сбой мог случиться после apply_geometry (prevent_close) и до
            # register_close_handler — без этого окно с ошибкой не закрыть.
            page.window.prevent_close = False
            page.window.on_event = None
            page.appbar = None
            page.bottom_appbar = None
            page.controls.clear()
            page.add(ft.Text(text, selectable=True))
            page.window.visible = True
            page.update()
            return True
        except Exception:
            log.debug("Failed to show startup error", exc_info=True)
            return False

    async def _run(self, page: ft.Page, log) -> None:

        # ── Тема страницы ─────────────────────────────────────────────────────
        # page.theme (seed от accent_color) и theme_mode выставляет
        # theme_ctrl.apply() из state до reveal окна.
        page.title      = "SaveMedia"
        page.padding    = 15
        page.safe_area  = True

        # ── safe_update ───────────────────────────────────────────────────────
        def safe_update():
            try:
                page.update()
            except Exception as exc:
                if _is_session_closed(exc):
                    log.debug("page.update skipped: session closed (%s)", exc)
                else:
                    log.exception("Failed to page.update")

        # ── DI ────────────────────────────────────────────────────────────────
        svc = Services.create(self._paths, safe_update, page.run_task)

        # Срок хранения истории: чистим финальные записи старше лимита при старте.
        svc.db.purge_older_than(svc.state.history_keep_days)

        # ── Экраны ────────────────────────────────────────────────────────────
        main_screen     = MainScreen(page, svc)
        settings_screen = SettingsScreen(page, svc)
        history_screen  = HistoryScreen(page, svc)

        main_screen.sync_from_state()
        settings_screen.sync_from_state()
        settings_screen.refresh_theme_fields()

        # ── Сохранение: единый обработчик SettingsChangedEvent ───────────────
        # Источники (settings/nav/window) лишь публикуют событие — оркестрация здесь.
        #
        # Модель ОСОЗНАННО pull: свободно-редактируемые поля (текстовые инпуты,
        # переключатели) живут в виджетах как буфер правки и фиксируются в state
        # только в точках коммита (любой SettingsChangedEvent: навигация, выбор
        # в дропдауне, закрытие окна). Push (запись в state на каждый ввод)
        # означал бы сохранение на каждое нажатие клавиши без выгоды для
        # консистентности: между коммитами state читают только сами экраны.
        #
        # Запись на диск ДЕБАУНСИТСЯ (ConfigPersister): правка hex-цвета шлёт
        # SettingsChangedEvent на каждый символ — пишем после паузы тишины. Это
        # безопасно: источники события сами коммитят своё состояние в state ДО
        # эмита, откладывается только страховочный sync_to_state + сама запись
        # файла. На закрытии приложения — немедленный flush (AppClosingEvent
        # приходит до destroy).
        def write_config() -> None:
            main_screen.sync_to_state()
            settings_screen.sync_to_state()
            svc.config_mgr.save(svc.state)

        persister = ConfigPersister(write_config, page.run_task, PERSIST_DEBOUNCE_SECONDS)

        # ── Контроллеры ───────────────────────────────────────────────────────
        window_ctrl = WindowController(page, svc)

        theme_ctrl = ThemeController(
            page, svc,
            screens=[main_screen, settings_screen, history_screen],
        )

        tools_ctrl     = ToolsController(svc, task_runner=page.run_task)
        clipboard_ctrl = ClipboardController(page, svc)
        NotificationController(svc.bus, svc.state, svc.db, svc.notifier)  # живёт подпиской на шину

        nav_ctrl = NavigationController(
            page, svc,
            main_screen=main_screen,
            settings_screen=settings_screen,
            history_screen=history_screen,
            theme_ctrl=theme_ctrl,
            window_ctrl=window_ctrl,
        )

        # ── Обработчики событий приложения ───────────────────────────────────
        def _on_language_changed(_e: LanguageChangedEvent) -> None:
            settings_screen.rebuild_for_language()
            main_screen.rebuild_for_language()
            history_screen.rebuild_for_language()
            nav_ctrl.on_language_changed()
            safe_update()

        def _on_theme_changed(_e: ThemeChangedEvent) -> None:
            theme_ctrl.apply()
            nav_ctrl.apply_appbar_theme()
            safe_update()

        def _on_tools_checked(e: ToolsCheckedEvent) -> None:
            svc.state.last_check_time   = time.time()
            svc.state.last_needs_update = e.needs_update
            svc.bus.emit(SettingsChangedEvent())

        # ToolsRestoredEvent обрабатывают сами SettingsScreen и MainScreen (подписаны в конструкторах).
        # Возобновление из истории: загрузку запустит DownloadOrchestrator
        # (svc.downloads, подписан на ResumeDownloadEvent в Services.create),
        # карточку нарисует MainScreen (по DownloadAcceptedEvent), а здесь —
        # только переключение на главный экран.
        svc.bus.on(ResumeDownloadEvent, lambda e: nav_ctrl.show_main())
        svc.bus.on(SettingsChangedEvent, persister.schedule)
        svc.bus.on(AppClosingEvent,      persister.flush)
        svc.bus.on(LanguageChangedEvent, _on_language_changed)
        svc.bus.on(ThemeChangedEvent,    _on_theme_changed)
        svc.bus.on(ToolsCheckedEvent,    _on_tools_checked)

        # ── Инициализация окна и AppBar ───────────────────────────────────────
        window_ctrl.apply_geometry()
        page.update()

        page.appbar = nav_ctrl.build_initial_appbar()
        page.bottom_appbar = ft.BottomAppBar(
            content=nav_ctrl.main_status_container,
            bgcolor=hex_to_flet(svc.state.theme.bottom_bar_color),
        )

        window_ctrl.register_close_handler()

        # ── Финальная инициализация ───────────────────────────────────────────
        nav_ctrl.update_proxy_ui()
        main_screen.update_cookies_ui()
        nav_ctrl.apply_appbar_theme()
        theme_ctrl.apply()
        page.add(main_screen.layout, settings_screen.layout, history_screen.layout)
        page.update()

        # Слежение за буфером: цикл живёт всегда, активен только при включённом
        # тумблере (state.clipboard_watch); останавливается по AppClosingEvent.
        page.run_task(clipboard_ctrl.run)

        await asyncio.sleep(0.1)

        # ── Фоновая проверка версий ───────────────────────────────────────────
        now         = time.time()
        force_check = not any(vs.current for vs in svc.state.tool_versions.values())
        tools_due   = force_check or now - svc.state.last_check_time >= CHECK_INTERVAL_SECONDS
        if not tools_due:
            mins_left = int(
                (CHECK_INTERVAL_SECONDS - (now - svc.state.last_check_time)) / 60
            )
            # Только Restored: ToolsCheckedEvent обновил бы last_check_time, и при
            # частых перезапусках автопроверка не наступала бы никогда.
            svc.bus.emit(ToolsRestoredEvent(
                needs_update=svc.state.last_needs_update,
                versions=svc.state.tool_versions,
                mins_until_check=mins_left,
            ))
            safe_update()

        async def _startup_checks() -> None:
            # Последовательно: строка статуса о новой версии SaveMedia не должна
            # затираться статусом инструментов, пришедшим позже.
            if tools_due:
                try:
                    await tools_ctrl.check_tools()
                except Exception:
                    log.exception("Tools check failed")
            await nav_ctrl.check_app_update()

        page.run_task(_startup_checks)

        # Окно стартует скрытым (hide_window_on_start в pyproject) — показываем его
        # ОДИН раз в самом конце main(), когда UI готов. reveal() из середины main()
        # в flet build (нативный flutter) не закрепляется, поэтому только здесь.
        await asyncio.sleep(0.3)
        window_ctrl.reveal()
        page.update()

        # Проблема с config.json — после показа окна: шина синхронная, а до этого
        # момента сообщить было некому; строку статуса перетёрли бы проверки.
        issue = svc.config_mgr.load_issue
        if issue is not None:
            s = Locale.load(svc.state.language)
            text_key = "config_broken" if issue.kind == "broken" else "config_unreadable"
            nav_ctrl.show_notice(s.config_issue_title, s.fmt(text_key, path=issue.path))
