"""Prepare Due skips already prepared or posted stages when picking the next one, so every due stage is reachable. Failed prepares stay retryable."""
from datetime import date

import app


def test_prepare_due_skips_already_prepared_hp149_inner(monkeypatch):
    """HP-149 Inner is prepared-but-not-posted; Prepare Due must not open a second draft, and must move on."""
    prepared_item = {
        "key": "HP-149", "abbr": "HP", "chapter": 149,
        "innerDiscipleDate": "2026-12-07", "pathInitiateDate": "2026-12-14", "royalRoadDate": "2027-01-05",
        "innerPrepared": True, "innerPosted": False,
    }
    next_item = {
        "key": "EN-144", "abbr": "EN", "chapter": 144,
        "innerDiscipleDate": "2026-12-07", "pathInitiateDate": "2026-12-14", "royalRoadDate": "2027-01-05",
        "innerPrepared": False, "innerPosted": False,
    }
    due = {"today": "2026-12-07", "due": [
        {"stage": "inner_disciple", "assignment": prepared_item},
        {"stage": "inner_disciple", "assignment": next_item},
    ]}
    monkeypatch.setattr(app, "chapter_release_upload_queue_status", lambda refresh=True: due)
    called = {"draft_keys": []}

    def fake_prepare(key, stage):
        if key == "HP-149":
            raise AssertionError("already-prepared HP-149 must be skipped before prepare_chapter_release_stage")
        called["draft_keys"].append((key, stage))
        return {"stage": stage, "assignment": {"key": key}, "skipped": False, "folder": "C:\\tmp\\" + key}

    monkeypatch.setattr(app, "prepare_chapter_release_stage", fake_prepare)
    result = app.prepare_due_chapter_releases()
    assert called["draft_keys"] == [("EN-144", "inner_disciple")]
    assert len(result["prepared"]) == 1
    assert result["prepared"][0]["assignment"]["key"] == "EN-144"
    assert all(row.get("key") != "HP-149" for row in result["prepared"])
    # other Patreon dues wait until the next press
    assert any(err.get("key") == "HP-149" for err in result["errors"]) is False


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


def _status_assignment(key, abbr, chapter, **flags):
    item = {
        "key": key, "abbr": abbr, "chapter": chapter, "novel": abbr,
        "innerDiscipleDate": flags.pop("innerDiscipleDate", "2026-12-07"),
        "pathInitiateDate": flags.pop("pathInitiateDate", "2026-12-14"),
        "royalRoadDate": flags.pop("royalRoadDate", "2027-01-05"),
        "innerPosted": False, "innerPrepared": False,
        "pathPosted": False, "pathPrepared": False,
        "royalRoadPosted": False, "royalRoadPrepared": False,
        "needsRoyalRoadReview": False,
    }
    item.update(flags)
    return item


def test_due_list_includes_every_unprepared_due_stage_and_skips_prepared_or_posted(monkeypatch):
    items = [
        _status_assignment("HP-149", "HP", 149, innerPrepared=True),  # prepared: not in due
        _status_assignment("EN-144", "EN", 144),
        _status_assignment("SF-132", "SF", 132),
        _status_assignment("HA-120", "HA", 120, innerPosted=True),  # posted: not in due
        _status_assignment("HP-150", "HP", 150, innerDiscipleDate="2026-12-21"),  # not yet due
        _status_assignment("SF-86", "SF", 86, royalRoadDate="2026-12-07"),  # RR due same day
    ]
    monkeypatch.setattr(app, "iso_today", lambda: date(2026, 12, 7))
    monkeypatch.setattr(app, "ensure_chapter_release_queue", lambda *a, **k: {"assignments": items, "errors": []})
    monkeypatch.setattr(app, "release_queue_assignment_status", lambda item: dict(item))
    monkeypatch.setattr(app, "release_upload_path_status", lambda: {})
    monkeypatch.setattr(app, "active_chapter_path_status", lambda: {})
    monkeypatch.setattr(app, "release_workflow_path_labels", lambda: {})
    monkeypatch.setattr(app, "release_queue_guardrails", lambda *a, **k: [])
    status = app.chapter_release_upload_queue_status()
    keys = [(row["assignment"]["key"], row["stage"]) for row in status["due"]]
    assert ("HP-149", "inner_disciple") not in keys
    assert ("HA-120", "inner_disciple") not in keys
    assert ("HP-150", "inner_disciple") not in keys
    assert ("EN-144", "inner_disciple") in keys
    assert ("SF-132", "inner_disciple") in keys
    assert ("SF-86", "royal_road") in keys
    # more than one inner can be due at once (the old [0]-per-stage bug)
    assert keys.count(("EN-144", "inner_disciple")) == 1
    assert sum(1 for k, s in keys if s == "inner_disciple") >= 2


def test_prepare_due_reaches_all_seven_unprepared_stages_across_presses_without_duplicate_drafts(monkeypatch):
    chapters = [
        ("EN-144", "EN", 144, "inner_disciple"),
        ("HA-120", "HA", 120, "inner_disciple"),
        ("HP-149", "HP", 149, "inner_disciple"),
        ("SF-132", "SF", 132, "inner_disciple"),
        ("EN-145", "EN", 145, "inner_disciple"),
        ("HA-121", "HA", 121, "inner_disciple"),
        ("SF-86", "SF", 86, "royal_road"),
    ]
    ledger_prepared = set()
    drafts = []

    def queue_status(refresh=True):
        due = []
        for key, abbr, chapter, stage in chapters:
            prepared = key in ledger_prepared
            flags = {"innerPrepared": prepared, "royalRoadPrepared": prepared} if stage != "royal_road" else {
                "innerPrepared": False, "royalRoadPrepared": prepared,
            }
            item = _status_assignment(key, abbr, chapter, **flags)
            if not prepared:
                due.append({"stage": stage, "assignment": item})
        return {"today": "2026-12-07", "due": due}

    def fake_prepare(key, stage):
        assert key not in ledger_prepared, f"duplicate draft for {key}"
        drafts.append((key, stage))
        ledger_prepared.add(key)
        return {"stage": stage, "assignment": {"key": key}, "skipped": False}

    monkeypatch.setattr(app, "chapter_release_upload_queue_status", queue_status)
    monkeypatch.setattr(app, "prepare_chapter_release_stage", fake_prepare)
    monkeypatch.setattr(app, "iso_today", lambda: date(2026, 12, 7))

    reached = []
    for _ in range(10):
        result = app.prepare_due_chapter_releases()
        if not result["prepared"] and not result["errors"]:
            break
        reached.extend(row["assignment"]["key"] for row in result["prepared"])

    # First press prepares the first Patreon stage and the Royal Road stage (RR is not blocked
    # by the one-Patreon-editor gate). Later presses walk the remaining inners one at a time.
    expected = ['EN-144', 'SF-86', 'HA-120', 'HP-149', 'SF-132', 'EN-145', 'HA-121']
    expected_drafts = [
        ('EN-144', 'inner_disciple'),
        ('SF-86', 'royal_road'),
        ('HA-120', 'inner_disciple'),
        ('HP-149', 'inner_disciple'),
        ('SF-132', 'inner_disciple'),
        ('EN-145', 'inner_disciple'),
        ('HA-121', 'inner_disciple'),
    ]
    assert reached == expected
    assert drafts == expected_drafts
    assert len(drafts) == len(set(drafts)) == 7


def test_failed_prepare_stays_retryable_and_does_not_block_forever(monkeypatch):
    items = [
        _status_assignment("EN-144", "EN", 144),
        _status_assignment("HP-149", "HP", 149),
    ]
    attempts = {"EN-144": 0}

    def queue_status(refresh=True):
        due = []
        for item in items:
            if not item["innerPrepared"]:
                due.append({"stage": "inner_disciple", "assignment": item})
        return {"due": due}

    def fake_prepare(key, stage):
        if key == "EN-144" and attempts["EN-144"] == 0:
            attempts["EN-144"] += 1
            raise RuntimeError("Patreon helper failed")
        if key == "EN-144":
            items[0]["innerPrepared"] = True
        else:
            items[1]["innerPrepared"] = True
        return {"stage": stage, "assignment": {"key": key}, "skipped": False}

    monkeypatch.setattr(app, "chapter_release_upload_queue_status", queue_status)
    monkeypatch.setattr(app, "prepare_chapter_release_stage", fake_prepare)
    first = app.prepare_due_chapter_releases()
    # A failed stage is recorded as an error and is not marked prepared, so it stays due.
    # The same press can still pick the next unprepared stage (failure does not start a Patreon editor).
    assert first["errors"][0]["key"] == "EN-144"
    assert [row["assignment"]["key"] for row in first["prepared"]] == ["HP-149"]
    second = app.prepare_due_chapter_releases()
    assert [row["assignment"]["key"] for row in second["prepared"]] == ["EN-144"]
    third = app.prepare_due_chapter_releases()
    assert third["prepared"] == [] and third["errors"] == []
