"""
LanguageController — смена языка во всех частях интерфейса.

Симметричен ThemeController: цели регистрируются списком при создании,
LanguageChangedEvent раздаётся им одним циклом и завершается общим
safe_update(). Новая часть интерфейса = ещё один элемент списка.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from events import LanguageChangedEvent

if TYPE_CHECKING:
    from services import Services


class Localizable(Protocol):
    """Часть интерфейса, которая перестраивает тексты под state.language."""
    def rebuild_for_language(self) -> None: ...


class LanguageController:

    def __init__(self, svc: "Services", targets: list[Localizable]) -> None:
        self._svc     = svc
        self._targets = targets
        svc.bus.on(LanguageChangedEvent, lambda e: self.apply())

    def apply(self) -> None:
        for target in self._targets:
            target.rebuild_for_language()
        self._svc.safe_update()
