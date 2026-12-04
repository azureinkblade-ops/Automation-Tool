"""The global Inner->Path->Royal Road phase barrier is gone: per-chapter order alone orders the stages."""
import sqlite3
import automation_db


def _enq(tmp_path, specs):
    automation_db.enqueue_release_jobs(tmp_path, [{"abbr": a, "chapter": c, "stage": s, "scheduledFor": d, "date": d} for a, c, s, d in specs])


def _set(tmp_path, abbr, ch, stage, status):
    c = sqlite3.connect(str(tmp_path / "automation_state.db"))
    c.execute("update release_automation_jobs set status=? where novel_abbr=? and chapter_number=? and stage=?", (status, abbr, ch, stage))
    c.commit(); c.close()


def test_blocked_inner_of_another_novel_does_not_hold_path(tmp_path):
    _enq(tmp_path, [("HP", 150, "inner_disciple", "2027-01-05"), ("EN", 141, "inner_disciple", "2026-12-07"), ("EN", 141, "path_initiate", "2026-12-18")])
    _set(tmp_path, "HP", 150, "inner_disciple", "blocked")
    _set(tmp_path, "EN", 141, "inner_disciple", "verified")
    job = automation_db.claim_next_release_job(tmp_path, "w")
    assert job and (job["novel"] if "novel" in job else job["abbr"]) and job["stage"] == "path_initiate" and job["chapter"] == 141


def test_future_inner_of_same_novel_later_chapter_does_not_hold_earlier_path(tmp_path):
    _enq(tmp_path, [("EN", 141, "inner_disciple", "2026-12-07"), ("EN", 141, "path_initiate", "2026-12-18"), ("EN", 142, "inner_disciple", "2026-12-08")])
    _set(tmp_path, "EN", 141, "inner_disciple", "verified")
    _set(tmp_path, "EN", 142, "inner_disciple", "blocked")
    job = automation_db.claim_next_release_job(tmp_path, "w")
    assert job and job["chapter"] == 141 and job["stage"] == "path_initiate"


def test_per_chapter_order_still_enforced(tmp_path):
    _enq(tmp_path, [("EN", 141, "inner_disciple", "2026-12-07"), ("EN", 141, "path_initiate", "2026-12-18")])
    # Inner of the same chapter still pending: only Inner is claimable, never Path first
    job = automation_db.claim_next_release_job(tmp_path, "w")
    assert job["stage"] == "inner_disciple"
    assert automation_db.claim_next_release_job(tmp_path, "w2") is None


def test_earlier_chapter_same_stage_still_holds_later_chapter(tmp_path):
    _enq(tmp_path, [("EN", 141, "inner_disciple", "2026-12-07"), ("EN", 142, "inner_disciple", "2026-12-08")])
    _set(tmp_path, "EN", 141, "inner_disciple", "blocked")
    assert automation_db.claim_next_release_job(tmp_path, "w") is None


import pytest as _pytest_clock


@_pytest_clock.fixture(autouse=True)
def _claim_clock_after_all_fixture_dates(monkeypatch):
    """claim_next_release_job now also requires scheduled_for <= today; these tests use future-dated fixtures, so pin the DB clock
    (utc_now_text) after them.  Intentional test change for the scheduled_for claim guard; test_release_claim_scheduled_for.py covers the guard."""
    import automation_db
    monkeypatch.setattr(automation_db, "utc_now_text", lambda: "2099-01-01 00:00:00")
