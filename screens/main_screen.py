import asyncio
from typing import Dict

import flet as ft

from app_logging import get_logger
from config import (
    safe_str, hex_to_flet, ThemeConfig, parse_url_lines, COOKIE_BROWSERS,
)
from ui_utils import bind_field, fmt_ts, open_path
from controllers.i18n_target import I18nTarget
from controllers.theme_target import ThemeTarget
from events import (
    DownloadAcceptedEvent,
    DownloadProgressEvent,
    DownloadPostprocessingEvent,
    DownloadCompletedEvent,
    DownloadCancelledEvent,
    DownloadPausedEvent,
    DownloadResumedEvent,
    ToolsCheckedEvent,
    ToolsRestoredEvent,
    StatusMessageEvent,
    ClipboardUrlEvent,
    CookiesChangedEvent,
    DownloadPathChangedEvent,
    SettingsChangedEvent,
    ThumbnailReadyEvent,
    AppClosingEvent,
)
from i18n import Locale, Strings
from managers.download_orchestrator import SubmitOutcome
from services import Services
from managers.providers import PROVIDERS

# Варианты в дропдауне: "auto" (выбор по ссылке) + ключи единого реестра провайдеров.
_TOOL_OPTIONS = ("auto", *PROVIDERS)

# Ключ браузера → i18n-ключ имени (единый реестр в config.COOKIE_BROWSERS).
_COOKIE_LABEL_KEYS = dict(COOKIE_BROWSERS)


class DownloadCard:
    """Карточка одной загрузки. Только отрисовка — никакой логики.

    Цвета берутся из активной ThemeConfig; apply_theme() позволяет перекрасить
    живую карточку при смене темы/режима."""

    def __init__(self, task_id: str, title: str, on_cancel, s: Strings, t: ThemeConfig,
                 on_pause=None) -> None:
        self.task_id   = task_id
        self._s        = s
        self._t        = t
        self._pct_text = ft.Text("0%", size=11, color=hex_to_flet(t.text_secondary_color),
                                 width=36, text_align=ft.TextAlign.RIGHT)
        self._bar      = ft.ProgressBar(value=0.0, color=hex_to_flet(t.progress_color),
                                        bgcolor=hex_to_flet(t.border_color), expand=True)
        # Имя загрузки — фиксированная строка (не затирается прогрессом).
        self._title    = ft.Text(self._short(title), size=12, weight=ft.FontWeight.W_500,
                                 color=hex_to_flet(t.text_color),
                                 expand=True, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS)
        # Детали (скорость/ETA, «готово», «отменено») — отдельная строка под баром.
        self._status   = ft.Text("", size=11,
                                 color=hex_to_flet(t.text_secondary_color),
                                 no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS)
        # Кнопка pause/resume — только если провайдер это умеет (aria2c).
        self._pause_btn = None
        if on_pause is not None:
            self._pause_btn = ft.IconButton(
                icon=ft.Icons.PAUSE_ROUNDED, icon_color=hex_to_flet(t.text_secondary_color),
                icon_size=16, tooltip=s.btn_pause, on_click=lambda _: on_pause(),
            )
        self._cancel_btn = ft.IconButton(
            icon=ft.Icons.CLOSE_ROUNDED, icon_color=hex_to_flet(t.status_error_color),
            icon_size=16, tooltip=s.btn_clear, on_click=on_cancel
        )
        top_row = [self._title] + ([self._pause_btn] if self._pause_btn else []) + [self._cancel_btn]
        self.container = ft.Container(
            content=ft.Column([
                ft.Row(top_row,
                       alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Row([self._bar, self._pct_text],
                       vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=8),
                self._status,
            ], spacing=4, tight=True),
            bgcolor=hex_to_flet(t.surface_color),
            border=ft.Border.all(1, hex_to_flet(t.border_color)),
            border_radius=6,
            padding=ft.Padding(left=10, right=4, top=8, bottom=8),
        )

    @staticmethod
    def _short(url: str) -> str:
        return url if len(url) <= 60 else url[:57] + "..."

    def apply_theme(self, t: ThemeConfig) -> None:
        """Перекрасить статичные элементы карточки под новую тему."""
        self._t = t
        self.container.bgcolor = hex_to_flet(t.surface_color)
        self.container.border  = ft.Border.all(1, hex_to_flet(t.border_color))
        self._bar.bgcolor      = hex_to_flet(t.border_color)
        self._title.color      = hex_to_flet(t.text_color)
        self._status.color     = hex_to_flet(t.text_secondary_color)
        self._pct_text.color   = hex_to_flet(t.text_secondary_color)
        self._cancel_btn.icon_color = hex_to_flet(t.status_error_color)
        if self._pause_btn:
            self._pause_btn.icon_color = hex_to_flet(t.text_secondary_color)

    def set_progress(self, pct: float, status: str) -> None:
        self._bar.value      = pct
        self._bar.color      = hex_to_flet(self._t.progress_color)
        self._pct_text.value = f"{int(pct * 100)}%"
        self._status.value   = status

    def set_paused(self, paused: bool) -> None:
        """Переключить вид карточки и кнопку pause↔resume."""
        if not self._pause_btn:
            return
        self._pause_btn.icon    = ft.Icons.PLAY_ARROW_ROUNDED if paused else ft.Icons.PAUSE_ROUNDED
        self._pause_btn.tooltip = self._s.btn_resume if paused else self._s.btn_pause
        if paused:
            self._bar.color    = hex_to_flet(self._t.status_warning_color)
            self._status.value = self._s.status_paused
        # При снятии паузы цвет/статус вернёт следующий set_progress.

    def set_postprocessing(self) -> None:
        self._bar.value      = None
        self._bar.color      = hex_to_flet(self._t.status_running_color)
        self._pct_text.value = "..."
        self._status.value   = self._s.status_postprocessing

    def set_done(self, success: bool, message: str) -> None:
        self._bar.value          = 1.0 if success else 0.0
        self._bar.color          = hex_to_flet(
            self._t.status_ok_color if success else self._t.status_error_color)
        self._pct_text.value     = "100%" if success else "✗"
        self._status.value       = message
        self._cancel_btn.visible = False
        if self._pause_btn: self._pause_btn.visible = False

    def set_cancelled(self) -> None:
        self._bar.value          = 0.0
        self._bar.color          = hex_to_flet(self._t.status_warning_color)
        self._pct_text.value     = "—"
        self._status.value       = self._s.status_cancelled
        self._cancel_btn.visible = False
        if self._pause_btn: self._pause_btn.visible = False

    def set_thumbnail(self, data: bytes) -> None:
        import base64 as _b64
        b64str = "data:image/jpeg;base64," + _b64.b64encode(data).decode()
        img = ft.Container(
            width=96, height=54, border_radius=4,
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            content=ft.Image(src=b64str, width=96, height=54, fit=ft.BoxFit.COVER),
        )
        inner = self.container.content
        self.container.content = ft.Row(
            [img, ft.Column(inner.controls, spacing=4, tight=True, expand=True)],
            spacing=10, vertical_alignment=ft.CrossAxisAlignment.START,
        )


class MainScreen(ThemeTarget, I18nTarget):

    def __init__(self, page: ft.Page, svc: Services) -> None:
        super().__init__()
        self._page        = page
        self._paths       = svc.paths
        self._safe_update = svc.safe_update
        self._state       = svc.state
        self._dm          = svc.dm
        self._bus         = svc.bus
        self._downloads   = svc.downloads   # решения о запуске — у оркестратора
        self._log         = get_logger("app")

        self._cards: Dict[str, DownloadCard] = {}

        self._subscribe()
        self._build_widgets()
        self._build_layout()

    def _s(self) -> Strings:
        return Locale.load(self._state.language)

    # ── Подписка на шину ──────────────────────────────────────────────────────

    def _subscribe(self) -> None:
        self._unsubs = [
            # Оркестратор принял задачу — рисуем карточку.
            self._bus.on(DownloadAcceptedEvent,       self._on_accepted),
            self._bus.on(DownloadProgressEvent,       self._on_progress),
            self._bus.on(DownloadPostprocessingEvent, self._on_postprocessing),
            self._bus.on(DownloadCompletedEvent,      self._on_completed),
            self._bus.on(DownloadCancelledEvent,      self._on_cancelled),
            # Пауза/возобновление (кнопка карточки или история) — вид карточки.
            self._bus.on(DownloadPausedEvent,         self._on_paused),
            self._bus.on(DownloadResumedEvent,        self._on_resumed),
            self._bus.on(ToolsCheckedEvent,           self._on_tools_checked),
            self._bus.on(ToolsRestoredEvent,          self._on_tools_checked),   # статус из кэша
            self._bus.on(CookiesChangedEvent,         self._on_cookies_changed),
            self._bus.on(DownloadPathChangedEvent,    self._on_path_changed),
            # Лимит параллельных мог измениться в настройках — переоценить кнопку.
            self._bus.on(SettingsChangedEvent,        lambda e: self._update_download_btn()),
            self._bus.on(ThumbnailReadyEvent,         self._on_thumbnail_ready),
            self._bus.on(ClipboardUrlEvent,           self._on_clipboard_urls),
            self._bus.on(AppClosingEvent,             lambda e: self.dispose()),
        ]

    def dispose(self) -> None:
        """Отписаться от всех событий шины. Вызывать при пересоздании экрана."""
        for unsub in getattr(self, "_unsubs", []):
            unsub()

    # ── Обработчики событий ───────────────────────────────────────────────────

    def _on_accepted(self, e: DownloadAcceptedEvent) -> None:
        """Оркестратор поставил задачу — показать карточку загрузки."""
        self._add_card(e.task_id, e.title, pausable=e.pausable)
        self._update_download_btn()
        self._safe_update()

    def _on_paused(self, e: DownloadPausedEvent) -> None:
        card = self._cards.get(e.task_id)
        if card:
            card.set_paused(True)
            # Через тот же интервал, что при завершении, карточка уезжает в историю.
            self._page.run_task(self._close_paused_card_after_delay, e.task_id)
            self._safe_update()

    def _on_resumed(self, e: DownloadResumedEvent) -> None:
        card = self._cards.get(e.task_id)
        if card:
            card.set_paused(False)
            self._safe_update()

    def _on_progress(self, e: DownloadProgressEvent) -> None:
        card = self._cards.get(e.task_id)
        if card:
            card.set_progress(e.pct, e.status)
            self._safe_update()

    def _on_postprocessing(self, e: DownloadPostprocessingEvent) -> None:
        card = self._cards.get(e.task_id)
        if card:
            card.set_postprocessing()
            self._safe_update()

    def _on_completed(self, e: DownloadCompletedEvent) -> None:
        card = self._cards.get(e.task_id)
        if card:
            s = self._s()
            if e.success:
                msg = s.download_completed
            elif e.error_kind == "youtube_auth_required":
                msg = s.download_error_youtube_auth
            elif e.error_detail:
                msg = s.fmt("download_error_os", detail=e.error_detail)
            else:
                msg = s.fmt("download_error_code", code=e.error_code or 1)
            card.set_done(e.success, msg)
            self._safe_update()
            self._page.run_task(self._remove_card_after_delay, e.task_id)
        # При ошибке подсказываем проверить выбор загрузчика (ссылка могла уйти
        # не тому инструменту — особенно в auto).
        if not e.success:
            hint = (
                self._s().download_error_youtube_auth
                if e.error_kind == "youtube_auth_required"
                else self._s().err_check_downloader
            )
            self._show_status(hint, "warning")

    def _on_cancelled(self, e: DownloadCancelledEvent) -> None:
        card = self._cards.get(e.task_id)
        if card:
            card.set_cancelled()
            self._safe_update()
            self._page.run_task(self._remove_card_after_delay, e.task_id)

    def _on_tools_checked(self, e: ToolsCheckedEvent | ToolsRestoredEvent) -> None:
        s = self._s()
        if e.needs_update:
            self._show_status(s.status_tools_update, "warning")
        else:
            self._show_status(s.status_tools_ok, "ok")

    def _on_cookies_changed(self, _e: CookiesChangedEvent) -> None:
        self.update_cookies_ui()
        self._safe_update()

    def _on_path_changed(self, _e: DownloadPathChangedEvent) -> None:
        self.update_folder_ui()
        self._safe_update()

    def _on_thumbnail_ready(self, e: ThumbnailReadyEvent) -> None:
        card = self._cards.get(e.task_id)
        if card:
            card.set_thumbnail(e.data)
            self._safe_update()

    def _on_clipboard_urls(self, e: ClipboardUrlEvent) -> None:
        """Слежение за буфером поймало ссылки — дописать новые строками в поле.
        Загрузка НЕ стартует сама: запуск остаётся за пользователем."""
        existing = parse_url_lines(safe_str(self.url_input.value))
        fresh = [u for u in e.urls if u not in existing]
        if not fresh:
            return
        self.url_input.value = "\n".join(existing + fresh)
        self._on_url_change(None)        # валидация рамки + safe_update
        self._show_status(self._s().clipboard_added, "info")

    # ── Метка папки загрузки: состояние выводится из state ────────────────────

    def update_folder_ui(self) -> None:
        """Привести метку папки в соответствие со state.download_path.

        Источник истины — state; виджет не трогает никто, кроме самого экрана.
        Вызывается при инициализации, по DownloadPathChangedEvent и при смене языка."""
        t = self._state.theme
        if self._state.download_path:
            self.folder_label.value = self._state.download_path
            self.folder_label.color = hex_to_flet(t.status_ok_color)
        else:
            self.folder_label.value = self._s().folder_not_selected
            self.folder_label.color = hex_to_flet(t.text_color)

    # ── Cookies-переключатель: состояние выводится из state ────────────────────

    def update_cookies_ui(self) -> None:
        """Привести переключатель cookies в соответствие с выбранным браузером.

        Источник истины — state (p.cookies.browser), а не виджет другого экрана.
        Вызывается при инициализации, по CookiesChangedEvent и при смене языка."""
        s       = self._s()
        browser = self._state.ytdlp.parameters.cookies.browser
        if not browser or browser == "none":
            self.cookies_enabled_switch.value    = False
            self._state.ytdlp.parameters.cookies.state = False   # браузер не выбран — нечего включать
            self.cookies_enabled_switch.disabled = True
            self.cookies_enabled_switch.label    = s.cookies_switch_off
        else:
            name_key     = _COOKIE_LABEL_KEYS.get(browser)
            browser_name = getattr(s, name_key, browser) if name_key else browser
            self.cookies_enabled_switch.disabled = False
            self.cookies_enabled_switch.label    = s.cookies_switch_on.format(browser=browser_name)

    async def _remove_card_after_delay(self, task_id: str) -> None:
        await asyncio.sleep(self._state.timeouts.card_fade)
        self._remove_card(task_id)

    # ── Виджеты ───────────────────────────────────────────────────────────────

    def _build_widgets(self) -> None:
        s = self._s()
        self.folder_label = ft.Text(
            s.folder_not_selected, color=ft.Colors.GREY_400, size=12,
            weight=ft.FontWeight.W_500, expand=True,
            no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS
        )
        url_clear_btn = self.register_icon_buttons(ft.IconButton(
            icon=ft.Icons.CANCEL_ROUNDED, icon_color=ft.Colors.GREY_500,
            icon_size=18, tooltip=s.btn_clear,
            on_click=lambda _: [
                setattr(self.url_input, "value", ""),
                self._on_url_change(None),
            ]
        ))
        self.register_i18n(url_clear_btn, tooltip="btn_clear")
        # Поле принимает НЕСКОЛЬКО ссылок — по одной на строку (вставка пачки,
        # Shift+Enter — новая строка, Enter — запуск). Поле растёт до 4 строк.
        self.url_input = self.register_accents(ft.TextField(
            label=s.url_label,
            hint_text=s.url_hint,
            expand=True, border_radius=8,
            multiline=True, min_lines=1, max_lines=4, shift_enter=True,
            focused_border_color=ft.Colors.BLUE,
            on_change=self._on_url_change,
            on_submit=self._on_download_click,
            suffix=url_clear_btn,
        ))
        self.register_i18n(self.url_input, label="url_label", hint_text="url_hint")
        # Добавление локальных файлов-заданий (.torrent / .metalink) — замена
        # drag&drop: Flet не принимает OS-перетаскивание файлов на окно.
        self._file_picker = ft.FilePicker()
        self.add_files_btn = self.register_icon_buttons(ft.IconButton(
            icon=ft.Icons.ATTACH_FILE_ROUNDED, icon_color=ft.Colors.GREY_500,
            icon_size=18, tooltip=s.btn_add_files,
            on_click=self._pick_task_files,
        ))
        self.register_i18n(self.add_files_btn, tooltip="btn_add_files")
        # Выбор загрузчика для текущей ссылки: yt-dlp (медиа-сайты) или aria2c
        # (прямые файловые ссылки). Стоит справа от поля URL; выбор запоминается.
        self.downloader_dropdown = self.register_accents(ft.Dropdown(
            label=s.downloader_label,
            border_radius=8, width=130,
            focused_border_color=ft.Colors.BLUE,
            options=[ft.dropdown.Option(key) for key in _TOOL_OPTIONS],
            value=self._state.download_tool,
            on_select=self._on_downloader_change,
        ))
        self.register_i18n(self.downloader_dropdown, label="downloader_label")
        # Пресет качества видео (yt-dlp). При «Только аудио» не участвует —
        # дропдаун блокируется обработчиком переключателя.
        self.quality_dropdown = self.register_accents(ft.Dropdown(
            label=s.quality_label,
            border_radius=8, width=130,
            focused_border_color=ft.Colors.BLUE,
            options=self._quality_options(s),
            value=self._state.ytdlp.parameters.quality.value,
            on_select=self._on_quality_change,
        ))
        self.register_i18n(self.quality_dropdown, label="quality_label")
        # Субтитры (yt-dlp): без / язык из локализации / автоматические / все.
        # Список языков знать заранее не нужно — yt-dlp пересекает запрошенное
        # с доступным, отсутствующие пропускаются без ошибки.
        self.subtitles_dropdown = self.register_accents(ft.Dropdown(
            label=s.subs_label,
            border_radius=8, width=160,
            focused_border_color=ft.Colors.BLUE,
            options=self._subs_options(s),
            value=self._state.ytdlp.parameters.subtitles.value,
            on_select=self._on_subtitles_change,
        ))
        self.register_i18n(self.subtitles_dropdown, label="subs_label")
        self.audio_only_switch      = self.register_switches(ft.Switch(
            label=s.switch_audio_only, active_color=ft.Colors.GREEN,
            on_change=self._on_audio_only_change,
        ))
        self.register_i18n(self.audio_only_switch, label="switch_audio_only")
        self.cookies_enabled_switch = self.register_switches(ft.Switch(label=s.switch_cookies,    active_color=ft.Colors.GREEN, value=False))
        bind_field(self.cookies_enabled_switch,
                   lambda v: setattr(self._state.ytdlp.parameters.cookies, "state", bool(v)),
                   lambda: self._bus.emit(SettingsChangedEvent()))

        self._btn_icon = self.register_button_texts(ft.Icon(ft.Icons.DOWNLOAD_ROUNDED, color=ft.Colors.WHITE))
        self._btn_text = self.register_i18n(
            self.register_button_texts(ft.Text(s.btn_download, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD)),
            value="btn_download")
        self.download_btn = self.register_buttons(ft.Button(
            content=ft.Row([self._btn_icon, self._btn_text], tight=True, spacing=8),
            bgcolor=ft.Colors.GREEN, tooltip=s.btn_download_tooltip,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8), elevation=0),
            on_click=self._on_download_click
        ))

        self._cards_column = ft.Column(spacing=6)
        self.header_folder = self.register_headers(ft.Text(s.header_folder,   size=14, weight=ft.FontWeight.BOLD, color=ft.Colors.CYAN_400))
        self.header_main   = self.register_headers(ft.Text(s.header_download, size=14, weight=ft.FontWeight.BOLD, color=ft.Colors.CYAN_400))
        self.header_queue  = self.register_headers(ft.Text(s.header_queue,    size=14, weight=ft.FontWeight.BOLD, color=ft.Colors.CYAN_400))
        self.register_i18n(self.header_folder, value="header_folder")
        self.register_i18n(self.header_main,   value="header_download")
        self.register_i18n(self.header_queue,  value="header_queue")
        self._log_btn = self.register_icon_buttons(ft.IconButton(
            icon=ft.Icons.RECEIPT_LONG_ROUNDED, icon_color=ft.Colors.GREY_500,
            icon_size=18, tooltip=s.btn_open_log,
            on_click=lambda _: open_path(str(self._paths.log_file))
        ))
        self.register_i18n(self._log_btn, tooltip="btn_open_log")

    def _build_layout(self) -> None:
        self.folder_card = self.register_cards(ft.Container(
            content=ft.Column([
                self.header_folder,
                ft.Row([self.folder_label], vertical_alignment=ft.CrossAxisAlignment.CENTER),
            ], spacing=8, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            bgcolor="#161616", border_radius=8, padding=15
        ))
        self.main_card = self.register_cards(ft.Container(
            content=ft.Column([
                self.header_main,
                ft.Row([self.url_input, self.add_files_btn,
                        self.downloader_dropdown, self.download_btn],
                       vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=10),
                # Сетка параметров: строка переключателей, под ней — строка
                # дропдаунов (не вперемешку — так ряды выровнены по типу контрола).
                ft.Column([
                    ft.Row([self.audio_only_switch, self.cookies_enabled_switch],
                           vertical_alignment=ft.CrossAxisAlignment.CENTER,
                           spacing=20, wrap=True),
                    ft.Row([self.quality_dropdown, self.subtitles_dropdown],
                           vertical_alignment=ft.CrossAxisAlignment.CENTER,
                           spacing=15, wrap=True),
                ], spacing=12)
            ], spacing=12, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            bgcolor="#161616", border_radius=8, padding=15
        ))
        self._queue_card = self.register_cards(ft.Container(
            content=ft.Column([
                ft.Row([self.header_queue, self._log_btn],
                       alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
                self._cards_column,
            ], spacing=10, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            bgcolor="#161616", border_radius=8, padding=15,
        ))
        self.layout = ft.Column([
            self.folder_card, self.main_card, self._queue_card,
        ], visible=True, expand=True, spacing=15,
           horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
           scroll=ft.ScrollMode.AUTO)

    # ── Синхронизация ─────────────────────────────────────────────────────────

    def sync_from_state(self) -> None:
        p = self._state.ytdlp.parameters
        self.audio_only_switch.value      = p.audio_only.state
        self.cookies_enabled_switch.value = p.cookies.state
        self.downloader_dropdown.value    = self._selected_tool()
        self.quality_dropdown.value       = p.quality.value
        self.quality_dropdown.disabled    = p.audio_only.state
        subs = p.subtitles.value
        self.subtitles_dropdown.value     = subs if subs in self._subs_option_keys() else "off"
        self.subtitles_dropdown.disabled  = p.audio_only.state
        self.update_folder_ui()

    # ── Выбор загрузчика ──────────────────────────────────────────────────────

    def _selected_tool(self) -> str:
        """Выбор в дропдауне ("auto"|"yt-dlp"|"aria2c"); неизвестное → "auto"."""
        tool = safe_str(self.downloader_dropdown.value) or self._state.download_tool
        return tool if tool in _TOOL_OPTIONS else "auto"

    def _on_downloader_change(self, _) -> None:
        self._state.download_tool = self._selected_tool()
        self._on_url_change(None)          # перепроверить URL под новый загрузчик
        self._bus.emit(SettingsChangedEvent())

    # ── Качество видео ────────────────────────────────────────────────────────

    def _quality_options(self, s: Strings) -> list:
        """Пункты дропдауна из карты пресетов; переводится только "best"."""
        return [
            ft.dropdown.Option(key, s.quality_best if key == "best" else key)
            for key in self._state.ytdlp.parameters.quality.presets
        ]

    def _on_quality_change(self, _) -> None:
        quality = safe_str(self.quality_dropdown.value)
        if quality in self._state.ytdlp.parameters.quality.presets:
            self._state.ytdlp.parameters.quality.value = quality
        self._bus.emit(SettingsChangedEvent())   # выбор запоминается сразу

    # ── Субтитры ──────────────────────────────────────────────────────────────

    def _subs_option_keys(self) -> list:
        """Ключи дропдауна: off + языки локализации + auto + all."""
        return ["off", *(code for code, _ in Locale.available()), "auto", "all"]

    def _subs_options(self, s: Strings) -> list:
        """Пункты дропдауна; языки подписываются их именами из locale-файлов."""
        names  = dict(Locale.available())
        labels = {"off": s.subs_off, "auto": s.subs_auto, "all": s.subs_all}
        return [
            ft.dropdown.Option(key, labels.get(key) or names.get(key, key))
            for key in self._subs_option_keys()
        ]

    def _on_subtitles_change(self, _) -> None:
        subs = safe_str(self.subtitles_dropdown.value)
        if subs in self._subs_option_keys():
            self._state.ytdlp.parameters.subtitles.value = subs
        self._bus.emit(SettingsChangedEvent())   # выбор запоминается сразу

    def _on_audio_only_change(self, _) -> None:
        audio = bool(self.audio_only_switch.value)
        self._state.ytdlp.parameters.audio_only.state = audio
        # В аудио не вшить ни качество видео, ни субтитры.
        self.quality_dropdown.disabled   = audio
        self.subtitles_dropdown.disabled = audio
        self._bus.emit(SettingsChangedEvent())
        self._safe_update()

    # ── Тема ─────────────────────────────────────────────────────────────────

    def apply_theme(self, t) -> None:
        """Применить ThemeConfig к виджетам экрана и живым карточкам загрузок."""
        super().apply_theme(t)
        # folder_label: text_color если путь не выбран, иначе «успех» (статус ok)
        self.folder_label.color = (
            hex_to_flet(t.status_ok_color) if self._state.download_path
            else hex_to_flet(t.text_color)
        )
        for card in self._cards.values():
            card.apply_theme(t)

    # ── Смена языка ───────────────────────────────────────────────────────────

    def rebuild_for_language(self) -> None:
        """Статичные тексты — по регистрации (apply_language); здесь только
        динамика: пункты дропдаунов и состояние-зависимые подписи.
        Отрисовку завершает общий safe_update() оркестратора в app.py."""
        s = self._s()
        self.apply_language(s)
        self.quality_dropdown.options   = self._quality_options(s)
        self.subtitles_dropdown.options = self._subs_options(s)
        self.update_cookies_ui()      # подпись зависит от выбранного браузера
        self._update_download_btn()   # tooltip зависит от занятости слотов
        self.update_folder_ui()       # текст зависит от выбранности папки

    # ── Валидация URL ─────────────────────────────────────────────────────────

    def _on_url_change(self, _) -> None:
        t    = self._state.theme
        sel  = self._selected_tool()
        urls = parse_url_lines(safe_str(self.url_input.value))
        if not urls:
            self.url_input.border_color = None
        elif all(self._downloads.is_valid_url(u, sel) for u in urls):
            self.url_input.border_color = hex_to_flet(t.status_ok_color)
        else:
            self.url_input.border_color = hex_to_flet(t.status_error_color)
        self._safe_update()

    # ── Нажатие «Скачать» ────────────────────────────────────────────────────

    def _on_download_click(self, _) -> None:
        s    = self._s()
        urls = parse_url_lines(safe_str(self.url_input.value))

        if not urls:
            self._show_status(s.err_url_empty, "error")
            return
        if len(urls) == 1:
            self._handle_outcome(self._downloads.submit(urls[0], self._selected_tool()),
                                 urls[0])
        else:
            self._submit_batch(urls)

    def _handle_outcome(self, outcome: SubmitOutcome, url: str) -> None:
        """Перевести исход оркестратора в реакцию UI (статус-бар/диалог/поле)."""
        s = self._s()
        if outcome.status == "started":
            self.url_input.value        = ""
            self.url_input.border_color = None
            self._safe_update()
        elif outcome.status == "invalid":
            self._show_status(s.err_url_invalid, "error")
            self.url_input.border_color = hex_to_flet(self._state.theme.status_error_color)
            self._safe_update()
        elif outcome.status == "at_capacity":
            self._show_status(s.fmt("err_max_parallel", n=self._dm.max_parallel), "warning")
        elif outcome.status == "already_active":
            self._show_status(s.err_already_active, "warning")
        elif outcome.status == "duplicate":
            # Эта ссылка уже была успешно загружена — спросить подтверждение.
            self._confirm_redownload(url, outcome.prev)
        elif outcome.status == "no_exe":
            self._show_status(
                s.fmt("status_tool_missing", tool=outcome.tool or "yt-dlp"), "warning")
        elif outcome.status == "proxy_unsupported":
            self._show_status(s.fmt("err_proxy_unsupported", tool=outcome.tool), "error")

    def _submit_batch(self, urls: list) -> None:
        """Пачка ссылок: запущенные строки убираются из поля, проблемные
        (невалидные/не влезшие в лимит) остаются на виду; итог — в статус-баре."""
        s = self._s()
        outcome = self._downloads.submit_batch(urls, self._selected_tool())
        started, leftover = outcome.started, outcome.leftover
        self.url_input.value = "\n".join(leftover)
        self._on_url_change(None)
        if started and not leftover:
            self._show_status(s.fmt("batch_started", n=started), "ok")
        elif outcome.proxy_refused_tool and not started:
            self._show_status(
                s.fmt("err_proxy_unsupported", tool=outcome.proxy_refused_tool), "error")
        elif started:
            self._show_status(s.fmt("batch_skipped", n=started, m=len(leftover)), "warning")
        else:
            self._show_status(s.err_url_invalid, "error")
        self._safe_update()

    # ── Добавление файлов-заданий (.torrent / .metalink) ─────────────────────

    async def _pick_task_files(self, _) -> None:
        """Мультивыбор локальных .torrent/.metalink — пути добавляются строками
        в поле URL (видно, что попадёт в очередь; запуск — кнопкой «Скачать»)."""
        s = self._s()
        files = await self._file_picker.pick_files(
            dialog_title=s.files_select_text,
            allow_multiple=True,
            allowed_extensions=["torrent", "metalink"],
        )
        paths = [f.path for f in (files or []) if getattr(f, "path", None)]
        if not paths:
            return
        lines = parse_url_lines(safe_str(self.url_input.value)) + paths
        self.url_input.value = "\n".join(dict.fromkeys(lines))
        self._on_url_change(None)

    def _confirm_redownload(self, url: str, prev) -> None:
        s    = self._s()
        when = fmt_ts(getattr(prev, "finished_at", None) or getattr(prev, "started_at", None), s)

        def proceed(_e) -> None:
            self._page.pop_dialog()
            self._handle_outcome(
                self._downloads.start_anyway(url, self._selected_tool()), url)

        self._page.show_dialog(ft.AlertDialog(
            modal=True,
            title=ft.Text(s.dup_warning_title),
            content=ft.Text(s.fmt("dup_warning", when=when)),
            bgcolor=hex_to_flet(self._state.theme.card_color),
            actions=[
                ft.TextButton(s.btn_cancel,   on_click=lambda e: self._page.pop_dialog()),
                ft.TextButton(s.btn_download, on_click=proceed),
            ],
        ))

    # ── Карточки ──────────────────────────────────────────────────────────────

    def _add_card(self, task_id: str, title: str, pausable: bool = False) -> None:
        card = DownloadCard(
            task_id=task_id, title=title,
            on_cancel=lambda _: self._dm.cancel(task_id),
            on_pause=(lambda: self._toggle_pause(task_id)) if pausable else None,
            s=self._s(), t=self._state.theme,
        )
        self._cards[task_id] = card
        self._cards_column.controls.append(card.container)

    def _toggle_pause(self, task_id: str) -> None:
        """Кнопка карточки: команда менеджеру; вид карточки обновят
        DownloadPaused/ResumedEvent. Источник истины о паузе — dm."""
        if self._dm.is_paused(task_id):
            self._dm.resume(task_id)
        else:
            self._dm.pause(task_id)

    async def _close_paused_card_after_delay(self, task_id: str) -> None:
        await asyncio.sleep(self._state.timeouts.card_fade)
        # Возобновили за это время (в карточке или из истории)? — карточку оставляем.
        if self._dm.is_paused(task_id):
            self._dm.drop(task_id)        # убрать из активных — живёт в истории
            self._remove_card(task_id)

    def _remove_card(self, task_id: str) -> None:
        card = self._cards.pop(task_id, None)
        if card and card.container in self._cards_column.controls:
            self._cards_column.controls.remove(card.container)
        self._update_download_btn()
        self._safe_update()

    def _update_download_btn(self) -> None:
        s = self._s()
        if self._dm.at_capacity:
            self.download_btn.disabled = True
            self.download_btn.tooltip  = s.fmt("err_max_parallel", n=self._dm.max_parallel)
        else:
            self.download_btn.disabled = False
            self.download_btn.tooltip  = s.btn_download_tooltip

    # ── Утилиты ───────────────────────────────────────────────────────────────

    def _show_status(self, message: str, severity: str) -> None:
        self._bus.emit(StatusMessageEvent(message=message, severity=severity))
