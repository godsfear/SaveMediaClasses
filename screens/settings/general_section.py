"""
Общие настройки: сеть, загрузчики, URL инструментов, история, язык.

Push-модель: каждое поле пишет в state сразу (ui_utils.bind_field). Виджеты
регистрируются в экране (target — ThemeTarget + I18nTarget), как ColorRow.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import flet as ft

from config import COOKIE_BROWSERS, hex_to_flet, normalize_proxy, safe_str
from events import CookiesChangedEvent, LanguageChangedEvent, SettingsChangedEvent
from i18n import Locale, Strings
from screens.widgets.common import collapsible, section_card, subsection
from ui_utils import bind_field

if TYPE_CHECKING:
    from events import EventBus
    from managers.download_orchestrator import DownloadOrchestrator
    from managers.history_service import HistoryService
    from state import AppState


def _fmt_size(num: int, s: Strings) -> str:
    """Размер в байтах → читаемая строка; единицы — из перевода (size_units)."""
    units = s.size_units.split()
    if len(units) != 5:
        units = ["B", "KB", "MB", "GB", "TB"]
    size = float(num)
    for i, unit in enumerate(units):
        if size < 1024 or i == len(units) - 1:
            return f"{int(size)} {unit}" if i == 0 else f"{size:.1f} {unit}"
        size /= 1024
    return f"{int(num)} {units[0]}"


def _field(target, s: Strings, label_key: str) -> ft.TextField:
    return target.register_i18n(target.register_accents(ft.TextField(
        label=getattr(s, label_key), border_radius=8, focused_border_color=ft.Colors.BLUE,
    )), label=label_key)


def _header(target, s: Strings, key: str, size: int = 14,
            weight: ft.FontWeight = ft.FontWeight.BOLD) -> ft.Text:
    return target.register_i18n(target.register_headers(ft.Text(
        getattr(s, key), size=size, weight=weight, color=ft.Colors.CYAN_400)), value=key)


def _muted_header(target, s: Strings, key: str) -> ft.Text:
    """Подзаголовок свёрнутого списка URL (серый, не как заголовки)."""
    return target.register_i18n(target.register_muted_text(ft.Text(
        getattr(s, key), size=12, weight=ft.FontWeight.W_500, color=ft.Colors.GREY_400)),
        value=key)


class GeneralSettings:

    def __init__(self, target, page: ft.Page, state: "AppState", bus: "EventBus",
                 downloads: "DownloadOrchestrator", history: "HistoryService",
                 safe_update: Callable[[], None], s: Strings) -> None:
        self._page        = page
        self._state       = state
        self._bus         = bus
        self._downloads   = downloads
        self._history     = history
        self._safe_update = safe_update
        self._s           = s
        self._build(target)
        self._bind_fields()

    # ── Виджеты ───────────────────────────────────────────────────────────────

    def _build(self, t) -> None:
        s = self._s
        self.proxy_input   = _field(t, s, "proxy_label")
        self.yt_args_input = _field(t, s, "yt_args_label")

        def switch(key: str) -> ft.Switch:
            return t.register_i18n(t.register_switches(
                ft.Switch(label=getattr(s, key), active_color=ft.Colors.GREEN)), label=key)

        # Без подписи: она у поля рядом; подсказка — для мыши и экранного диктора.
        self.yt_args_switch = t.register_i18n(t.register_switches(
            ft.Switch(tooltip=s.yt_args_label, active_color=ft.Colors.GREEN)),
            tooltip="yt_args_label")
        self.yt_args_input.expand = True
        self.clean_titles_switch   = switch("switch_clean")
        self.playlist_switch       = switch("switch_playlist")
        self.embed_metadata_switch = switch("switch_metadata")
        self.save_to_source_switch = switch("switch_source")
        # Уведомления о завершении (показываются при свёрнутом/неактивном окне).
        self.notify_switch         = switch("notify_label")

        def dropdown(key: str, **kw) -> ft.Dropdown:
            return t.register_i18n(t.register_accents(ft.Dropdown(
                label=getattr(s, key), border_radius=8,
                focused_border_color=ft.Colors.BLUE, **kw)), label=key)

        # Лимит одновременных загрузок: применяется на лету (менеджер читает
        # state динамически, ожидающие задачи перепроверяют слоты по событию).
        self.max_parallel_dropdown = dropdown(
            "max_parallel_label", width=220, options=self._max_parallel_options(),
            value=str(self._state.max_parallel), on_select=self._on_max_parallel_change)
        # Пункты — из единого реестра COOKIE_BROWSERS (он же у главного экрана).
        self.cookies_browser_dropdown = dropdown(
            "cookies_label",
            options=[ft.dropdown.Option(code, getattr(s, label_key))
                     for code, label_key in COOKIE_BROWSERS],
            on_select=self._on_browser_dropdown_change)
        # Срок хранения истории; чистка — при старте и при смене значения.
        self.history_keep_dropdown = dropdown(
            "history_keep_label", width=220, options=self._history_keep_options(s),
            value=str(self._state.history_keep_days), on_select=self._on_history_keep_change)
        self.language_dropdown = dropdown(
            "language_label", width=220,
            options=[ft.dropdown.Option(code, name) for code, name in Locale.available()],
            value=self._state.language, on_select=self._on_language_change)

        self.yt_api_input          = _field(t, s, "url_yt_api")
        self.yt_download_input     = _field(t, s, "url_yt_download")
        self.deno_release_input    = _field(t, s, "url_deno_release")
        self.ffmpeg_version_input  = _field(t, s, "url_ffmpeg_version")
        self.ffmpeg_download_input = _field(t, s, "url_ffmpeg_download")
        self.aria2_release_input   = _field(t, s, "url_aria2_release")

        # Ручная очистка временных папок загрузчиков (см. _clean_temp).
        self.aria2_clean_btn = t.register_buttons(ft.Button(
            content=ft.Row([
                t.register_button_texts(ft.Icon(ft.Icons.CLEANING_SERVICES_OUTLINED, size=18)),
                t.register_i18n(t.register_button_texts(ft.Text(s.btn_clean_temp)),
                                value="btn_clean_temp"),
            ], tight=True, spacing=8),
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8)),
            on_click=self._clean_temp,
        ))

        ytdlp = subsection(
            t,
            _header(t, s, "section_ytdlp", 13, ft.FontWeight.W_600),
            ft.Row([self.yt_args_switch, self.yt_args_input]),
            ft.Column([self.clean_titles_switch, self.playlist_switch,
                       self.embed_metadata_switch, self.save_to_source_switch], spacing=10),
            collapsible(_muted_header(t, s, "section_ytdlp_urls"),
                        self.yt_api_input, self.yt_download_input))
        # Раздел aria2c — по образцу yt-dlp (заголовок + действие + свёрнутые
        # URL). Версия/обновление инструмента — в карточке зависимостей.
        aria2 = subsection(
            t,
            _header(t, s, "section_aria2", 13, ft.FontWeight.W_600),
            ft.Row([self.aria2_clean_btn], alignment=ft.MainAxisAlignment.START),
            collapsible(_muted_header(t, s, "section_aria2_urls"), self.aria2_release_input))

        self.card_net = section_card(t, _header(t, s, "section_network"), self.proxy_input)
        self.card_downloaders = section_card(
            t,
            _header(t, s, "section_downloaders"),
            self.max_parallel_dropdown,
            _header(t, s, "section_cookies", 13, ft.FontWeight.W_600),
            self.cookies_browser_dropdown,
            ytdlp, aria2)
        # URL зависимостей — в карточке панели инструментов (её собирает экран).
        self.deps_urls = collapsible(_muted_header(t, s, "section_deps_urls"),
                                     self.deno_release_input,
                                     self.ffmpeg_version_input, self.ffmpeg_download_input)
        self.card_history = section_card(t, _header(t, s, "section_history"),
                                         self.history_keep_dropdown)
        self.card_appearance = section_card(t, _header(t, s, "section_appearance"),
                                            self.language_dropdown, self.notify_switch)

    # ── Синхронизация с state ─────────────────────────────────────────────────

    def sync_from_state(self) -> None:
        s = self._state
        p = s.ytdlp.parameters
        self.proxy_input.value              = s.proxy_address
        self.max_parallel_dropdown.value    = str(s.max_parallel)
        self.history_keep_dropdown.value    = str(s.history_keep_days)
        self.notify_switch.value            = s.notify_on_complete
        self.yt_args_switch.value           = p.extra_args.state
        self.yt_args_input.value            = p.extra_args.value
        self.yt_args_input.disabled         = not p.extra_args.state
        self.clean_titles_switch.value      = p.clean_titles.state
        self.playlist_switch.value          = p.playlist.state
        self.embed_metadata_switch.value    = p.embed_metadata.state
        self.save_to_source_switch.value    = p.save_to_source.state
        self.cookies_browser_dropdown.value = p.cookies.browser
        self.yt_api_input.value             = s.ytdlp.version_url
        self.yt_download_input.value        = s.ytdlp.download_url
        self.deno_release_input.value       = s.deno.release_url
        self.ffmpeg_version_input.value     = s.ffmpeg.version_url
        self.ffmpeg_download_input.value    = s.ffmpeg.download_url
        self.aria2_release_input.value      = s.aria2c.release_url
        self.language_dropdown.value        = s.language

    def _bind_fields(self) -> None:
        """Push-модель: каждое поле пишет в state сразу (см. ui_utils.bind_field)."""
        s = self._state
        p = lambda: s.ytdlp.parameters      # noqa: E731 — свежая ссылка на каждый ввод
        emit = lambda: self._bus.emit(SettingsChangedEvent())   # noqa: E731
        self.proxy_input.on_change = lambda _e: self._commit_proxy(show_error=False)
        self.proxy_input.on_blur   = lambda _e: self._commit_proxy(show_error=True)
        self._proxy_enabled_seen = s.proxy_enabled
        self._unsubscribe_proxy = self._bus.on(SettingsChangedEvent, self._on_settings_changed)
        for control, commit in (
            (self.yt_args_switch,        self._set_yt_args_enabled),
            (self.yt_args_input,         lambda v: setattr(p().extra_args, "value", safe_str(v))),
            (self.clean_titles_switch,   lambda v: setattr(p().clean_titles, "state", bool(v))),
            (self.playlist_switch,       lambda v: setattr(p().playlist, "state", bool(v))),
            (self.embed_metadata_switch, lambda v: setattr(p().embed_metadata, "state", bool(v))),
            (self.save_to_source_switch, lambda v: setattr(p().save_to_source, "state", bool(v))),
            (self.notify_switch,         lambda v: setattr(s, "notify_on_complete", bool(v))),
            (self.yt_api_input,          lambda v: setattr(s.ytdlp, "version_url", safe_str(v).strip())),
            (self.yt_download_input,     lambda v: setattr(s.ytdlp, "download_url", safe_str(v).strip())),
            (self.deno_release_input,    lambda v: setattr(s.deno, "release_url", safe_str(v).strip())),
            (self.ffmpeg_version_input,  lambda v: setattr(s.ffmpeg, "version_url", safe_str(v).strip())),
            (self.ffmpeg_download_input, lambda v: setattr(s.ffmpeg, "download_url", safe_str(v).strip())),
            (self.aria2_release_input,   lambda v: setattr(s.aria2c, "release_url", safe_str(v).strip())),
        ):
            bind_field(control, commit, emit)

    def _set_yt_args_enabled(self, enabled) -> None:
        self._state.ytdlp.parameters.extra_args.state = bool(enabled)
        self.yt_args_input.disabled = not enabled
        self._safe_update()

    def _validate_proxy_field(self, show_error: bool = True) -> str | None:
        """Нормализованный адрес из поля или None — не годится. Пустой допустим,
        только пока прокси выключен: включённый прокси без адреса молча пустил
        бы трафик мимо него. Ошибку под полем показываем при уходе из поля
        (show_error), а не на каждую букву набора; верный ввод её снимает."""
        try:
            proxy = normalize_proxy(self.proxy_input.value)
            error = (self._s.proxy_required
                     if not proxy and self._state.proxy_enabled else None)
        except ValueError:
            proxy, error = "", self._s.proxy_invalid
        if (show_error or error is None) and self.proxy_input.error != error:
            self.proxy_input.error = error
            self._safe_update()
        return None if error else proxy

    def _commit_proxy(self, show_error: bool) -> None:
        proxy = self._validate_proxy_field(show_error)
        if proxy is not None and proxy != self._state.proxy_address:   # негодный в state не идёт
            self._state.proxy_address = proxy
            self._bus.emit(SettingsChangedEvent())

    def sync_proxy_field(self) -> None:
        """Поле показывает адрес, который реально используется: брошенный
        негодный ввод (в state он не попал) при возврате на экран сменяется
        адресом из state."""
        self.proxy_input.value = self._state.proxy_address
        self._validate_proxy_field(show_error=True)

    def _on_settings_changed(self, _e) -> None:
        """Прокси включили или выключили (переключатель в шапке): то, что в поле,
        оценивается заново — пустое при выключенном допустимо и попадает в
        state, а не остаётся там прежним «стёртым» адресом."""
        if self._state.proxy_enabled != self._proxy_enabled_seen:
            self._proxy_enabled_seen = self._state.proxy_enabled
            self._commit_proxy(show_error=True)

    # ── Язык ──────────────────────────────────────────────────────────────────

    def rebuild_for_language(self, s: Strings) -> None:
        """Пункты дропдаунов: их тексты зависят от значений/реестров."""
        self._s = s
        self.history_keep_dropdown.options = self._history_keep_options(s)
        if self.proxy_input.error:          # показанная ошибка — на новом языке
            self._validate_proxy_field(show_error=True)
        for opt, (_code, label_key) in zip(self.cookies_browser_dropdown.options,
                                           COOKIE_BROWSERS):
            opt.text = getattr(s, label_key)

    # ── Обработчики ───────────────────────────────────────────────────────────

    def _history_keep_options(self, s: Strings) -> list:
        """«Всегда» + стандартные сроки + текущее значение (если задано вручную)."""
        days = sorted({30, 90, 180, 365, self._state.history_keep_days} - {0})
        return [ft.dropdown.Option("0", s.history_keep_forever)] + [
            ft.dropdown.Option(str(d), s.fmt("history_keep_n_days", n=d)) for d in days
        ]

    def _on_history_keep_change(self, _) -> None:
        keep = self.history_keep_dropdown.value
        if keep is None or not str(keep).isdigit():
            return
        keep = max(0, int(keep))
        doomed = self._history.count_older_than(keep)
        if not doomed:
            self._apply_history_keep(keep)
            return
        # Сокращение срока удаляет записи безвозвратно — сначала спросить.
        s = self._s

        def confirm(_e) -> None:
            self._page.pop_dialog()
            self._apply_history_keep(keep)

        def cancel(_e) -> None:
            self._page.pop_dialog()
            self.history_keep_dropdown.value = str(self._state.history_keep_days)
            self._safe_update()

        self._page.show_dialog(ft.AlertDialog(
            modal=True, title=ft.Text(s.history_keep_label),
            content=ft.Text(s.fmt("history_shorten_confirm", n=doomed)),
            bgcolor=hex_to_flet(self._state.theme.card_color),
            actions=[
                ft.TextButton(s.btn_cancel, on_click=cancel),
                ft.TextButton(s.btn_history_shorten, on_click=confirm),
            ],
        ))

    def _apply_history_keep(self, keep: int) -> None:
        self._state.history_keep_days = keep
        # Применяем сразу: старые финальные записи удаляются, не дожидаясь рестарта.
        self._history.purge_older_than(keep)
        self._bus.emit(SettingsChangedEvent())
        self._safe_update()

    def _max_parallel_options(self) -> list:
        """1..10 + текущее значение из конфига (если задано больше вручную)."""
        values = sorted({*range(1, 11), self._state.max_parallel})
        return [ft.dropdown.Option(str(v)) for v in values]

    def _on_max_parallel_change(self, _) -> None:
        parallel = self.max_parallel_dropdown.value
        if parallel and str(parallel).isdigit():
            self._state.max_parallel = max(1, int(parallel))
        self._bus.emit(SettingsChangedEvent())
        self._safe_update()

    def _on_browser_dropdown_change(self, _) -> None:
        cookies = self._state.ytdlp.parameters.cookies
        cookies.browser = safe_str(self.cookies_browser_dropdown.value)
        if not cookies.browser or cookies.browser == "none":
            # Снять браузер — значит не отправлять куки: «включено» не должно
            # само ожить при следующем выборе браузера.
            cookies.state = False
        self._bus.emit(SettingsChangedEvent())
        self._bus.emit(CookiesChangedEvent())
        self._safe_update()

    def _on_language_change(self, _) -> None:
        self._state.language = Locale.resolve_language(
            safe_str(self.language_dropdown.value) or Locale.default_language())
        self._bus.emit(SettingsChangedEvent())
        self._bus.emit(LanguageChangedEvent())

    def _clean_temp(self, _) -> None:
        """Спросить подтверждение и удалить брошенные временные папки (кроме активных загрузок)."""
        s = self._s

        async def do_clean(_e) -> None:
            self._page.pop_dialog()
            self.aria2_clean_btn.disabled = True          # идёт очистка
            self._safe_update()
            try:
                removed, freed = await self._downloads.clean_temp()
            finally:
                self.aria2_clean_btn.disabled = False
                self._safe_update()
            msg = (s.fmt("clean_temp_result", n=removed, size=_fmt_size(freed, s))
                   if removed else s.clean_temp_empty)
            self._page.show_dialog(ft.AlertDialog(
                modal=True, title=ft.Text(s.btn_clean_temp), content=ft.Text(msg),
                bgcolor=hex_to_flet(self._state.theme.card_color),
                actions=[ft.TextButton(s.btn_close, on_click=lambda e: self._page.pop_dialog())],
            ))
            self._safe_update()

        self._page.show_dialog(ft.AlertDialog(
            modal=True, title=ft.Text(s.btn_clean_temp),
            content=ft.Text(s.clean_temp_confirm),
            bgcolor=hex_to_flet(self._state.theme.card_color),
            actions=[
                ft.TextButton(s.btn_cancel,     on_click=lambda e: self._page.pop_dialog()),
                ft.TextButton(s.btn_clean_temp, on_click=do_clean),
            ],
        ))
