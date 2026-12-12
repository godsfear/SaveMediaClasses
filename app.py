import asyncio
import time
import flet as ft

from app_logging import get_logger
from config import CHECK_INTERVAL_SECONDS, PERSIST_DEBOUNCE_SECONDS, hex_to_flet
from controllers import (
    ClipboardController, NavigationController, NotificationController,
    ThemeController, ToolsController, WindowController,
)
from controllers.navigation_controller import flutter_locales
from events import (
    ToolsCheckedEvent, ToolsRestoredEvent,
    SettingsChangedEvent, ResumeDownloadEvent,
)
from i18n import Locale
from controllers.app_update_controller import AppUpdateController
from controllers.language_controller import LanguageController
from managers.app_updater import mark_update_ready, take_update_failure
from managers.tool_registry import DEFAULT_TOOLS
from managers.config_persister import wire_persistence
from paths import AppPaths
from screens.history_screen import HistoryScreen
from screens.main_screen import MainScreen
from screens.settings import SettingsScreen
from services import Services


_SESSION_CLOSED_MARKERS = ("session", "disconnect", "closed", "connection reset", "pipe")

def _is_session_closed(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _SESSION_CLOSED_MARKERS)



def tools_check_due(last_check: float, now: float) -> bool:
    """Пора проверять версии инструментов: интервал прошёл — или время
    последней проверки из будущего (часы переводили назад, cache.json с
    другой машины): иначе автопроверка молчала бы до той даты."""
    return not (0 <= now - last_check < CHECK_INTERVAL_SECONDS)

class SaveMediaApp:

    def __init__(self, paths: AppPaths, update_ack: str = "") -> None:
        self._paths = paths
        # Отметка новой версии после самообновления (main.py): вторая,
        # «готова», ставится после показа окна.
        self._update_ack = update_ack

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
        svc.history.purge_older_than(svc.state.history_keep_days)

        # ── Экраны ────────────────────────────────────────────────────────────
        # Экраны получают только то, чем пользуются (ISP), а не весь Services.
        main_screen     = MainScreen(page, state=svc.state, bus=svc.bus,
                                     downloads=svc.downloads, safe_update=svc.safe_update,
                                     log_file=str(svc.paths.log_file))
        settings_screen = SettingsScreen(page, state=svc.state, bus=svc.bus,
                                         downloads=svc.downloads, history=svc.history,
                                         safe_update=svc.safe_update,
                                         tool_binaries=[b.name for tool in DEFAULT_TOOLS
                                                        for b in tool.binaries(svc.state)])
        history_screen  = HistoryScreen(page, state=svc.state, bus=svc.bus,
                                        downloads=svc.downloads, history=svc.history,
                                        safe_update=svc.safe_update)

        main_screen.sync_from_state()
        settings_screen.sync_from_state()

        # ── Контроллеры ───────────────────────────────────────────────────────
        window_ctrl = WindowController(page, svc)

        tools_ctrl     = ToolsController(svc, task_runner=page.run_task)
        app_update     = AppUpdateController(svc.state, svc.paths, svc.bus, svc.downloads,
                                             exit_app=window_ctrl.exit_for_install,
                                             activity=svc.activity)
        clipboard_ctrl = ClipboardController(page, svc)
        NotificationController(svc.bus, svc.state, svc.db, svc.notifier)  # живёт подпиской на шину

        page.locale_configuration = flutter_locales(svc.state.language)
        nav_ctrl = NavigationController(
            page, svc,
            main_screen=main_screen,
            settings_screen=settings_screen,
            history_screen=history_screen,
            window_ctrl=window_ctrl,
            app_update=app_update,
        )

        # Смену темы и языка раздают списком целей (сами подписаны на шину).
        ui_parts   = [main_screen, settings_screen, history_screen, nav_ctrl]
        theme_ctrl = ThemeController(page, svc, targets=ui_parts)
        LanguageController(svc, targets=ui_parts)

        # ── Обработчики событий приложения ───────────────────────────────────

        def _on_tools_checked(e: ToolsCheckedEvent) -> None:
            # Не все версии проверены (нет сети, лимит GitHub API) — время
            # проверки не сдвигается: при следующем старте она повторится.
            if not e.unchecked:
                svc.cache.last_check_time   = time.time()
                svc.cache.last_needs_update = e.needs_update
            svc.bus.emit(SettingsChangedEvent())

        # ToolsRestoredEvent обрабатывают сами SettingsScreen и MainScreen (подписаны в конструкторах).
        # Возобновление из истории: загрузку запустит DownloadOrchestrator
        # (svc.downloads, подписан на ResumeDownloadEvent в Services.create),
        # карточку нарисует MainScreen (по DownloadAcceptedEvent), а здесь —
        # только переключение на главный экран.
        svc.bus.on(ResumeDownloadEvent, lambda e: nav_ctrl.show_main())
        svc.bus.on(ToolsCheckedEvent,    _on_tools_checked)

        # ── Сохранение настроек ───────────────────────────────────────────────
        # Push-модель: поля экранов пишут в state сразу при правке, источники
        # публикуют SettingsChangedEvent. Запись на диск дебаунсится (правка
        # hex-цвета шлёт событие на каждый символ), на закрытии — сразу.
        def _config_save_failed(path: str) -> None:
            s = Locale.load(svc.state.language)
            nav_ctrl.show_notice(s.config_issue_title, s.fmt("config_save_failed", detail=path))

        window_ctrl.persister = wire_persistence(
            svc.bus, svc.config_mgr, svc.state, svc.cache,
            task_runner=page.run_task, delay=PERSIST_DEBOUNCE_SECONDS,
            on_failure=_config_save_failed)

        # ── Инициализация окна и AppBar ───────────────────────────────────────
        window_ctrl.apply_geometry()
        page.update()

        page.bottom_appbar = ft.BottomAppBar(bgcolor=hex_to_flet(svc.state.theme.bottom_bar_color))
        nav_ctrl.start()          # шапка и нижняя панель главного экрана

        window_ctrl.register_close_handler()

        # ── Финальная инициализация ───────────────────────────────────────────
        main_screen.update_cookies_ui()
        theme_ctrl.apply()
        page.add(main_screen.layout, settings_screen.layout, history_screen.layout)
        page.update()

        # Слежение за буфером: цикл живёт всегда, активен только при включённом
        # тумблере (state.clipboard_watch); останавливается по AppClosingEvent.
        page.run_task(clipboard_ctrl.run)

        await asyncio.sleep(0.1)

        # ── Фоновая проверка версий ───────────────────────────────────────────
        now         = time.time()
        force_check = not any(vs.has_version for vs in svc.cache.tool_versions.values())
        tools_due   = force_check or tools_check_due(svc.cache.last_check_time, now)
        if not tools_due:
            mins_left = int(
                (CHECK_INTERVAL_SECONDS - (now - svc.cache.last_check_time)) / 60
            )
            # Только Restored: ToolsCheckedEvent обновил бы last_check_time, и при
            # частых перезапусках автопроверка не наступала бы никогда.
            svc.bus.emit(ToolsRestoredEvent(
                needs_update=svc.cache.last_needs_update,
                versions=svc.cache.tool_versions,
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
            await app_update.check_on_startup()

        page.run_task(_startup_checks)

        # Окно стартует скрытым (hide_window_on_start в pyproject) — показываем его
        # ОДИН раз в самом конце main(), когда UI готов. reveal() из середины main()
        # в flet build (нативный flutter) не закрепляется, поэтому только здесь.
        await asyncio.sleep(0.3)
        window_ctrl.reveal()
        page.update()
        # Окно показано — новая версия после обновления «готова»: установщик
        # удаляет резервную копию прежней (до этого он откатил бы обновление).
        mark_update_ready(self._update_ack)

        # Проблема с config.json — после показа окна: шина синхронная, а до этого
        # момента сообщить было некому; строку статуса перетёрли бы проверки.
        issues = svc.config_mgr.load_issues
        if issues:
            s = Locale.load(svc.state.language)
            nav_ctrl.show_notice(s.config_issue_title, "\n\n".join(
                s.fmt(f"config_{issue.kind}", detail=issue.detail) for issue in issues))
        # Папка программы стала только для чтения — данные скопированы в профиль.
        # Своя история профиля при этом отложена (R126) — сказать куда.
        if svc.paths.data_moved_from is not None:
            s = Locale.load(svc.state.language)
            key = "data_moved_aside" if svc.paths.data_replaced_to is not None else "data_moved"
            nav_ctrl.show_notice(s.config_issue_title, s.fmt(
                key, src=svc.paths.data_moved_from, dst=svc.paths.data_dir,
                aside=svc.paths.data_replaced_to))
        # Копия в профиль не удалась (файлы заняты, нет места) — не молча.
        if svc.paths.data_copy_failed is not None:
            log.warning("Data copy from %s to %s failed", svc.paths.data_copy_failed,
                        svc.paths.data_dir)
            s = Locale.load(svc.state.language)
            nav_ctrl.show_notice(s.config_issue_title, s.fmt(
                "data_copy_failed", src=svc.paths.data_copy_failed, dst=svc.paths.data_dir))
        # Свежие данные — в портативной папке, куда нельзя писать: работаем со
        # старой копией в профиле — сказать, где новые.
        if svc.paths.data_stale_from is not None:
            s = Locale.load(svc.state.language)
            nav_ctrl.show_notice(s.config_issue_title, s.fmt(
                "data_stale", src=svc.paths.data_stale_from, dst=svc.paths.data_dir))
        # Изменились обе копии данных — работаем с портативной, профиль отложен.
        if svc.paths.data_conflict_with is not None:
            s = Locale.load(svc.state.language)
            nav_ctrl.show_notice(s.config_issue_title, s.fmt(
                "data_conflict", src=svc.paths.data_dir, dst=svc.paths.data_conflict_with))
        # Портативная только для чтения, а в профиле — данные другой установки.
        if svc.paths.data_foreign_from is not None:
            s = Locale.load(svc.state.language)
            nav_ctrl.show_notice(s.config_issue_title, s.fmt(
                "data_foreign_profile", src=svc.paths.data_foreign_from, dst=svc.paths.data_dir))
        # История загрузок была повреждена — отложена, начата новая.
        if svc.db.load_issue is not None:
            kind, detail = svc.db.load_issue
            s = Locale.load(svc.state.language)
            nav_ctrl.show_notice(s.history_issue_title, s.fmt(kind, detail=detail))
        # Прошлое самообновление не встало (установщик оставил метку) — сказать.
        failure = take_update_failure(svc.paths)
        if failure is not None:
            s = Locale.load(svc.state.language)
            # not_started — файлы встали, но новая версия не запустилась:
            # установщик вернул прежнюю (эту).
            key = ("update_not_started" if failure.get("code") == "not_started"
                   else "update_install_failed")
            nav_ctrl.show_notice(s.update_failed_title, s.fmt(
                key, code=failure.get("code", "?"), log=failure.get("log", "")))
