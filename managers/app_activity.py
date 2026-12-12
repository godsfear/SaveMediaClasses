"""Чем сейчас занято приложение — один ответ для выхода, самообновления и
обновления инструментов (раньше «занято» знало только про загрузки, и выход
посреди обновления инструментов убивал winget вместе с приложением)."""

from __future__ import annotations

from typing import Callable


class AppActivity:

    def __init__(self, downloads_running: Callable[[], bool]) -> None:
        self._downloads_running = downloads_running
        self.tools_updating = False   # идёт «Обновить инструменты»
        self.app_installing = False   # установщик SaveMedia запускается — приложение закроется

    def busy_reason(self) -> str | None:
        """Что оборвало бы закрытие: "tools" (обновление инструментов — оно
        опаснее, системный пакет может остаться недоустановленным),
        "downloads" (загрузки и раздачи) или None."""
        if self.tools_updating:
            return "tools"
        if self._downloads_running():
            return "downloads"
        return None
