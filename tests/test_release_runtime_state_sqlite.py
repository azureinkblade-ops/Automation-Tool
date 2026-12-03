"""The release worker's runtime state must live in SQLite, not the retired JSON mirror.

Regression: _save_release_automation_runtime wrote release-automation-state.json, which
storage.retired_state refuses, so release_automation_worker died on its first line (silently,
in a thread) and never claimed a job.
"""

from __future__ import annotations

import release_automation as ra


def test_runtime_state_round_trips_through_sqlite_and_never_touches_json(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "ROOT", tmp_path)
    monkeypatch.setattr(ra, "RELEASE_AUTOMATION_STATE_FILE", tmp_path / "release-automation-state.json")
    state = ra._save_release_automation_runtime(running=True, workerId="w1", processed=0)
    assert state["workerId"] == "w1"
    again = ra._save_release_automation_runtime(processed=1, lastError="")
    assert again["workerId"] == "w1" and again["processed"] == 1
    loaded = ra._load_release_automation_runtime()
    assert loaded["workerId"] == "w1" and loaded["processed"] == 1 and "_source" not in loaded
    assert not (tmp_path / "release-automation-state.json").exists()


def test_runtime_state_save_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "ROOT", tmp_path)

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(ra.automation_db, "upsert_state_snapshot", boom)
    monkeypatch.setattr(ra.automation_db, "load_state_snapshot", boom)
    assert ra._save_release_automation_runtime(running=False)["running"] is False