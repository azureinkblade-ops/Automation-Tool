"""claim_next_release_job never claims a job before its scheduled_for date (a mass unblock to pending must not publish early)."""
import sqlite3

import automation_db


def _enq(tmp_path, specs):
    automation_db.enqueue_release_jobs(tmp_path, [{"abbr": a, "chapter": c, "stage": s, "scheduledFor": d, "date": d} for a, c, s, d in specs])


def _force_due(tmp_path):
    """Make next_attempt_at irrelevant so only the scheduled_for guard decides."""
    c = sqlite3.connect(str(tmp_path / "automation_state.db"))
    c.execute("update release_automation_jobs set next_attempt_at='2000-01-01 00:00:00', status='pending'")
    c.commit(); c.close()


def _clock(monkeypatch, text):
    monkeypatch.setattr(automation_db, "utc_now_text", lambda: text)


def test_future_scheduled_job_is_not_claimed_even_when_pending_and_due_by_next_attempt(tmp_path, monkeypatch):
    _enq(tmp_path, [("EN", 141, "inner_disciple", "2026-12-07")])
    _force_due(tmp_path)
    _clock(monkeypatch, "2026-12-03 17:50:00")
    assert automation_db.claim_next_release_job(tmp_path, "w") is None


def test_job_is_claimed_from_its_scheduled_date_on(tmp_path, monkeypatch):
    _enq(tmp_path, [("EN", 141, "inner_disciple", "2026-12-07")])
    _force_due(tmp_path)
    _clock(monkeypatch, "2026-12-06 23:59:59")
    assert automation_db.claim_next_release_job(tmp_path, "w") is None
    _clock(monkeypatch, "2026-12-07 00:00:00")
    job = automation_db.claim_next_release_job(tmp_path, "w")
    assert job and job["chapter"] == 141


def test_past_dated_job_is_claimable_and_future_one_waits_its_turn(tmp_path, monkeypatch):
    _enq(tmp_path, [("EN", 140, "royal_road", "2026-11-05"), ("HP", 150, "inner_disciple", "2027-01-05")])
    _force_due(tmp_path)
    _clock(monkeypatch, "2026-12-08 08:00:00")
    first = automation_db.claim_next_release_job(tmp_path, "w")
    assert first and first["chapter"] == 140
    assert automation_db.claim_next_release_job(tmp_path, "w") is None       # HP-150 is January


def test_blocked_future_job_still_unclaimable_and_date_guard_does_not_skip_held_logic(tmp_path, monkeypatch):
    _enq(tmp_path, [("EN", 141, "inner_disciple", "2026-12-07")])
    c = sqlite3.connect(str(tmp_path / "automation_state.db"))
    c.execute("update release_automation_jobs set status='blocked', next_attempt_at='2000-01-01 00:00:00'"); c.commit(); c.close()
    _clock(monkeypatch, "2026-12-09 00:00:00")
    assert automation_db.claim_next_release_job(tmp_path, "w") is None
