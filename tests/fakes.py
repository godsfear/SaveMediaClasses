"""Тестовые двойники оркестратора загрузок (общие для нескольких файлов тестов)."""

import asyncio

from events import EventBus
from managers.download_orchestrator import DownloadOrchestrator
from managers.providers import Attempt, DownloadProvider, ProviderRegistry
from state import AppState


class FakeDM:
    max_parallel = 3

    def __init__(self, *, at_capacity=False, active_url=None, add_result="task-1",
                 paused_ids=()):
        self.at_capacity = at_capacity
        self._active_url = active_url
        self._add_result = add_result
        self._paused     = set(paused_ids)
        self.added       = []      # (snapshot, provider_key)
        self.resumed     = []
        self.dropped     = []

    def is_active_url(self, url):
        return url == self._active_url

    def add(self, snapshot, provider_key=None, task_id=None):
        self.added.append((snapshot, provider_key))
        self.added_ids = getattr(self, "added_ids", []) + [task_id or self._add_result]
        return self._add_result

    def is_active(self, task_id):
        return task_id in getattr(self, "added_ids", [])

    def is_paused(self, task_id):
        return task_id in self._paused

    def resume(self, task_id):
        self.resumed.append(task_id)

    def drop(self, task_id):
        self._paused.discard(task_id)
        self.dropped.append(task_id)
        return True

    def active_temp_dirs(self):
        return set()

    def has_running_processes(self):
        return False


class FakeDB:
    def __init__(self, completed=None):
        self._completed = completed
        self.metas    = []     # (task_id, meta)
        self.deleted  = []

    def find_completed(self, url, content_key=""):
        self.find_calls = getattr(self, "find_calls", []) + [(url, content_key)]
        return self._completed

    def save_meta(self, task_id, meta):
        self.metas.append((task_id, meta))

    def delete(self, task_id):
        self.deleted.append(task_id)

    def get(self, task_id):
        """Запись есть, пока её не удалили."""
        from types import SimpleNamespace
        return None if task_id in self.deleted else SimpleNamespace(task_id=task_id)


class FakeThumbs:
    async def fetch(self, task_id, snapshot, tool):  # pragma: no cover — не исполняется
        pass


def make_orch(dm=None, db=None, bus=None, runner_calls=None, state=None):
    runner_calls = runner_calls if runner_calls is not None else []
    return DownloadOrchestrator(
        bus=bus or EventBus(),
        state=state or AppState(),
        dm=dm or FakeDM(),
        db=db if db is not None else FakeDB(),
        thumbs=FakeThumbs(),
        task_runner=lambda *a: runner_calls.append(a),
        providers=ProviderRegistry(None),
    ), runner_calls


# ── Провайдеры загрузки ───────────────────────────────────────────────────────

class FakeProvider(DownloadProvider):
    """«Процесс» работает, пока тест не выставит release (cancel его не ускоряет)."""
    SOURCE_NAME = "fake"
    SUPPORTS_PAUSE = True

    def __init__(self, paths=None, resolver=None, fail_build=False):
        self.release = asyncio.Event()
        self.fail_build = fail_build
        self.rc = 0                      # код возврата «процесса»
        self.runs = self.running = self.max_running = self.cancels = 0
        self.lines: list[str] = []       # вывод «процесса» перед выходом
        self.observed: list[str] = []    # что видел observe_line

    def resolve_exe(self):
        return "fake.exe"

    def build_command(self, exe, snapshot):
        if self.fail_build:
            raise ValueError("bad args")
        return Attempt([exe])

    def cancel(self):
        self.cancels += 1

    def parse_progress(self, attempt, line):
        return None

    def observe_line(self, attempt, line):
        self.observed.append(line)

    @classmethod
    def is_valid_url(cls, url):
        return bool(url.strip())

    async def run(self, attempt, on_line, on_finish):
        self.runs += 1
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        await self.release.wait()
        self.running -= 1
        for line in self.lines:
            on_line(line)
        on_finish(self.rc)


class FakeRegistry:
    """Реестр для DownloadManager: ключ → экземпляр (один и тот же — тест следит
    за ним) или класс (новый экземпляр на загрузку)."""

    def __init__(self, providers: dict) -> None:
        self._providers = providers

    def create(self, key):
        p = self._providers.get(key) or next(iter(self._providers.values()))
        return p() if isinstance(p, type) else p
