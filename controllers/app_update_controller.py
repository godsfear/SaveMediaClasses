"""
AppUpdateController — обновление самого SaveMedia: проверка, скачивание,
установка, прогресс.

Не знает про виджеты: держит AppUpdateState и сообщает о каждой смене
слушателю (диалог About, пока открыт). Сообщения — Msg (перевод при отрисовке).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Awaitable, Callable

from app_logging import get_logger
from events import Msg, StatusMessageEvent
from managers.app_activity import AppActivity
from managers.app_updater import (
    DEV_VERSION, DownloadedRelease, InstallerNotStarted, can_self_update, current_version,
    download_release, fetch_latest, is_newer, start_install,
)
from managers.infra.http import proxy_failed
from ui_utils import ProgressThrottle

if TYPE_CHECKING:
    from events import EventBus
    from managers.app_updater import AppRelease
    from managers.download_orchestrator import DownloadOrchestrator
    from paths import AppPaths
    from state import AppState


@dataclass(frozen=True)
class AppUpdateState:
    """action: "check" | "install" (vX скачивается и ставится) | "open_page"
    (запуск из исходников или папка только на чтение — вручную со страницы) |
    "ready" (vX скачан, но идут загрузки — «Установить сейчас» по кнопке)."""
    action:   str = "check"
    version:  str = ""
    page_url: str = ""
    message:  Msg | None = None
    busy:     bool = False
    progress: float | None = 0.0    # None — индетерминированный
    progress_visible: bool = False


class AppUpdateController:

    def __init__(self, state: "AppState", paths: "AppPaths", bus: "EventBus",
                 downloads: "DownloadOrchestrator",
                 exit_app: Callable[[], Awaitable[None]],
                 activity: "AppActivity | None" = None) -> None:
        """exit_app — штатное закрытие (конфиг, загрузки): установщик ждёт выхода."""
        self._state     = state
        self._paths     = paths
        self._bus       = bus
        self._downloads = downloads
        self._exit_app  = exit_app
        self._activity  = activity or AppActivity(downloads.has_running_processes)
        self._log       = get_logger("app")
        # Счётчик ручных операций (проверка, скачивание, установка): стартовая
        # проверка, пережившая хоть одну, свой результат не применяет.
        self._operations = 0
        self._release: AppRelease | None = None
        self._throttle  = ProgressThrottle()
        self._view      = AppUpdateState()
        self.version    = current_version(paths)
        # Пробная запись в папку программы — один раз за сессию, а не на
        # каждую отрисовку About.
        self._can_self_update = can_self_update(paths)
        # Операция идёт — повторный клик игнорируется (ставится синхронно, до
        # первого await: двойной клик не начнёт два скачивания в одну папку).
        self._busy      = False
        # Скачанный, но не установленный релиз: идут загрузки (см. install).
        self._ready: DownloadedRelease | None = None
        # Слушатель смены состояния (диалог About, пока открыт).
        self.on_change: Callable[[AppUpdateState], None] | None = None

    @property
    def view(self) -> AppUpdateState:
        return self._view

    def _publish(self, message: Msg | None = None, busy: bool = False,
                 progress_visible: bool = False) -> None:
        rel = self._release
        action, version, page_url = "check", "", ""
        if rel and is_newer(self.version, rel.version):
            version, page_url = rel.version, rel.page_url
            action = "install" if rel.asset_url and self._can_self_update else "open_page"
            if action == "install" and self._ready is not None:
                action = "ready"
        self._view = AppUpdateState(action, version, page_url, message, busy,
                                    0.0, progress_visible)
        if self.on_change is not None:
            self.on_change(self._view)

    def _announce(self, msg: Msg) -> None:
        """Итог операции: в About (если открыт) и в строку статуса окна — About
        могли закрыть, пока шло скачивание или запуск установщика."""
        self._publish(msg)
        self._bus.emit(StatusMessageEvent(msg))

    async def _fetch(self) -> None:
        self._accept(await fetch_latest(self._state.effective_proxy(),
                                        self._state.timeouts.read))

    def _accept(self, release: AppRelease | None) -> None:
        self._release = release
        # Нашлась другая версия, чем скачанная: «Установить сейчас» показывал
        # бы новую, а ставил прежнюю — скачанное отбрасывается.
        if (self._ready is not None and self._release is not None
                and self._ready.version != self._release.version):
            self._ready = None

    async def check_on_startup(self) -> None:
        """Фоновая проверка при старте: о новой версии сообщает строка статуса,
        а кнопка в About сразу предложит обновиться. Ошибка сети — только в лог."""
        operations = self._operations
        try:
            release = await fetch_latest(self._state.effective_proxy(),
                                         self._state.timeouts.read)
        except Exception:
            self._log.info("App update check failed", exc_info=True)
            return
        if self._busy or self._operations != operations:
            # Пока шёл запрос, пользователь начал (или уже закончил) проверку,
            # скачивание или установку: их состояние (прогресс, версия,
            # скачанное) — главное, стартовый результат отбрасывается целиком.
            return
        self._accept(release)
        self._publish()
        if self._view.version:
            self._bus.emit(StatusMessageEvent(
                Msg.of("update_available", "warning", version=self._view.version)))

    async def check(self, _=None) -> None:
        if self._busy:
            return
        self._busy = True
        self._operations += 1
        try:
            self._publish(Msg.of("update_checking"), busy=True)
            try:
                await self._fetch()
            except Exception as err:
                self._log.warning("App update check failed", exc_info=True)
                self._publish(Msg.of("err_proxy_unreachable"
                                     if proxy_failed(err, self._state.effective_proxy())
                                     else "update_check_failed"))
                return
            newer = self._release is not None and is_newer(self.version, self._release.version)
            if self.version == DEV_VERSION and self._release is not None:
                # Из исходников сравнивать не с чем — назвать последний релиз.
                self._publish(Msg.of("update_dev_latest", version=self._release.version))
            else:
                self._publish(None if newer else Msg.of("update_latest"))
        finally:
            self._busy = False

    @property
    def needs_confirmation(self) -> bool:
        """Установка сейчас прервёт загрузки или раздачи — спросить пользователя."""
        return self._downloads.has_running_processes()

    async def install(self, _=None) -> None:
        """Скачать релиз и установить. Загрузки, идущие ПОСЛЕ скачивания (их
        могли начать, пока оно шло), не обрываются: релиз ждёт кнопки
        «Установить сейчас» (install_now) — установщик закрывает приложение."""
        if self._busy:
            return
        if self._activity.tools_updating:
            # Установщик закрыл бы приложение посреди обновления инструментов.
            self._announce(Msg.of("update_wait_tools", "warning"))
            return
        self._busy = True
        self._operations += 1
        try:
            self._throttle.reset()
            self._publish(Msg.of("update_downloading"), busy=True, progress_visible=True)
            try:
                downloaded = await download_release(self._release, self._state.effective_proxy(),
                                                    self._state.timeouts.tool_download,
                                                    self._on_progress)
            except Exception as err:
                self._log.exception("App update download failed")
                self._announce(Msg.of("err_proxy_unreachable", "error")
                               if proxy_failed(err, self._state.effective_proxy())
                               else Msg.of("update_failed", "error", detail=str(err)))
                return
            self._ready = downloaded
            if self._downloads.has_running_processes():
                self._announce(Msg.of("update_ready_busy", "warning"))
                return
            await self._install_ready()
        finally:
            self._busy = False

    async def install_now(self, _=None) -> None:
        """Установить уже скачанный релиз; загрузки прерываются (подтверждение
        — на стороне UI, см. needs_confirmation)."""
        if self._busy or self._ready is None:
            return
        self._busy = True
        self._operations += 1
        try:
            await self._install_ready()
        finally:
            self._busy = False

    async def _install_ready(self) -> None:
        if self._activity.tools_updating:
            # Обновление инструментов начали, пока качался релиз: установщик
            # оборвал бы его. Релиз скачан — ставится кнопкой «Установить сейчас».
            self._announce(Msg.of("update_wait_tools", "warning"))
            return
        # Скачанное — в локальную переменную: пока идут await, повторная
        # проверка может сбросить self._ready (другая версия).
        ready = self._ready
        if not await asyncio.to_thread(lambda: ready.ready):
            # Пока ждали загрузок, очистка %TEMP% удалила скачанное: установщик
            # упал бы уже после закрытия приложения — скачать заново.
            self._log.warning("Downloaded update is gone: %s", ready.app_dir)
            self._ready = None
            self._announce(Msg.of("update_redownload", "warning"))
            return
        self._publish(Msg.of("update_installing"), busy=True)
        # Пока установщик запускается, новые загрузки не принимаются: он
        # закроет приложение.
        self._activity.app_installing = True
        try:
            await start_install(ready, self._paths.app_dir, self._paths.update_marker)
        except InstallerNotStarted:
            self._activity.app_installing = False
            self._log.error("Update installer did not start")
            self._announce(Msg.of("update_installer_blocked", "error"))
            return
        except Exception as err:
            self._activity.app_installing = False
            self._log.exception("App update failed")
            self._announce(Msg.of("update_failed", "error", detail=str(err)))
            return
        # Установщик стартовал — он закроет приложение и сам (через 60 с —
        # силой), даже если наш выход не удастся. Поэтому app_installing не
        # снимается: новые загрузки оборвались бы; пользователь предупреждён.
        try:
            await self._exit_app()
        except Exception:
            self._log.exception("Exit for the update installer failed")
        self._announce(Msg.of("update_closing", "warning"))

    def _on_progress(self, pct: float | None) -> None:
        # Прогресс приходит на каждый чанк — перерисовываем не чаще, чем на 1%.
        if self._throttle.should_emit(pct):
            self._view = replace(self._view, progress=pct)
            if self.on_change is not None:
                self.on_change(self._view)
