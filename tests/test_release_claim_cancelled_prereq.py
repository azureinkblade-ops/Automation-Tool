"""Release claim prerequisites: cancelled rows (duplicates, chapters cancelled as already live) must not block their own chapter's later stages."""
import sqlite3
import automation_db


def _enq(tmp_path, specs):
    automation_db.enqueue_release_jobs(tmp_path, [{"abbr": a, "chapter": c, "stage": s, "scheduledFor": d, "date": d} for a, c, s, d in specs])


def _set(tmp_path, abbr, ch, stage, status):
    c = sqlite3.connect(str(tmp_path / "automation_state.db"))
    c.execute("update release_automation_jobs set status=? where novel_abbr=? and chapter_number=? and stage=?", (status, abbr, ch, stage))
    c.commit(); c.close()


def test_path_claimable_when_same_chapter_inner_is_cancelled(tmp_path):
    _enq(tmp_path, [("EN", 140, "inner_disciple", "2026-10-22"), ("EN", 140, "path_initiate", "2026-12-17")])
    _set(tmp_path, "EN", 140, "inner_disciple", "cancelled")      # already live
    job = automation_db.claim_next_release_job(tmp_path, "w")
    assert job and job["stage"] == "path_initiate" and job["chapter"] == 140


def test_royal_road_claimable_when_inner_and_path_cancelled_or_verified(tmp_path):
    _enq(tmp_path, [("HA", 99, "inner_disciple", "2026-10-19"), ("HA", 99, "path_initiate", "2026-10-26"), ("HA", 99, "royal_road", "2026-11-02")])
    _set(tmp_path, "HA", 99, "inner_disciple", "cancelled")
    _set(tmp_path, "HA", 99, "path_initiate", "verified")
    job = automation_db.claim_next_release_job(tmp_path, "w")
    assert job and job["stage"] == "royal_road"


def test_pending_or_blocked_inner_still_holds_its_own_path(tmp_path):
    _enq(tmp_path, [("EN", 141, "inner_disciple", "2026-12-07"), ("EN", 141, "path_initiate", "2026-12-18")])
    _set(tmp_path, "EN", 141, "inner_disciple", "blocked")
    assert automation_db.claim_next_release_job(tmp_path, "w") is None
