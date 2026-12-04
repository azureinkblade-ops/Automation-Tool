"""Prepare Due must not open a second Patreon/RR draft for a stage that is already prepared."""
import app


def test_prepare_due_skips_already_prepared_hp149_inner(monkeypatch):
    assignment = {
        "key": "HP-149", "abbr": "HP", "chapter": 149,
        "innerDiscipleDate": "2026-12-07", "pathInitiateDate": "2026-12-14", "royalRoadDate": "2027-01-05",
    }
    ledger = {
        "patreonInnerDiscipleDraftPrepared": True,
        "patreonInnerDisciplePosted": False,
        "patreonDraftFolder": r"C:\tmp\release-hp-149",
    }
    monkeypatch.setattr(app, "ensure_chapter_release_queue", lambda *a, **k: {"assignments": [assignment]})
    monkeypatch.setattr(app, "load_chapter_release_queue", lambda *a, **k: {"assignments": [assignment]})
    monkeypatch.setattr(app, "apply_live_job_dates", lambda item: item)
    monkeypatch.setattr(app, "chapter_ledger_entry", lambda abbr, chapter: dict(ledger))
    monkeypatch.setattr(app, "live_release_job_dates", lambda *a, **k: {("HP", 149, "inner_disciple"): "2026-12-07"})
    due = {"today": "2026-12-07", "due": [{"stage": "inner_disciple", "assignment": assignment}]}
    monkeypatch.setattr(app, "chapter_release_upload_queue_status", lambda refresh=True: due)

    called = {"draft": 0, "remember": 0}

    def boom_draft(*a, **k):
        called["draft"] += 1
        raise AssertionError("build_patreon_draft must not run for an already-prepared stage")

    monkeypatch.setattr(app, "build_patreon_draft", boom_draft)
    monkeypatch.setattr(app, "remember_release_dates", lambda *a, **k: called.__setitem__("remember", called["remember"] + 1))

    result = app.prepare_due_chapter_releases()
    assert called["draft"] == 0
    assert called["remember"] == 0
    assert len(result["prepared"]) == 1
    skip = result["prepared"][0]
    assert skip["alreadyPrepared"] is True
    assert skip["skipped"] is True
    assert skip["assignment"]["key"] == "HP-149"
    assert "already prepared" in skip["message"].lower()
    assert "No new draft was opened" in skip["message"]


def test_prepare_chapter_release_stage_is_idempotent_when_inner_is_already_prepared(monkeypatch):
    assignment = {
        "key": "HP-149", "abbr": "HP", "chapter": 149,
        "innerDiscipleDate": "2026-12-07", "pathInitiateDate": "2026-12-14", "royalRoadDate": "2027-01-05",
    }
    monkeypatch.setattr(app, "ensure_chapter_release_queue", lambda *a, **k: {"assignments": [assignment]})
    monkeypatch.setattr(app, "apply_live_job_dates", lambda item: item)
    monkeypatch.setattr(app, "chapter_ledger_entry", lambda abbr, chapter: {
        "patreonInnerDiscipleDraftPrepared": True,
        "patreonInnerDisciplePosted": False,
    })
    monkeypatch.setattr(app, "chapter_release_upload_queue_status", lambda refresh=True: {"due": []})
    monkeypatch.setattr(app, "build_patreon_draft", lambda *a, **k: (_ for _ in ()).throw(AssertionError("draft")))
    result = app.prepare_chapter_release_stage("HP-149", "inner_disciple")
    assert result["alreadyPrepared"] is True and result["skipped"] is True
