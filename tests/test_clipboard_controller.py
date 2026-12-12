"""ClipboardController.run: опрос через один сервис буфера, база при включении,
текст и скопированные файлы, остановка при закрытии."""

import asyncio
from types import SimpleNamespace

import controllers.clipboard_controller as module
from controllers.clipboard_controller import ClipboardController
from events import AppClosingEvent, ClipboardUrlEvent, EventBus
from managers.providers import ProviderRegistry
from state import AppState


class PageWithoutClipboard:
    """page.clipboard создаёт новый сервис на каждое обращение — опрос не
    должен его трогать."""
    @property
    def clipboard(self):
        raise AssertionError("page.clipboard must not be used")


class FakeClipboard:
    def __init__(self, texts, on_exhausted):
        self._texts, self._on_exhausted = list(texts), on_exhausted

    async def get(self):
        if not self._texts:
            self._on_exhausted()
            return None
        return self._texts.pop(0)


def _run(monkeypatch, texts, files=None, watch=True, has_text=False):
    bus, found = EventBus(), []
    bus.on(ClipboardUrlEvent, lambda e: found.append(e.urls))
    svc = SimpleNamespace(state=AppState(clipboard_watch=watch), bus=bus,
                          providers=ProviderRegistry(None))
    files = list(files or [])
    monkeypatch.setattr(module, "CLIPBOARD_POLL_SECONDS", 0)
    monkeypatch.setattr(module, "clipboard_file_paths",
                        lambda: files.pop(0) if files else [])
    monkeypatch.setattr(module, "clipboard_has_text", lambda: has_text)
    clipboard = FakeClipboard(texts, lambda: bus.emit(AppClosingEvent()))
    ctrl = ClipboardController(PageWithoutClipboard(), svc, clipboard=clipboard)

    async def scenario():
        if not watch:     # выключенное слежение буфер не опрашивает — закрываем сами
            asyncio.get_running_loop().call_later(0.05, bus.emit, AppClosingEvent())
        await asyncio.wait_for(ctrl.run(), timeout=5)    # не зависает: стоп по закрытию

    asyncio.run(scenario())
    return found


def test_new_links_are_reported_once_and_baseline_is_ignored(monkeypatch):
    found = _run(monkeypatch, [
        "https://already.copied/before",           # база при включении — не предлагаем
        "https://youtu.be/x",
        "https://youtu.be/x",                      # тот же текст — второй раз не предлагаем
        "просто текст",
    ])
    assert found == [("https://youtu.be/x",)]


def test_copied_task_files_are_reported(monkeypatch):
    found = _run(monkeypatch, ["", "", ""],
                 files=[[], [r"C:\dl\movie.torrent", r"C:\dl\photo.jpg"]])
    assert found == [(r"C:\dl\movie.torrent",)]


def test_watch_off_reports_nothing(monkeypatch):
    found = _run(monkeypatch, ["", "https://youtu.be/x"], watch=False)
    assert found == []


def test_same_link_after_something_else_is_offered_again(monkeypatch):
    """X → картинка (текста нет) → снова X: второе копирование — новое действие
    пользователя, его предлагаем снова (план 3, шаг 8.7)."""
    found = _run(monkeypatch, ["", "https://youtu.be/x", "", "https://youtu.be/x"])
    assert found == [("https://youtu.be/x",)] * 2


def test_same_task_file_after_something_else_is_offered_again(monkeypatch):
    torrent = r"C:\dl\movie.torrent"
    found = _run(monkeypatch, ["", "", "", ""], files=[[], [torrent], [], [torrent]])
    assert found == [(torrent,)] * 2


def test_busy_clipboard_does_not_reset_the_baseline(monkeypatch):
    """Буфер на миг занят (менеджер буфера, другой процесс): прочитать не
    удалось — это не «буфер опустел», и то же самое не предлагается снова
    (ревью фазы 8)."""
    torrent = r"C:\dl\movie.torrent"
    found = _run(monkeypatch, ["", "", "", ""], files=[[], [torrent], None, [torrent]])
    assert found == [(torrent,)]
    found = _run(monkeypatch, ["", "https://youtu.be/x", "", "https://youtu.be/x"],
                 has_text=True)                        # текст в буфере есть, но не прочитан
    assert found == [("https://youtu.be/x",)]
