"""Backlog build: inserts BLOCKED jobs only, never a duplicate for a chapter+stage; worker start never runs it."""
import sqlite3
import release_automation as ra
import automation_db


def _collab():
    return {
        "ensure_chapter_release_queue": lambda days_ahead=365: {"assignments": [{"key": "a"}]},
        "release_queue_assignment_status": lambda item: {"key": "a", "novel": "Hero's Path", "title": "t", "releasePlanId": ""},
        "iso_today": lambda: __import__("datetime").date(2026, 12, 3),
    }


def _rows(tmp_path):
    c = sqlite3.connect(str(tmp_path / "automation_state.db"))
    r = c.execute("select novel_abbr,chapter_number,stage,scheduled_for,status from release_automation_jobs order by 1,2,3").fetchall()
    c.close()
    return r


def test_backlog_inserts_blocked_and_never_duplicates(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "ROOT", tmp_path)
    targets = [
        {"key": "a", "abbr": "HP", "chapter": 159, "stage": "inner_disciple", "date": "2026-12-04"},     # exists re-dated
        {"key": "a", "abbr": "HP", "chapter": 163, "stage": "inner_disciple", "date": "2027-01-04"},     # genuinely new
    ]
    monkeypatch.setattr(ra, "release_stage_due_targets", lambda *a, **k: list(targets))
    automation_db.enqueue_release_jobs(tmp_path, [{"abbr": "HP", "chapter": 159, "stage": "inner_disciple", "scheduledFor": "2026-12-21", "date": "2026-12-21"}])
    out = ra.build_release_automation_backlog(collaborators=_collab())
    assert out["queued"] == {"inserted": 1, "existing": 1}
    rows = _rows(tmp_path)
    assert rows == [("HP", 159, "inner_disciple", "2026-12-21", "pending"), ("HP", 163, "inner_disciple", "2027-01-04", "blocked")]
    # running it again is a no-op
    assert ra.build_release_automation_backlog(collaborators=_collab())["queued"] == {"inserted": 0, "existing": 2}
    assert automation_db.claim_next_release_job(tmp_path, "w")["chapter"] == 159      # blocked HP-163 is not claimable, pending 159 is


def test_enqueue_status_must_be_valid(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        automation_db.enqueue_release_jobs(tmp_path, [], status="bogus")


def test_worker_start_does_not_run_backlog_build(monkeypatch):
    import app
    calls = []
    monkeypatch.setattr(app, "build_release_automation_backlog", lambda *a, **k: calls.append(1) or {"ok": True})
    monkeypatch.setattr(app, "reconcile_completed_release_job_results", lambda: {})
    monkeypatch.setattr(app.automation_db, "recover_stale_release_jobs", lambda *a, **k: 0)
    monkeypatch.setattr(app, "release_automation_preflight", lambda: {"ready": False})
    monkeypatch.setattr(app, "release_automation_status", lambda *a, **k: {"counts": {}})
    out = app.start_release_automation(1)
    assert calls == [] and out["ok"] is False and out["backlog"]["skipped"] is True


import pytest as _pytest_clock


@_pytest_clock.fixture(autouse=True)
def _claim_clock_after_all_fixture_dates(monkeypatch):
    """claim_next_release_job now also requires scheduled_for <= today; these tests use future-dated fixtures, so pin the DB clock
    (utc_now_text) after them.  Intentional test change for the scheduled_for claim guard; test_release_claim_scheduled_for.py covers the guard."""
    import automation_db
    monkeypatch.setattr(automation_db, "utc_now_text", lambda: "2099-01-01 00:00:00")
