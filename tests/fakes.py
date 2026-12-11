"""Тестовые двойники оркестратора загрузок (общие для нескольких файлов тестов)."""

from events import EventBus
from managers.download_orchestrator import DownloadOrchestrator
from state import AppState


class FakeDM:
    def __init__(self, *, at_capacity=False, active_url=None, add_result="task-1",
                 paused_ids=()):
        self.at_capacity = at_capacity
        self._active_url = active_url
        self._add_result = add_result
        self._paused     = set(paused_ids)
        self.added       = []      # (snapshot, provider_key)
        self.resumed     = []

    def is_active_url(self, url):
        return url == self._active_url

    def add(self, snapshot, provider_key=None, task_id=None):
        self.added.append((snapshot, provider_key))
        return self._add_result

    def is_paused(self, task_id):
        return task_id in self._paused

    def resume(self, task_id):
        self.resumed.append(task_id)

    def active_temp_dirs(self):
        return set()

    def has_running_processes(self):
        return False


class FakeDB:
    def __init__(self, completed=None):
        self._completed = completed
        self.metas    = []     # (task_id, meta)
        self.deleted  = []

    def find_completed(self, url):
        return self._completed

    def save_meta(self, task_id, meta):
        self.metas.append((task_id, meta))

    def delete(self, task_id):
        self.deleted.append(task_id)


class FakeThumbs:
    @staticmethod
    def supports(provider_key):
        return provider_key == "yt-dlp"

    async def fetch(self, task_id, snapshot):  # pragma: no cover — не исполняется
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
    ), runner_calls
