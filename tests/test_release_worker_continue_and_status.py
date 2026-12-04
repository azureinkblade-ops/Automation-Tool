"""Release worker: a failed job is logged and the worker continues; "nothing claimable" is not reported as "all complete"."""
import app


def _run_worker(monkeypatch, jobs, fail_ids, tmp_status):
    app.RELEASE_AUTOMATION_STOP.clear(); app.RELEASE_AUTOMATION_PAUSE.clear()
    queue = list(jobs)
    monkeypatch.setattr(app.automation_db, "recover_stale_release_jobs", lambda *a, **k: 0)
    monkeypatch.setattr(app.automation_db, "claim_next_release_job", lambda root, wid: queue.pop(0) if queue else None)
    monkeypatch.setattr(app.automation_db, "update_release_job", lambda root, jid, status, **f: tmp_status.append((jid, status, f.get("lastError", ""))))
    monkeypatch.setattr(app, "_save_release_automation_runtime", lambda **k: None)
    ran = []

    def run(job):
        ran.append(job["jobId"])
        if job["jobId"] in fail_ids:
            raise RuntimeError(fail_ids[job["jobId"]])
    monkeypatch.setattr(app, "run_release_automation_job", run)
    app.release_automation_worker("w", 0)
    return ran


def _job(i):
    return {"jobId": i, "novel": "SF", "chapter": 127, "stage": "inner_disciple", "attemptCount": 3, "maxAttempts": 3}


def test_non_retryable_failure_does_not_stop_the_worker(monkeypatch):
    status = []
    ran = _run_worker(monkeypatch, [_job("a"), _job("b"), _job("c")], {"a": "Royal Road docs read failed: x not enabled yet"}, status)
    assert ran == ["a", "b", "c"]
    assert status[0][0] == "a" and status[0][1] == "blocked"


def test_systemic_failure_still_stops_the_worker(monkeypatch):
    status = []
    ran = _run_worker(monkeypatch, [_job("a"), _job("b")], {"a": "connection refused by chrome"}, status)
    assert ran == ["a"]


def test_start_reports_nothing_claimable_not_all_complete(monkeypatch):
    monkeypatch.setattr(app, "reconcile_completed_release_job_results", lambda: {})
    monkeypatch.setattr(app.automation_db, "recover_stale_release_jobs", lambda *a, **k: 0)
    monkeypatch.setattr(app, "release_automation_preflight", lambda: {"ready": True, "pendingJobs": 0})
    monkeypatch.setattr(app, "release_automation_status", lambda *a, **k: {"counts": {"blocked": 5}})
    out = app.start_release_automation(1)
    assert out["started"] is False and out["nothingClaimable"] is True and out["alreadyComplete"] is False
    assert "Nothing claimable" in out["message"] and "complete" not in out["message"].lower().replace("not complete", "")


import pytest as _pytest_clock


@_pytest_clock.fixture(autouse=True)
def _claim_clock_after_all_fixture_dates(monkeypatch):
    """claim_next_release_job now also requires scheduled_for <= today; these tests use future-dated fixtures, so pin the DB clock
    (utc_now_text) after them.  Intentional test change for the scheduled_for claim guard; test_release_claim_scheduled_for.py covers the guard."""
    import automation_db
    monkeypatch.setattr(automation_db, "utc_now_text", lambda: "2099-01-01 00:00:00")
