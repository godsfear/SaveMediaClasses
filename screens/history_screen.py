"""
HistoryScreen — экран истории загрузок.

Pull-модель: данные читаются из БД при открытии экрана, не по подписке.
Фильтрация по статусу, статистика, теги из JSON-params.
"""

import asyncio
import os
from typing import TYPE_CHECKING, Callable, Optional

import flet as ft

from config import (
    DOWNLOAD_STATUS_TOKENS, hex_to_flet, token_color,
)
from controllers.i18n_target import I18nTarget
from controllers.theme_target import ThemeTarget
from screens.messages import error_msg, error_text
from screens.widgets.common import confirm, thumbnail_image
from ui_utils import fmt_ts, fmt_duration, open_path

from events import (
    DownloadCompletedEvent, DownloadCancelledEvent,
    ResumeDownloadEvent, DownloadSeedingEvent, AppClosingEvent, SeedStoppedEvent,
    StatusMessageEvent, Msg,
)
from i18n import Locale, Strings
from managers.history_service import HistoryService
from managers.models import DownloadRecord

if TYPE_CHECKING:
    from events import EventBus
    from managers.download_orchestrator import DownloadOrchestrator
    from state import AppState

# Карта статус → токен темы живёт в config (DOWNLOAD_STATUS_TOKENS);
# иконки — Flet-специфика, поэтому остаются здесь.
_STATUS_ICON = {
    "completed":  ft.Icons.CHECK_CIRCLE_OUTLINE_ROUNDED,
    "failed":     ft.Icons.ERROR_OUTLINE_ROUNDED,
    "cancelled":  ft.Icons.CANCEL_OUTLINED,
    "running":    ft.Icons.DOWNLOADING_ROUNDED,
    "incomplete": ft.Icons.PAUSE_CIRCLE_OUTLINE_ROUNDED,
    "seeding":    ft.Icons.UPLOAD_ROUNDED,
}


# Пауза после последнего символа, прежде чем искать: поиск на каждое нажатие
# перегружал цикл событий (а с ним и прогресс загрузок).
_SEARCH_DEBOUNCE_SECONDS = 0.3


class HistoryScreen(ThemeTarget, I18nTarget):
    title_key = "appbar_history"
    root      = False

    def __init__(self, page: ft.Page, *, state: "AppState", bus: "EventBus",
                 downloads: "DownloadOrchestrator", history: "HistoryService",
                 safe_update: Callable[[], None]) -> None:
        super().__init__()
        self._page           = page
        self._downloads      = downloads
        self._history        = history
        self._search_task    = None   # отложенный поиск (дебаунс ввода)
        self._state          = state
        self._bus            = bus
        self._safe_update    = safe_update
        self._current_filter: Optional[str] = None
        # Есть ли файл результата: проверяется пачкой вне UI-потока и не на
        # каждое нажатие в поиске — заново при каждом открытии экрана.
        self._file_exists: dict[str, str] = {}   # путь → "file" / "dir" / "" (нет)
        # Карточки по task_id: (ключ изменения, контрол). Перерисовка списка
        # (поиск, фильтр, чужое завершение) переиспользует неизменившиеся —
        # их превью (base64) не уходят в окно заново.
        self._card_cache: dict[str, tuple] = {}
        self._records: list = []
        self._checking: set[str] = set()      # проверка уже идёт — не дублировать

        self._build_widgets()
        self._build_layout()
        self.bottom_extra = None                    # в нижней панели — только строка статуса

        # Pull-модель остаётся, но открытый экран обновляется вживую при
        # финализации загрузки — без опроса и без знания о других экранах.
        self._unsubs = [
            self._bus.on(DownloadCompletedEvent, self._on_download_finalized),
            self._bus.on(DownloadCancelledEvent, self._on_download_finalized),
            self._bus.on(DownloadSeedingEvent,   self._on_download_finalized),
            self._bus.on(SeedStoppedEvent,       self._on_seed_stopped),
            self._bus.on(AppClosingEvent,        lambda e: self.dispose()),
        ]

    def _s(self) -> Strings:
        return Locale.load(self._state.language)

    def dispose(self) -> None:
        """Отписаться от шины при закрытии приложения."""
        for unsub in getattr(self, "_unsubs", []):
            unsub()

    def _on_download_finalized(self, e) -> None:
        """Загрузка завершилась/отменена — обновить список, только если экран открыт."""
        # Файл записи появился (мог числиться «нет файла» — тот же путь удаляли
        # раньше): перепроверить, иначе кнопки «Открыть файл» не было бы.
        if getattr(e, "file_path", ""):
            self._file_exists.pop(e.file_path, None)
        if getattr(self, "layout", None) is not None and self.layout.visible:
            self.refresh()

    def _on_seed_stopped(self, e: SeedStoppedEvent) -> None:
        """Раздача закончилась. Карточки у неё нет — о сбое сообщаем в статусе."""
        if e.error:
            rec = self._history.get(e.task_id)
            name = rec.display_name if rec is not None else e.task_id
            # Технический текст («Exit code 1», «OS error: …») — на языке интерфейса.
            error = error_msg(e.error) or e.error
            self._bus.emit(StatusMessageEvent(
                Msg.of("seed_failed", "error", name=name, error=error)))
        self._on_download_finalized(e)

    # ── Виджеты ───────────────────────────────────────────────────────────────

    def _build_widgets(self) -> None:
        s = self._s()
        self.header = self.register_i18n(self.register_headers(ft.Text(
            s.header_history, size=14,
            weight=ft.FontWeight.BOLD, color=ft.Colors.CYAN_400
        )), value="header_history")
        self._filter_row = ft.Row(spacing=6, wrap=True)
        self._search_input = self.register_accents(ft.TextField(
            hint_text=s.history_search_hint,
            prefix_icon=ft.Icons.SEARCH_ROUNDED,
            border_radius=8, text_size=13, dense=True,
            content_padding=ft.Padding.symmetric(horizontal=10, vertical=8),
            on_change=lambda _: self._schedule_search(),
        ))
        self.register_i18n(self._search_input, hint_text="history_search_hint")
        self._stats_text = self.register_muted_text(ft.Text("", size=12, color=ft.Colors.GREY_500))
        self._list       = ft.Column(spacing=6)
        self._empty      = self.register_i18n(self.register_muted_text(ft.Text(
            s.history_empty, size=13, color=ft.Colors.GREY_600,
            text_align=ft.TextAlign.CENTER, visible=False
        )), value="history_empty")
        self._rebuild_filter_buttons()

    def _rebuild_filter_buttons(self) -> None:
        s = self._s()
        t = self._state.theme
        active_bg   = hex_to_flet(t.accent_color)
        active_fg   = hex_to_flet(t.button_text_color)
        inactive_fg = hex_to_flet(t.text_secondary_color)
        filters = [
            (s.filter_all,        None),
            (s.filter_completed,  "completed"),
            (s.filter_incomplete, "incomplete"),
            (s.filter_seeding,    "seeding"),
            (s.filter_failed,     "failed"),
            (s.filter_cancelled,  "cancelled"),
        ]
        self._filter_row.controls = [
            ft.TextButton(
                content=ft.Text(
                    label,
                    color=active_fg if self._current_filter == status else inactive_fg,
                    size=13,
                ),
                style=ft.ButtonStyle(
                    bgcolor=active_bg if self._current_filter == status
                            else ft.Colors.TRANSPARENT,
                    shape=ft.RoundedRectangleBorder(radius=6),
                    padding=ft.Padding.symmetric(horizontal=10, vertical=4),
                ),
                on_click=lambda _, st=status: self._set_filter(st),
            )
            for label, status in filters
        ]

    # ── Лэйаут ────────────────────────────────────────────────────────────────

    def _build_layout(self) -> None:
        s = self._s()
        self._card_header = self.register_cards(ft.Container(
            content=ft.Column([
                ft.Row([
                    self.header,
                    self.register_i18n(self.register_icon_buttons(ft.IconButton(
                        icon=ft.Icons.REFRESH_ROUNDED,
                        icon_color=ft.Colors.GREY_500,
                        icon_size=18, tooltip=s.btn_refresh,
                        on_click=lambda _: self.refresh(),
                    )), tooltip="btn_refresh"),
                ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                   vertical_alignment=ft.CrossAxisAlignment.CENTER),
                self._filter_row,
                self._search_input,
                self._stats_text,
            ], spacing=10, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            border_radius=8, padding=15,
        ))
        self._card_list = self.register_cards(ft.Container(
            content=ft.Column(
                [self._empty, self._list],
                expand=True,
                scroll=ft.ScrollMode.AUTO,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            ),
            border_radius=8, padding=15, expand=True,
        ))
        self.layout = ft.Column(
            [self._card_header, self._card_list],
            visible=False, expand=True, spacing=15,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )

    def apply_theme(self, t) -> None:
        """Применить ThemeConfig к виджетам экрана.

        Карточки записей и фильтры рендерятся динамически, поэтому фильтры
        перестраиваются здесь, а список — через refresh(), если экран виден
        (иначе он перерисуется при следующем show_history)."""
        super().apply_theme(t)
        self._rebuild_filter_buttons()
        self._card_cache.clear()          # цвета карточек — из новой палитры
        if getattr(self, "layout", None) is not None and self.layout.visible:
            self.refresh()

    # ── Публичный API ─────────────────────────────────────────────────────────

    def _schedule_search(self) -> None:
        """Искать после паузы в наборе: новая буква переносит поиск."""
        if self._search_task is not None and not self._search_task.done():
            self._search_task.cancel()
        self._search_task = self._page.run_task(self._search_after_pause)

    async def _search_after_pause(self) -> None:
        await asyncio.sleep(_SEARCH_DEBOUNCE_SECONDS)
        self.refresh()

    def on_show(self) -> None:
        """Экран показан (навигация): история и наличие файлов — заново
        (файлы могли удалить, пока экран был закрыт). Прежний результат
        проверки остаётся до новой — карточки не пересоздаются и кнопки не
        мигают, если на диске ничего не изменилось."""
        self.refresh(recheck_files=True)

    def refresh(self, recheck_files: bool = False) -> None:
        records = self._history.search(self._search_input.value or "",
                                       status=self._current_filter)
        self._records = records
        self._render_list(records)
        self._render_stats()
        self._safe_update()
        paths = {r.file_path for r in records if r.status == "completed" and r.file_path}
        if not recheck_files:
            paths -= self._file_exists.keys()
        paths -= self._checking
        if paths:
            self._checking |= paths
            self._page.run_task(self._check_files, paths)

    async def _check_files(self, paths: set[str]) -> None:
        """Наличие файлов — в потоке (сетевой диск, спящий HDD не морозят
        окно); затем список перерисовывается с кнопками «открыть файл»."""
        try:
            found = await asyncio.to_thread(HistoryService.probe_paths, paths)
        finally:
            self._checking -= paths
        result = {path: found.get(path, "") for path in paths}
        changed = any(self._file_exists.get(p, "") != kind for p, kind in result.items())
        self._file_exists.update(result)
        if changed and self.layout.visible:
            # Тот же список — пересоздаются только карточки, чей файл
            # появился, пропал или сменил вид (файл/папка).
            self._render_list(self._records)
            self._safe_update()

    async def _open_file(self, path: str) -> None:
        """Файл могли удалить, пока экран открыт: нет — убрать кнопку, а не
        молча ничего не сделать."""
        if await asyncio.to_thread(HistoryService.probe_paths, [path]):
            await asyncio.to_thread(open_path, path, "file")   # stat и ShellExecute — не в цикле
        else:
            self._file_exists[path] = ""
            self.refresh()

    @staticmethod
    def _folder_of(rec: DownloadRecord, snap, extractor: str) -> str:
        """Папка для «Открыть папку»: где лежит итог (файл — его папка; папка
        торрента — та, где она лежит; многофайловый итог — сама папка
        загрузки), без итога — вычисленная по настройкам (R138)."""
        path, download = rec.file_path, snap.download_path
        if path:
            if download and os.path.normcase(os.path.abspath(path)) == \
                    os.path.normcase(os.path.abspath(download)):
                return path
            return os.path.dirname(path)
        return snap.result_folder(extractor)

    async def _open_folder(self, folder: str, fallback: str = "") -> None:
        """Папку переименовали или диск отключили — сообщить, а не молча
        ничего не сделать. Вычисленной папки нет (плейлист с подпапками
        сервисов: ролики легли в …\\Youtube, а не …\\YoutubeTab) — папка
        загрузки записи."""
        if await asyncio.to_thread(open_path, folder, "folder"):
            return
        if fallback and fallback != folder and await asyncio.to_thread(
                open_path, fallback, "folder"):
            return
        self._bus.emit(StatusMessageEvent(Msg.of("folder_missing", "warning", path=folder)))

    def rebuild_for_language(self) -> None:
        """Статичные тексты — по регистрации (apply_language); динамика —
        фильтры и статистика. Отрисовку завершает safe_update() LanguageController."""
        s = self._s()
        self.apply_language(s)
        self._rebuild_filter_buttons()
        self._render_stats()
        # Подписи карточек (статус, подсказки кнопок) — на новом языке.
        self._card_cache.clear()
        if getattr(self, "layout", None) is not None and self.layout.visible:
            self._render_list(self._records)

    # ── Фильтр ────────────────────────────────────────────────────────────────

    def _set_filter(self, status: Optional[str]) -> None:
        self._current_filter = status
        self._rebuild_filter_buttons()
        self.refresh()

    # ── Рендер ────────────────────────────────────────────────────────────────

    def _render_list(self, records: list) -> None:
        self._list.controls.clear()
        if not records:
            self._empty.visible = True
            self._list.visible  = False
            return
        self._empty.visible = False
        self._list.visible  = True
        cache: dict[str, tuple] = {}
        for rec in records:
            key = self._card_key(rec)
            cached = self._card_cache.get(rec.task_id)
            card = cached[1] if cached and cached[0] == key else self._make_card(rec)
            cache[rec.task_id] = (key, card)
            self._list.controls.append(card)
        self._card_cache = cache

    def _card_key(self, rec: DownloadRecord) -> tuple:
        """Всё, от чего зависит вид карточки (кроме темы и языка — их смена
        сбрасывает кеш целиком)."""
        return (rec.status, rec.file_path, rec.error_message, rec.error_output,
                rec.started_at, rec.finished_at, rec.content_hash,
                rec.thumbnail is not None, rec.display_name, repr(rec.meta),
                repr(rec.params), self._file_exists.get(rec.file_path, ""))

    def _make_card(self, rec: DownloadRecord) -> ft.Container:
        s     = self._s()
        t     = self._state.theme
        text_c      = hex_to_flet(t.text_color)
        secondary_c = hex_to_flet(t.text_secondary_color)
        muted_c     = hex_to_flet(t.text_muted_color)
        surface_c   = hex_to_flet(t.surface_color)
        border_c    = hex_to_flet(t.border_color)
        color = token_color(t, DOWNLOAD_STATUS_TOKENS, rec.status)
        icon  = _STATUS_ICON.get(rec.status,  ft.Icons.HELP_OUTLINE_ROUNDED)

        # Статус из локали
        status_labels = {
            "completed":  s.status_completed,
            "failed":     s.status_failed,
            "cancelled":  s.status_cancelled,
            "running":    s.status_running,
            "incomplete": s.status_incomplete,
            "seeding":    s.status_seeding,
        }
        label = status_labels.get(rec.status, rec.status)

        started  = fmt_ts(rec.started_at, s)
        duration = fmt_duration(rec.started_at, rec.finished_at, s)

        # Метаданные из yt-dlp; для magnet имя берём из dn-параметра ссылки.
        meta = rec.meta or {}
        rec_title     = rec.display_name
        rec_extractor = meta.get("extractor_key") or meta.get("extractor") or ""
        # Если имя совпало с самим URL (нет ни метаданных, ни dn) — заголовка нет.
        if rec_title == rec.url:
            rec_title = ""

        url_short = rec.url if len(rec.url) <= 58 else rec.url[:55] + "…"

        # Теги и папка — из снимка записи (params любого формата читает провайдер).
        snap = self._downloads.describe(rec)
        tags = [getattr(s, key) for key in snap.tags()]
        is_playlist = meta.get("_is_playlist") or meta.get("_type") == "playlist"
        if is_playlist: tags.append(s.tag_playlist)

        # Превью. У провайдера без метаданных (aria2c) — даже без заглушки.
        thumb_data = getattr(rec, "thumbnail", None)
        if thumb_data:
            thumbnail_widget = thumbnail_image(thumb_data)
        elif not self._downloads.supports_metadata(rec.source):
            thumbnail_widget = None
        else:
            thumbnail_widget = ft.Container(
                width=96, height=54, bgcolor=surface_c, border_radius=4,
                content=ft.Icon(ft.Icons.PLAY_CIRCLE_OUTLINE_ROUNDED,
                                color=muted_c, size=24),
                alignment=ft.Alignment(0, 0),
            )

        folder = self._folder_of(rec, snap, rec_extractor)

        # Кнопки — по правилам записи (HistoryService.actions).
        kind = self._file_exists.get(rec.file_path, "")
        acts = HistoryService.actions(rec, bool(kind), is_dir=kind == "dir")
        ok_c, run_c = hex_to_flet(t.status_ok_color), hex_to_flet(t.status_running_color)
        btn_file = ft.IconButton(
            icon=ft.Icons.PLAY_CIRCLE_OUTLINE_ROUNDED, icon_color=ok_c, icon_size=16,
            tooltip=s.btn_open_file,
            on_click=lambda _, f=rec.file_path: self._page.run_task(self._open_file, f),
        ) if acts.open_file else None
        btn_folder = ft.IconButton(
            icon=ft.Icons.FOLDER_OPEN_OUTLINED,
            icon_color=muted_c, icon_size=16,
            tooltip=s.btn_open_folder, disabled=not bool(folder),
            on_click=lambda _, f=folder, d=snap.download_path: self._page.run_task(
                self._open_folder, f, d),
        )
        btn_delete = ft.IconButton(
            icon=ft.Icons.DELETE_OUTLINE_ROUNDED,
            icon_color=muted_c, icon_size=16,
            tooltip=s.btn_delete_record,
            on_click=lambda _, r=rec: self._delete_record(r),
        ) if acts.delete else None
        # Докачка и повтор идут одним путём (_resume → ResumeDownloadEvent).
        btn_resume = ft.IconButton(
            icon=ft.Icons.PLAY_ARROW_ROUNDED if acts.resume == "resume"
            else ft.Icons.REPLAY_ROUNDED,
            icon_color=ok_c if acts.resume == "resume" else run_c, icon_size=16,
            tooltip=s.btn_resume if acts.resume == "resume" else s.btn_retry,
            on_click=lambda _, r=rec: self._resume(r),
        ) if acts.resume else None
        # Раздача — кнопка-тумблер; процесс фоновый, без карточки на главном экране.
        if acts.seed == "stop":
            btn_seed = ft.IconButton(
                icon=ft.Icons.STOP_CIRCLE_OUTLINED,
                icon_color=hex_to_flet(t.status_error_color), icon_size=16,
                tooltip=s.btn_seed_stop,
                on_click=lambda _, r=rec: self._seed_stop(r),
            )
        elif acts.seed == "start":
            btn_seed = ft.IconButton(
                icon=ft.Icons.UPLOAD_ROUNDED, icon_color=run_c, icon_size=16,
                tooltip=s.seed_no_path if acts.seed_needs_path else s.btn_seed,
                disabled=acts.seed_needs_path,
                on_click=lambda e, r=rec: self._page.run_task(self._seed_start, r, e.control),
            )
        else:
            btn_seed = None
        # Диагностика сбоя: показать сохранённый хвост вывода процесса.
        btn_details = ft.IconButton(
            icon=ft.Icons.RECEIPT_LONG_ROUNDED,
            icon_color=muted_c, icon_size=16,
            tooltip=s.btn_error_details,
            on_click=lambda _, r=rec: self._show_error_details(r),
        ) if acts.details else None

        title_short = (rec_title[:60] + "…") if len(rec_title) > 62 else rec_title

        info_column = ft.Column([
            ft.Row([
                ft.Text(title_short or url_short, size=12, color=text_c,
                        weight=ft.FontWeight.W_500, expand=True, no_wrap=True,
                        overflow=ft.TextOverflow.ELLIPSIS),
                *([btn_resume] if btn_resume else []),
                *([btn_seed] if btn_seed else []),
                *([btn_details] if btn_details else []),
                *([btn_file] if btn_file else []),
                btn_folder, *([btn_delete] if btn_delete else []),
            ], vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=2),
            ft.Text(url_short, size=11, color=muted_c,
                    no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS,
                    visible=bool(title_short)),
            ft.Row([
                *([ft.Container(
                    content=ft.Text(t, size=10, color=secondary_c),
                    bgcolor=surface_c, border_radius=4,
                    padding=ft.Padding.symmetric(horizontal=6, vertical=2),
                ) for t in tags] if tags else []),
                ft.Row([
                    ft.Icon(icon, color=color, size=12),
                    ft.Text(label, size=11, color=color),
                    ft.Text(f"{started}{duration}", size=11, color=muted_c),
                ], spacing=4, tight=True),
            ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
               vertical_alignment=ft.CrossAxisAlignment.CENTER, wrap=True),
            self._error_line(rec, s, t),
        ], spacing=3, tight=True, expand=True)

        body = info_column if thumbnail_widget is None else ft.Row(
            [thumbnail_widget, info_column],
            spacing=10, vertical_alignment=ft.CrossAxisAlignment.START,
        )
        return ft.Container(
            content=body,
            bgcolor=surface_c, border=ft.Border.all(1, border_c),
            border_radius=6, padding=ft.Padding(left=10, right=10, top=8, bottom=8),
        )

    def _error_line(self, rec: DownloadRecord, s, t) -> ft.Control:
        """Строка ошибки на карточке. Если сохранён вывод процесса — сама строка
        кликабельна (тот же диалог, что и иконка в ряду действий: текст ошибки
        внизу карточки — естественная цель клика)."""
        if not rec.error_message:
            return ft.Container(height=0)
        text = ft.Text(error_text(rec.error_message, s), size=10,
                       color=hex_to_flet(t.status_error_color))
        if not rec.error_output:
            return text
        return ft.Container(
            content=text,
            tooltip=s.btn_error_details,
            ink=True, border_radius=4,
            padding=ft.Padding.symmetric(horizontal=2, vertical=1),
            on_click=lambda _, r=rec: self._show_error_details(r),
        )

    def _show_error_details(self, rec: DownloadRecord) -> None:
        """Диалог с хвостом вывода упавшего процесса (последние строки —
        DownloadManager собирает их в кольцевой буфер и отдаёт при сбое)."""
        s = self._s()
        t = self._state.theme
        dlg = ft.AlertDialog(
            modal=False,
            bgcolor=hex_to_flet(t.card_color),
            title=ft.Text(s.btn_error_details, size=16, weight=ft.FontWeight.W_600),
            content=ft.Column([
                ft.Text(error_text(rec.error_message or "", s), size=12,
                        color=hex_to_flet(t.status_error_color),
                        visible=bool(rec.error_message)),
                ft.Container(
                    content=ft.Text(
                        rec.error_output, size=11, selectable=True,
                        font_family="Consolas, monospace",
                        color=hex_to_flet(t.text_secondary_color),
                    ),
                    bgcolor=hex_to_flet(t.surface_color),
                    border=ft.Border.all(1, hex_to_flet(t.border_color)),
                    border_radius=6, padding=10,
                ),
            ], tight=True, spacing=10, width=560, scroll=ft.ScrollMode.AUTO),
            actions=[ft.TextButton(s.btn_close,
                                   on_click=lambda e: self._page.pop_dialog())],
        )
        self._page.show_dialog(dlg)

    def _delete_record(self, rec: DownloadRecord) -> None:
        """Спросить и удалить запись. Незавершённую после удаления не
        докачать — об этом в вопросе."""
        s = self._s()
        key = ("history_delete_confirm_unfinished" if rec.status in ("incomplete", "running")
               else "history_delete_confirm")

        def delete() -> None:
            self._history.delete_record(rec.task_id)
            self.refresh()

        confirm(self._page, s, self._state.theme, s.btn_delete_record,
                s.fmt(key, name=rec.display_name), s.btn_delete, delete)

    def _resume(self, rec: DownloadRecord) -> None:
        """Возобновить незавершённую (или повторить неудачную/отменённую)
        загрузку: событие подхватит DownloadOrchestrator (запустит/докачает с
        теми же параметрами), карточку нарисует главный экран, навигация
        переключит на него. Старая запись будет заменена новой; partial у
        aria2c докачивается — .part/<id> детерминирована по URL."""
        title = rec.display_name
        self._bus.emit(ResumeDownloadEvent(
            task_id=rec.task_id, url=rec.url, source=rec.source,
            params=rec.params, title=title,
        ))

    async def _seed_start(self, rec: DownloadRecord, button: ft.Control | None = None) -> None:
        """Запустить раздачу фоном (оркестратор: сначала проверка контента).
        Карточки на главном экране нет — статусом управляет эта кнопка, отказ —
        строкой статуса. Пока идёт проверка (на больших раздачах — минуты),
        кнопка выключена."""
        if button is not None:
            button.disabled = True
            self._safe_update()
        try:
            outcome = await self._downloads.seed(rec)
        finally:
            if button is not None:
                button.disabled = False
        # Повторный клик по уже раздающейся записи — просто обновить список.
        if outcome.status != "already_active" and (msg := outcome.msg()) is not None:
            self._bus.emit(StatusMessageEvent(msg))
        self.refresh()

    def _seed_stop(self, rec: DownloadRecord) -> None:
        """Остановить раздачу: гасим фоновый процесс (запись вернётся в 'completed')."""
        self._downloads.stop_seed(rec.task_id)
        self.refresh()

    def _render_stats(self) -> None:
        s  = self._s()
        st = self._history.stats()
        if not st or not st.get("total"):
            self._stats_text.value = ""
            return
        total = st.get("total", 0)
        ok    = int(st.get("completed") or 0)
        fail  = int(st.get("failed") or 0)
        avg   = st.get("avg_duration_sec")
        avg_s = s.fmt("stats_avg", n=int(avg)) if avg else ""
        self._stats_text.value = s.fmt("stats_text", total=total, ok=ok, fail=fail, avg=avg_s)
