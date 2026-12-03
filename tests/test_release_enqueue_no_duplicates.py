"""enqueue_release_jobs / backlog build must never create a second job for a chapter+stage that already has one."""
import sqlite3
import automation_db


def _rows(tmp_path):
    c = sqlite3.connect(str(tmp_path / "automation_state.db"))
    r = c.execute("select novel_abbr,chapter_number,stage,scheduled_for,status from release_automation_jobs order by 1,2,3,4").fetchall()
    c.close()
    return r


def _row(abbr, ch, stage, date):
    return {"abbr": abbr, "chapter": ch, "stage": stage, "scheduledFor": date, "date": date}


def test_same_chapter_stage_different_date_is_not_inserted(tmp_path):
    out = automation_db.enqueue_release_jobs(tmp_path, [_row("HP", 159, "inner_disciple", "2026-12-21")])
    assert out == {"inserted": 1, "existing": 0}
    # the backlog build uses the queue date, which differs from the re-dated job
    out = automation_db.enqueue_release_jobs(tmp_path, [_row("HP", 159, "inner_disciple", "2026-12-04")])
    assert out == {"inserted": 0, "existing": 1}
    assert _rows(tmp_path) == [("HP", 159, "inner_disciple", "2026-12-21", "pending")]


def test_cancelled_or_verified_row_still_counts_as_existing(tmp_path):
    automation_db.enqueue_release_jobs(tmp_path, [_row("EN", 139, "inner_disciple", "2026-10-21")])
    c = sqlite3.connect(str(tmp_path / "automation_state.db"))
    c.execute("update release_automation_jobs set status='cancelled'"); c.commit(); c.close()
    out = automation_db.enqueue_release_jobs(tmp_path, [_row("EN", 139, "inner_disciple", "2026-11-01")])
    assert out["inserted"] == 0
    assert _rows(tmp_path)[0][4] == "cancelled"


def test_new_stage_or_chapter_still_inserted(tmp_path):
    automation_db.enqueue_release_jobs(tmp_path, [_row("HP", 159, "inner_disciple", "2026-12-21")])
    out = automation_db.enqueue_release_jobs(tmp_path, [_row("HP", 159, "path_initiate", "2026-12-28"), _row("HP", 160, "inner_disciple", "2026-12-22")])
    assert out["inserted"] == 2 and len(_rows(tmp_path)) == 3


def test_same_key_twice_in_one_call_is_single_row(tmp_path):
    out = automation_db.enqueue_release_jobs(tmp_path, [_row("SF", 138, "inner_disciple", "2027-01-05"), _row("SF", 138, "inner_disciple", "2027-01-05")])
    assert out == {"inserted": 1, "existing": 1}
