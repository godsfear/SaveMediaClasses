"""
screens/widgets/common.py — общие строительные блоки экранов.

Цвета — исходные: живые значения ставит apply_theme() владельца (ThemeTarget),
в котором блок регистрируется (target).
"""

import base64
from typing import Callable

import flet as ft

from config import hex_to_flet


def section_card(target, *controls, spacing: int = 12) -> ft.Container:
    """Карточка раздела экрана (фон — card_color темы)."""
    return target.register_cards(ft.Container(
        content=ft.Column(list(controls), spacing=spacing,
                          horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
        bgcolor="#161616", border_radius=8, padding=15,
    ))


def subsection(target, *controls) -> ft.Container:
    """Вложенный блок карточки (surface + рамка темы)."""
    return target.register_surfaces(target.register_borders(ft.Container(
        content=ft.Column(list(controls), spacing=12,
                          horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
        bgcolor="#121212", border_radius=6, padding=12,
        border=ft.Border.all(1, "#2a2a2a"),
    )))


def collapsible(title: ft.Control, *controls) -> ft.ExpansionTile:
    """Свёрнутый по умолчанию список полей (URL инструментов)."""
    return ft.ExpansionTile(
        title=title,
        controls=[ft.Container(
            content=ft.Column(list(controls), spacing=10,
                              horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            padding=ft.Padding.only(left=8, right=8, bottom=8),
        )],
    )


def thumbnail_image(data: bytes, width: int = 96, height: int = 54) -> ft.Container:
    """Превью загрузки из JPEG-байтов (обрезка по рамке)."""
    src = "data:image/jpeg;base64," + base64.b64encode(data).decode()
    return ft.Container(
        width=width, height=height, border_radius=4,
        clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
        content=ft.Image(src=src, width=width, height=height, fit=ft.BoxFit.COVER),
    )


def confirm(page, s, theme, title: str, text: str, ok_label: str,
            on_ok: Callable[[], None]) -> None:
    """Подтверждение необратимого действия: «Отмена» ничего не меняет."""
    def ok(_e) -> None:
        page.pop_dialog()
        on_ok()

    page.show_dialog(ft.AlertDialog(
        modal=True, title=ft.Text(title), content=ft.Text(text, width=420),
        bgcolor=hex_to_flet(theme.card_color),
        actions=[ft.TextButton(s.btn_cancel, on_click=lambda e: page.pop_dialog()),
                 ft.TextButton(ok_label, on_click=ok)],
    ))
