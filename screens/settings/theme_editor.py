"""
Редактор темы: режим «Тёмная/Светлая», именованные наборы, цвета палитры.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import flet as ft

from config import THEME_FIELDS, THEME_GROUPS, NamedTheme, ThemeConfig, hex_to_flet, safe_str
from controllers.theme_controller import set_theme_mode
from events import SettingsChangedEvent, ThemeChangedEvent
from i18n import Strings
from screens.color_row import ColorRow
from screens.widgets.common import confirm, section_card

if TYPE_CHECKING:
    from events import EventBus
    from state import AppState


class ThemeEditor:

    def __init__(self, target, page: ft.Page, state: "AppState", bus: "EventBus",
                 safe_update: Callable[[], None], s: Strings) -> None:
        self._page        = page
        self._state       = state
        self._bus         = bus
        self._safe_update = safe_update
        self._s           = s
        self.sets_card  = self._build_sets(target)
        self.theme_card = self._build_colors(target)

    def _header(self, target, key: str) -> ft.Text:
        return target.register_i18n(target.register_headers(ft.Text(
            getattr(self._s, key), size=14, weight=ft.FontWeight.BOLD,
            color=ft.Colors.CYAN_400)), value=key)

    # ── Цвета ─────────────────────────────────────────────────────────────────

    def _build_colors(self, t) -> ft.Container:
        s = self._s
        # Каждая строка цвета — самостоятельный ColorRow с явными ссылками на свои
        # виджеты. Храним плоский список строк — refresh работает по ссылкам,
        # без обхода дерева; переводы (метки групп/строк) идут через register_i18n.
        field_map = dict(THEME_FIELDS)   # {field_key: label_key}
        self.color_rows: list[ColorRow] = []
        groups = []
        for group_label_key, field_keys in THEME_GROUPS:
            group_label = t.register_i18n(t.register_muted_text(ft.Text(
                getattr(s, group_label_key, group_label_key),
                size=12, color=ft.Colors.GREY_500, weight=ft.FontWeight.W_500,
            )), value=group_label_key)
            divider = t.register_dividers(ft.Divider(height=1, color="#2a2a2a"))
            rows = []
            for k in field_keys:
                row = ColorRow(t, self._state, self._bus, self._safe_update, s, k, field_map[k])
                self.color_rows.append(row)
                rows.append(row.control)
            groups.append(ft.Column([group_label, divider, *rows], spacing=8))

        return section_card(
            t,
            ft.Row([
                self._header(t, "section_theme"),
                t.register_i18n(t.register_icon_buttons(ft.IconButton(
                    icon=ft.Icons.RESTART_ALT_ROUNDED, icon_color=ft.Colors.GREY_400,
                    icon_size=18, tooltip=s.btn_reset_theme, on_click=self._reset_theme,
                )), tooltip="btn_reset_theme"),
            ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
            t.register_i18n(t.register_muted_text(
                ft.Text(s.theme_hint, size=11, color=ft.Colors.GREY_500)), value="theme_hint"),
            ft.Column(groups, spacing=18),
            spacing=10)

    def refresh_fields(self) -> None:
        for row in self.color_rows:
            row.refresh()

    def _reset_theme(self, _) -> None:
        s = self._s
        confirm(self._page, s, self._state.theme, s.btn_reset_theme, s.theme_reset_confirm,
                s.btn_reset, self._do_reset_theme)

    def _do_reset_theme(self) -> None:
        defaults = ThemeConfig.dark_default() if self._state.theme_mode == "dark" \
            else ThemeConfig.light_default()
        for key in vars(defaults):
            setattr(self._state.theme, key, getattr(defaults, key))
        self._bus.emit(ThemeChangedEvent())
        self._bus.emit(SettingsChangedEvent())

    # ── Режим и именованные наборы ────────────────────────────────────────────

    def _build_sets(self, t) -> ft.Container:
        s = self._s
        self._mode_row = ft.Row(spacing=8)
        self._rebuild_mode_buttons()

        self.set_dropdown = t.register_i18n(t.register_accents(ft.Dropdown(
            label=s.theme_saved_label, border_radius=8, width=220,
            focused_border_color=ft.Colors.BLUE, options=[],
        )), label="theme_saved_label")
        self._refresh_set_options()

        apply_btn = t.register_i18n(t.register_icon_buttons(ft.IconButton(
            icon=ft.Icons.CHECK_CIRCLE_OUTLINE_ROUNDED, icon_size=20,
            tooltip=s.btn_theme_apply, on_click=self._apply_saved_theme,
        )), tooltip="btn_theme_apply")
        delete_btn = t.register_i18n(t.register_icon_buttons(ft.IconButton(
            icon=ft.Icons.DELETE_OUTLINE_ROUNDED, icon_size=20,
            tooltip=s.btn_theme_delete, on_click=self._delete_saved_theme,
        )), tooltip="btn_theme_delete")
        save_btn = t.register_buttons(ft.Button(
            content=ft.Row([t.register_button_texts(ft.Icon(ft.Icons.SAVE_OUTLINED, size=18)),
                            t.register_i18n(t.register_button_texts(ft.Text(s.btn_theme_save)),
                                            value="btn_theme_save")], tight=True, spacing=8),
            on_click=self._open_save_dialog,
        ))
        return section_card(
            t,
            self._header(t, "section_modes"),
            self._mode_row,
            ft.Row([self.set_dropdown, apply_btn, delete_btn],
                   vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=6),
            ft.Row([save_btn], alignment=ft.MainAxisAlignment.START))

    def _rebuild_mode_buttons(self) -> None:
        """Кнопки режима строятся из цветов темы — перестраиваются при её смене."""
        s, t = self._s, self._state.theme
        accent   = hex_to_flet(t.accent_color)
        on_acc   = hex_to_flet(t.button_text_color)
        inactive = hex_to_flet(t.text_secondary_color)
        border   = hex_to_flet(t.border_color)
        self._mode_row.controls = [
            ft.TextButton(
                content=ft.Text(label, size=13,
                                color=on_acc if self._state.theme_mode == mode else inactive),
                style=ft.ButtonStyle(
                    bgcolor=accent if self._state.theme_mode == mode else ft.Colors.TRANSPARENT,
                    shape=ft.RoundedRectangleBorder(radius=8),
                    side=ft.BorderSide(1, border),
                    padding=ft.Padding.symmetric(horizontal=18, vertical=6),
                ),
                on_click=lambda _, m=mode: self._set_mode(m),
            )
            for label, mode in ((s.theme_mode_dark, "dark"), (s.theme_mode_light, "light"))
        ]

    def _refresh_set_options(self) -> None:
        self.set_dropdown.options = [
            ft.dropdown.Option(name) for name in sorted(self._state.saved_themes.keys())
        ]
        if self.set_dropdown.value not in self._state.saved_themes:
            self.set_dropdown.value = None

    def _set_mode(self, mode: str) -> None:
        if set_theme_mode(self._state, self._bus, mode):
            self._rebuild_mode_buttons()
            self._safe_update()

    def _apply_saved_theme(self, _) -> None:
        nt = self._state.saved_themes.get(safe_str(self.set_dropdown.value))
        if nt is None:
            return
        new_cfg = ThemeConfig.from_dict(nt.config.to_dict())   # глубокая копия
        if nt.mode == "light":
            self._state.theme_light = new_cfg
        else:
            self._state.theme_dark = new_cfg
        self._state.theme_mode = nt.mode
        self._rebuild_mode_buttons()
        self._bus.emit(ThemeChangedEvent())
        self._bus.emit(SettingsChangedEvent())
        self._safe_update()

    def _delete_saved_theme(self, _) -> None:
        name = safe_str(self.set_dropdown.value)
        if name not in self._state.saved_themes:
            return

        def delete() -> None:
            self._state.saved_themes.pop(name, None)
            self._refresh_set_options()
            self._bus.emit(SettingsChangedEvent())
            self._safe_update()

        s = self._s
        confirm(self._page, s, self._state.theme, s.btn_theme_delete,
                s.fmt("theme_delete_confirm", name=name), s.btn_delete, delete)

    def _open_save_dialog(self, _) -> None:
        s = self._s
        name_field = ft.TextField(
            label=s.theme_name_label, autofocus=True, border_radius=8, max_length=40,
        )

        def save(name: str) -> None:
            self._state.saved_themes[name] = NamedTheme(
                mode=self._state.theme_mode,
                config=ThemeConfig.from_dict(self._state.theme.to_dict()),
            )
            self._refresh_set_options()
            self.set_dropdown.value = name
            self._bus.emit(SettingsChangedEvent())
            self._safe_update()

        def do_save(_e) -> None:
            name = safe_str(name_field.value).strip()
            if not name:
                name_field.border_color = hex_to_flet(self._state.theme.status_error_color)
                name_field.update()
                return
            self._page.pop_dialog()
            if name in self._state.saved_themes:
                confirm(self._page, s, self._state.theme, s.theme_save_dialog_title,
                        s.fmt("theme_overwrite_confirm", name=name), s.btn_replace,
                        lambda: save(name))
            else:
                save(name)

        self._page.show_dialog(ft.AlertDialog(
            modal=True,
            title=ft.Text(s.theme_save_dialog_title),
            content=name_field,
            bgcolor=hex_to_flet(self._state.theme.card_color),
            actions=[
                ft.TextButton(s.btn_cancel, on_click=lambda e: self._page.pop_dialog()),
                ft.TextButton(s.btn_ok, on_click=do_save),
            ],
        ))

    # ── Тема и язык ───────────────────────────────────────────────────────────

    def apply_theme(self, t) -> None:
        self._rebuild_mode_buttons()
        # Редактор показывает активную палитру: при ЛЮБОЙ смене темы (в т.ч.
        # переключателем на панели) — её значения, а не прежней.
        self.refresh_fields()

    def rebuild_for_language(self, s: Strings) -> None:
        self._s = s
        self._rebuild_mode_buttons()
