"""A stale chapterReleaseQueue date must never make a stage due early or overwrite release_status.

Release date of record = the live job's scheduled_for (pending/retrying/running/prepared/verified); the queue date
is used only when the chapter+stage has no live job."""
import datetime

import app
import automation_db
import release_planner


def _enq(root, specs, status="pending"):
    automation_db.enqueue_release_jobs(
        root, [{"abbr": a, "chapter": c, "stage": s, "scheduledFor": d, "date": d} for a, c, s, d in specs], status=status
    )


def _queue(*assignments):
    return {"schemaVersion": 1, "rotationIndex": 0, "errors": [], "assignments": list(assignments)}


def _assignment(abbr, chapter, inner, path, rr):
    return {"key": f"{abbr}-{chapter}", "abbr": abbr, "chapter": chapter, "innerDiscipleDate": inner,
            "pathInitiateDate": path, "royalRoadDate": rr}


LIVE = {("EN", 144, "inner_disciple"): "2026-12-10", ("EN", 144, "path_initiate"): "2026-12-23",
        ("EN", 144, "royal_road"): "2027-01-26"}


def _use_live(monkeypatch, live=LIVE, queue=None):
    monkeypatch.setattr(app, "live_release_job_dates", lambda *a, **k: dict(live))
    queue = queue or _queue(_assignment("EN", 144, "2026-12-04", "2026-12-11", "2026-12-18"))
    monkeypatch.setattr(app, "load_state_snapshot_from_database", lambda key, root=None: queue if key == "chapterReleaseQueue" else None)
    monkeypatch.setattr(app, "chapter_ledger_entry", lambda abbr, chapter: {})


def _due(today):
    items = [app.release_queue_assignment_status(i) for i in app.load_chapter_release_queue()["assignments"]]
    return release_planner.release_stage_due_targets(items, today=today, include_prepared=True, include_scheduled=False)


def test_db_live_dates_exclude_cancelled_blocked_and_failed(tmp_path):
    _enq(tmp_path, [("EN", 144, "inner_disciple", "2026-12-10")])
    _enq(tmp_path, [("EN", 144, "path_initiate", "2026-12-23")], status="cancelled")
    _enq(tmp_path, [("EN", 144, "royal_road", "2027-01-26")], status="blocked")
    _enq(tmp_path, [("HP", 10, "inner_disciple", "2026-11-02")], status="verified")
    live = automation_db.live_release_job_dates(tmp_path)
    assert live == {("EN", 144, "inner_disciple"): "2026-12-10", ("HP", 10, "inner_disciple"): "2026-11-02"}


def test_queue_date_earlier_than_job_date_is_not_due(monkeypatch):
    _use_live(monkeypatch)
    # queue says Inner 12/4, Path 12/11, RR 12/18; the jobs say 12/10, 12/23, 1/26
    assert _due("2026-12-04") == []
    assert _due("2026-12-09") == []
    assert [(t["key"], t["stage"], t["date"]) for t in _due("2026-12-10")] == [("EN-144", "inner_disciple", "2026-12-10")]
    assert [t["stage"] for t in _due("2026-12-23")] == ["inner_disciple", "path_initiate"]


def test_stage_without_live_job_falls_back_to_queue_date(monkeypatch):
    live = {("EN", 144, "inner_disciple"): "2026-12-10"}      # path/royal have no live job (cancelled duplicates)
    _use_live(monkeypatch, live)
    got = app.load_chapter_release_queue()["assignments"][0]
    assert (got["innerDiscipleDate"], got["pathInitiateDate"], got["royalRoadDate"]) == ("2026-12-10", "2026-12-11", "2026-12-18")


def test_automate_due_dry_run_lists_nothing_before_job_date(monkeypatch):
    _use_live(monkeypatch)
    monkeypatch.setattr(app, "ensure_chapter_release_queue", lambda *a, **k: app.load_chapter_release_queue())
    monkeypatch.setattr(app, "chapter_release_upload_queue_status", lambda refresh=False: {"today": "2026-12-04"})
    result = app.automate_due_release_uploads(dry_run=True, include_scheduled=False)
    assert result["planned"] == []
    monkeypatch.setattr(app, "chapter_release_upload_queue_status", lambda refresh=False: {"today": "2026-12-10"})
    result = app.automate_due_release_uploads(dry_run=True, include_scheduled=False)
    assert [(p["key"], [s["stage"] for s in p["stages"]]) for p in result["planned"]] == [("EN-144", ["inner_disciple"])]


def test_upload_and_prepare_resolve_assignment_dates_from_job():
    # apply_live_job_dates is what upload_chapter_review_tabs, prepare_chapter_release_stage and the completion gate call
    import pytest
    mp = pytest.MonkeyPatch()
    try:
        _use_live(mp)
        resolved = app.apply_live_job_dates(dict(_assignment("EN", 144, "2026-12-04", "2026-12-11", "2026-12-18")))
    finally:
        mp.undo()
    assert (resolved["innerDiscipleDate"], resolved["pathInitiateDate"], resolved["royalRoadDate"]) == ("2026-12-10", "2026-12-23", "2027-01-26")


def test_remember_release_dates_does_not_overwrite_with_stale_queue_dates(monkeypatch):
    _use_live(monkeypatch)
    store = {"chapters": {"EN-144": {"abbr": "EN", "chapter": 144}}}
    monkeypatch.setattr(app, "load_release_status", lambda: store)
    monkeypatch.setattr(app, "save_release_status", lambda data: None)
    entry = app.remember_release_dates("EN", 144, {"innerDiscipleDate": "2026-12-04", "pathInitiateDate": "2026-12-11",
                                                    "royalRoadDate": "2026-12-18"}, "patreon-draft")
    assert (entry["innerDiscipleDate"], entry["pathInitiateDate"], entry["royalRoadDate"]) == ("2026-12-10", "2026-12-23", "2027-01-26")
    # a chapter with no live job keeps the caller's dates
    entry = app.remember_release_dates("SF", 999, {"innerDiscipleDate": "2027-02-01"}, "weekday-release-queue")
    assert entry["innerDiscipleDate"] == "2027-02-01"


def test_patreon_publish_date_comes_from_remembered_job_date(monkeypatch):
    # patreon_draft_payload reads the dates back from remember_release_dates' return value
    _use_live(monkeypatch)
    store = {"chapters": {}}
    monkeypatch.setattr(app, "load_release_status", lambda: store)
    monkeypatch.setattr(app, "save_release_status", lambda data: None)
    remembered = app.remember_release_dates("EN", 144, {"innerDiscipleDate": "2026-12-04"}, "patreon-draft")
    assert remembered["innerDiscipleDate"] == "2026-12-10"
