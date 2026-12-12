"""HistoryService: удаление записи останавливает живую задачу; правила
действий записи (план 2, шаг 6.3)."""

import pytest

from managers.history_service import HistoryService, RecordActions
from managers.models import DownloadRecord


def test_delete_record_cancels_live_task_then_deletes():
    calls = []
    dm = type("DM", (), {"cancel": lambda self, t: calls.append(("cancel", t))})()
    db = type("DB", (), {"delete": lambda self, t: calls.append(("delete", t))})()

    HistoryService(db, dm).delete_record("t1")

    assert calls == [("cancel", "t1"), ("delete", "t1")]


def _rec(status, **kw):
    return DownloadRecord(task_id="t", url="https://x", source="aria2c", status=status, **kw)


@pytest.mark.parametrize("rec, exists, expected", [
    (_rec("running"), False, RecordActions(delete=False)),
    (_rec("incomplete"), False, RecordActions(resume="resume")),
    (_rec("failed"), False, RecordActions(resume="retry")),
    (_rec("failed", error_output="boom"), False, RecordActions(resume="retry", details=True)),
    (_rec("cancelled"), False, RecordActions(resume="retry")),
    (_rec("completed", file_path="C:/v.mp4"), True, RecordActions(open_file=True)),
    (_rec("completed", file_path="C:/v.mp4"), False, RecordActions()),      # файл удалён
    (_rec("completed", file_path="C:/m", content_hash="abc"), True,
     RecordActions(seed="start", open_file=True)),
    (_rec("completed", content_hash="abc"), False,                         # путь потерян
     RecordActions(seed="start", seed_needs_path=True)),
    (_rec("seeding", file_path="C:/m", content_hash="abc"), True,
     RecordActions(seed="stop", delete=False)),
], ids=["running", "incomplete", "failed", "failed-output", "cancelled", "completed",
        "completed-file-gone", "torrent", "torrent-no-path", "seeding"])
def test_record_actions_for_every_status(rec, exists, expected):
    assert HistoryService.actions(rec, exists) == expected


def test_existing_files_checks_each_path(tmp_path):
    here = tmp_path / "a.mp4"
    here.write_bytes(b"x")
    assert HistoryService.existing_files([str(here), str(tmp_path / "gone.mp4"), ""]) == {
        str(here)}
