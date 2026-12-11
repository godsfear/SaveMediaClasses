"""HistoryService: удаление записи останавливает живую задачу."""

from managers.history_service import HistoryService


def test_delete_record_cancels_live_task_then_deletes():
    calls = []
    dm = type("DM", (), {"cancel": lambda self, t: calls.append(("cancel", t))})()
    db = type("DB", (), {"delete": lambda self, t: calls.append(("delete", t))})()

    HistoryService(db, dm).delete_record("t1")

    assert calls == [("cancel", "t1"), ("delete", "t1")]
