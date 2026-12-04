"""heldFor payload flag: durable per-chapter release hold (HP-149 / HA-113 / EN-140 Path tail)."""
import json, sqlite3
from pathlib import Path

import automation_db


def _enqueue(tmp_path, specs):
    rows = []
    for abbr, ch, stage, date in specs:
        rows.append({"abbr": abbr, "chapter": ch, "stage": stage, "scheduledFor": date, "date": date})
    automation_db.enqueue_release_jobs(tmp_path, rows)


def _hold(tmp_path, abbr, ch, stage, flag="HP-149"):
    conn = sqlite3.connect(str(tmp_path / "automation_state.db"))
    row = conn.execute("select job_id,payload_json from release_automation_jobs where novel_abbr=? and chapter_number=? and stage=?", (abbr, ch, stage)).fetchone()
    payload = json.loads(row[1]); payload["heldFor"] = flag
    conn.execute("update release_automation_jobs set payload_json=? where job_id=?", (json.dumps(payload, indent=2), row[0]))
    conn.commit(); conn.close()


def test_held_job_is_not_claimed_and_blocks_later_chapters(tmp_path):
    _enqueue(tmp_path, [("HP", 149, "inner_disciple", "2026-12-07"), ("HP", 150, "inner_disciple", "2026-12-08")])
    _hold(tmp_path, "HP", 149, "inner_disciple")
    # HP-149 is pending but held; HP-150 must not jump ahead of it (earlier chapter not verified/cancelled)
    assert automation_db.claim_next_release_job(tmp_path, "w1") is None


def test_unheld_job_is_claimed_normally(tmp_path):
    _enqueue(tmp_path, [("HP", 149, "inner_disciple", "2026-12-07"), ("HP", 150, "inner_disciple", "2026-12-08")])
    job = automation_db.claim_next_release_job(tmp_path, "w1")
    assert job and job["chapter"] == 149


def test_clearing_the_flag_releases_the_job(tmp_path):
    _enqueue(tmp_path, [("HP", 149, "inner_disciple", "2026-12-07")])
    _hold(tmp_path, "HP", 149, "inner_disciple")
    assert automation_db.claim_next_release_job(tmp_path, "w1") is None
    conn = sqlite3.connect(str(tmp_path / "automation_state.db"))
    row = conn.execute("select job_id,payload_json from release_automation_jobs").fetchone()
    payload = json.loads(row[1]); payload["heldFor"] = ""
    conn.execute("update release_automation_jobs set payload_json=? where job_id=?", (json.dumps(payload), row[0])); conn.commit(); conn.close()
    assert automation_db.claim_next_release_job(tmp_path, "w1")["chapter"] == 149


def test_other_novel_is_unaffected_by_a_hold(tmp_path):
    _enqueue(tmp_path, [("HP", 149, "inner_disciple", "2026-12-07"), ("SF", 127, "inner_disciple", "2026-12-07")])
    _hold(tmp_path, "HP", 149, "inner_disciple")
    job = automation_db.claim_next_release_job(tmp_path, "w1")
    assert job and job["abbr"] == "SF"


def test_empty_payload_does_not_crash_claim(tmp_path):
    _enqueue(tmp_path, [("SF", 127, "inner_disciple", "2026-12-07")])
    conn = sqlite3.connect(str(tmp_path / "automation_state.db"))
    conn.execute("update release_automation_jobs set payload_json=''"); conn.commit(); conn.close()
    assert automation_db.claim_next_release_job(tmp_path, "w1")["abbr"] == "SF"


import pytest as _pytest_clock


@_pytest_clock.fixture(autouse=True)
def _claim_clock_after_all_fixture_dates(monkeypatch):
    """claim_next_release_job now also requires scheduled_for <= today; these tests use future-dated fixtures, so pin the DB clock
    (utc_now_text) after them.  Intentional test change for the scheduled_for claim guard; test_release_claim_scheduled_for.py covers the guard."""
    import automation_db
    monkeypatch.setattr(automation_db, "utc_now_text", lambda: "2099-01-01 00:00:00")
