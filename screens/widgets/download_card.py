"""Карточка одной загрузки на главном экране."""

import flet as ft

from config import ThemeConfig, hex_to_flet
from events import ProgressDetail
from i18n import Strings
from screens.widgets.common import thumbnail_image
from ui_utils import fmt_progress


class DownloadCard:
    """Карточка одной загрузки. Только отрисовка — никакой логики.

    Цвета берутся из активной ThemeConfig; apply_theme() и set_strings()
    перекрашивают и переводят живую карточку при смене темы и языка — для
    этого карточка помнит, КАКОЙ цвет у полосы и КАКАЯ строка в статусе."""

    def __init__(self, task_id: str, title: str, on_cancel, s: Strings, t: ThemeConfig,
                 on_pause=None) -> None:
        self.task_id   = task_id
        self._s        = s
        self._t        = t
        self._bar_key    = "progress_color"     # поле ThemeConfig цвета полосы
        self._status_key: str | None = None     # поле Strings статуса; None — текст извне
        self._detail: ProgressDetail | None = None   # последний прогресс (переводится)
        self._paused     = False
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
            icon_size=16, tooltip=s.btn_cancel, on_click=on_cancel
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
        self._set_bar(self._bar_key)

    def set_strings(self, s: Strings) -> None:
        """Перевести подсказки кнопок и статус, взятый из Strings (пауза,
        обработка, отмена). Текст прогресса и итога приходит извне — его
        обновит следующее событие (итог живёт до исчезновения карточки)."""
        self._s = s
        self._cancel_btn.tooltip = s.btn_cancel
        if self._pause_btn:
            self._pause_btn.tooltip = s.btn_resume if self._paused else s.btn_pause
        if self._status_key:
            self._status.value = getattr(s, self._status_key)
        elif self._detail is not None:
            self._status.value = fmt_progress(self._detail, s)

    def _set_bar(self, key: str) -> None:
        self._bar_key   = key
        self._bar.color = hex_to_flet(getattr(self._t, key))

    def _set_status_key(self, key: str) -> None:
        self._status_key   = key
        self._status.value = getattr(self._s, key)

    def set_progress(self, pct: float, detail: ProgressDetail) -> None:
        self._bar.value      = pct
        self._set_bar("progress_color")
        self._pct_text.value = f"{int(pct * 100)}%"
        self._detail         = detail
        self._status.value   = fmt_progress(detail, self._s)
        self._status_key     = None

    def set_paused(self, paused: bool) -> None:
        """Переключить вид карточки и кнопку pause↔resume."""
        if not self._pause_btn:
            return
        self._paused = paused
        self._pause_btn.icon    = ft.Icons.PLAY_ARROW_ROUNDED if paused else ft.Icons.PAUSE_ROUNDED
        self._pause_btn.tooltip = self._s.btn_resume if paused else self._s.btn_pause
        if paused:
            self._set_bar("status_warning_color")
            self._set_status_key("status_paused")
        else:
            # Сразу — без «Пауза»: следующая сводка докачки может прийти не
            # скоро (торрент без пиров).
            self._set_bar("progress_color")
            self._status_key   = None
            self._detail       = None
            self._status.value = ""

    def set_postprocessing(self) -> None:
        self._bar.value      = None
        self._set_bar("status_running_color")
        self._pct_text.value = "..."
        self._set_status_key("status_postprocessing")

    def set_done(self, success: bool, message: str) -> None:
        self._bar.value          = 1.0 if success else 0.0
        self._set_bar("status_ok_color" if success else "status_error_color")
        self._pct_text.value     = "100%" if success else "✗"
        self._status.value       = message
        self._status_key         = None
        self._detail             = None
        self._cancel_btn.visible = False
        if self._pause_btn: self._pause_btn.visible = False

    def set_cancelled(self) -> None:
        self._bar.value          = 0.0
        self._set_bar("status_warning_color")
        self._pct_text.value     = "—"
        self._set_status_key("status_cancelled")
        self._cancel_btn.visible = False
        if self._pause_btn: self._pause_btn.visible = False

    def set_thumbnail(self, data: bytes) -> None:
        img = thumbnail_image(data)
        inner = self.container.content
        self.container.content = ft.Row(
            [img, ft.Column(inner.controls, spacing=4, tight=True, expand=True)],
            spacing=10, vertical_alignment=ft.CrossAxisAlignment.START,
        )
