"""Fork: every scheduled job gives its memory back when it ends, even when it fails."""
import pytest

from app.services.task_service import TaskService
from app.utils import memory


def test_a_scheduled_job_gives_memory_back_when_it_ends(monkeypatch):
    reasons = []
    monkeypatch.setattr(memory, "release_memory", reasons.append)
    service = TaskService()
    assert service._instrument_task("saved_searches", lambda: "done")() == "done"
    assert reasons == ["task saved_searches"]


def test_a_failing_scheduled_job_still_gives_memory_back(monkeypatch):
    reasons = []
    monkeypatch.setattr(memory, "release_memory", reasons.append)
    service = TaskService()

    def broken():
        raise RuntimeError("source down")

    with pytest.raises(RuntimeError):
        service._instrument_task("channel_status", broken)()
    assert reasons == ["task channel_status"]
