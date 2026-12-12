"""Диалог «О программе» с состоянием обновления SaveMedia."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import flet as ft

from config import hex_to_flet
from i18n import Locale
from screens.messages import msg_text

if TYPE_CHECKING:
    from controllers.app_update_controller import AppUpdateController, AppUpdateState
    from state import AppState

REPO_URL = "https://github.com/godsfear/SaveMediaClasses"


class AboutDialog:
    """Рисует AppUpdateState, пока открыт: подписывается на смены состояния
    при открытии и отписывается при закрытии (кнопкой или кликом мимо)."""

    def __init__(self, page: ft.Page, state: "AppState", app_update: "AppUpdateController",
                 icon_src: str | None, safe_update: Callable[[], None]) -> None:
        self._page        = page
        self._state       = state
        self._update      = app_update
        self._icon_src    = icon_src
        self._safe_update = safe_update

    def open(self, _=None) -> None:
        s = Locale.load(self._state.language)
        t = self._state.theme
        features = [line for line in s.about_features.splitlines() if line.strip()]
        version = self._update.version
        section, render = self._update_section()

        def unsubscribe() -> None:
            if self._update.on_change is render:
                self._update.on_change = None

        def close(_=None) -> None:
            unsubscribe()
            self._page.pop_dialog()

        dialog = ft.AlertDialog(
            modal=False,
            bgcolor=hex_to_flet(t.card_color),
            title=ft.Row([
                ft.Image(src=self._icon_src, width=32, height=32, fit="contain")
                if self._icon_src else ft.Container(width=0),
                ft.Text("SaveMedia", size=20, weight=ft.FontWeight.BOLD),
                ft.Text(f"v{version}" if version[:1].isdigit() else version, size=12,
                        color=hex_to_flet(t.text_muted_color)),
            ], spacing=10),
            content=ft.Column([
                ft.Text(s.about_subtitle, size=13, color=hex_to_flet(t.text_secondary_color)),
                ft.Divider(height=10),
                *[ft.Text(f"• {f}", size=12) for f in features],
                ft.Divider(height=10),
                section,
                ft.TextButton(REPO_URL.removeprefix("https://"), url=REPO_URL),
            ], tight=True, spacing=5, width=360),
            actions=[ft.TextButton(s.btn_close, on_click=close)],
            # Закрытие кликом мимо или Esc — тоже отписка.
            on_dismiss=lambda e: unsubscribe(),
        )
        self._page.show_dialog(dialog)

    # ── Обновление SaveMedia ──────────────────────────────────────────────────

    def _update_section(self):
        """Виджеты раздела — свои у каждого открытого диалога; render рисует
        в них AppUpdateState (он же — подписка, которую снимает закрытие)."""
        t = self._state.theme
        btn  = ft.TextButton()
        text = ft.Text("", size=12, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS,
                       color=hex_to_flet(t.text_muted_color))
        bar  = ft.ProgressBar(value=0.0, visible=False)

        def render(v: "AppUpdateState") -> None:
            self._render(v, btn, text, bar)

        self._update.on_change = render
        render(self._update.view)
        # Строка статуса и прогресс — в контейнерах фиксированной высоты: иначе окно
        # «прыгает», когда текст появляется, исчезает или переносится на новую строку.
        return ft.Column([btn,
                          ft.Container(content=text, height=18),
                          ft.Container(content=bar, height=4)],
                         spacing=2, tight=True), render

    def _render(self, v: "AppUpdateState", btn: ft.TextButton, text: ft.Text,
                bar: ft.ProgressBar) -> None:
        s = Locale.load(self._state.language)
        btn.disabled, btn.url = v.busy, None
        if v.action == "install":
            btn.content, btn.on_click = s.fmt("update_install", version=v.version), \
                self._update.install
        elif v.action == "open_page":
            btn.content = s.fmt("update_open_page", version=v.version)
            btn.on_click, btn.url = None, v.page_url
        elif v.action == "ready":
            btn.content, btn.on_click = s.update_install_now, self._confirm_install_now
        else:
            btn.content, btn.on_click = s.update_check, self._update.check
        message = msg_text(v.message, s) if v.message else ""
        text.value, text.tooltip = message, message or None  # полный текст при обрезке
        bar.visible, bar.value = v.progress_visible, v.progress
        self._safe_update()

    def _confirm_install_now(self, _=None) -> None:
        """Скачанное обновление: если идут загрузки — спросить (установщик
        закроет приложение и прервёт их), иначе ставить сразу."""
        if not self._update.needs_confirmation:
            self._page.run_task(self._update.install_now)
            return
        s = Locale.load(self._state.language)

        def confirm(_e) -> None:
            self._page.pop_dialog()
            self._page.run_task(self._update.install_now)

        self._page.show_dialog(ft.AlertDialog(
            modal=True,
            bgcolor=hex_to_flet(self._state.theme.card_color),
            title=ft.Text(s.update_install_now),
            content=ft.Text(s.update_install_now_confirm, width=420),
            actions=[ft.TextButton(s.btn_cancel, on_click=lambda e: self._page.pop_dialog()),
                     ft.TextButton(s.update_install_now, on_click=confirm)],
        ))
