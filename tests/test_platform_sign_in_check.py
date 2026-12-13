from tools import platform_sign_in_check as check


def _idle_kwargs():
    return {
        "status_fn": lambda: {"runtime": {"running": False}},
        "task_state_fn": lambda: "Ready",
    }


def test_redacted_url_drops_query_fragment_and_userinfo():
    assert check.redacted_url("https://www.patreon.com/login?ru=https://www.patreon.com/posts#x") == "https://www.patreon.com/login"
    assert check.redacted_url("https://user:pass@www.royalroad.com/account/login?ReturnUrl=%2Fauthor-dashboard") == "https://www.royalroad.com/account/login"
    assert check.redacted_url("https://www.royalroad.com/author-dashboard") == "https://www.royalroad.com/author-dashboard"


def test_patreon_signed_in_vs_login_redirect():
    assert check.classify_patreon_signed_in("https://www.patreon.com/posts")
    assert check.classify_patreon_signed_in("https://www.patreon.com/home")
    assert not check.classify_patreon_signed_in("https://www.patreon.com/login")
    assert not check.classify_patreon_signed_in("https://www.patreon.com/login?ru=/posts")
    assert not check.classify_patreon_signed_in("https://login.patreon.com/?redirect=https://www.patreon.com/posts")
    assert not check.classify_patreon_signed_in("https://www.patreon.com/auth/login")


def test_royal_road_signed_in_vs_login_redirect():
    assert check.classify_royal_road_signed_in("https://www.royalroad.com/author-dashboard")
    assert check.classify_royal_road_signed_in("https://www.royalroad.com/author-dashboard/notifications")
    assert not check.classify_royal_road_signed_in("https://www.royalroad.com/account/login")
    assert not check.classify_royal_road_signed_in("https://www.royalroad.com/account/login?ReturnUrl=/author-dashboard")
    assert not check.classify_royal_road_signed_in("https://www.royalroad.com/login")


def test_run_reports_signed_out_without_touching_chrome():
    def fake_check(target):
        url = "https://www.patreon.com/login" if target["id"] == "patreon" else "https://www.royalroad.com/author-dashboard"
        return {
            "id": target["id"],
            "label": target["label"],
            "signedIn": check.classify_signed_in(target["id"], url),
            "url": check.redacted_url(url),
        }

    result = check.run_sign_in_check(available_fn=lambda: True, check_one_fn=fake_check, **_idle_kwargs())
    assert result["ok"] is True and result["bridgeReady"] is True
    assert result["signedIn"] is False
    assert result["targets"][0]["signedIn"] is False and result["targets"][0]["url"] == "https://www.patreon.com/login"
    assert result["targets"][1]["signedIn"] is True
    assert "David has to sign in himself" in result["message"]
    assert "Patreon" in result["message"]


def test_run_reports_both_signed_in():
    def fake_check(target):
        url = target["url"]
        return {
            "id": target["id"],
            "label": target["label"],
            "signedIn": True,
            "url": check.redacted_url(url),
        }

    result = check.run_sign_in_check(available_fn=lambda: True, check_one_fn=fake_check, **_idle_kwargs())
    assert result["signedIn"] is True and "David has to sign in" not in result["message"]


def test_bridge_down_does_not_open_tabs():
    called = {"n": 0}

    def fake_check(_target):
        called["n"] += 1
        raise AssertionError("must not open a tab when the bridge is down")

    result = check.run_sign_in_check(available_fn=lambda: False, check_one_fn=fake_check, **_idle_kwargs())
    assert result["bridgeReady"] is False and result["signedIn"] is False and called["n"] == 0
    assert "David has to start the helper and sign in himself" in result["message"]


def test_check_one_closes_tab_after_classifying():
    closed = []

    def open_tab(_base, url):
        return {"id": "tab-1", "url": url}

    def wait(_base, tab_id):
        assert tab_id == "tab-1"
        return "https://www.patreon.com/login?ru=/posts"

    result = check.check_one(
        check.TARGETS[0],
        open_tab_fn=open_tab,
        wait_fn=wait,
        close_tab_fn=lambda _base, tab_id: closed.append(tab_id),
    )
    assert result["signedIn"] is False and result["url"] == "https://www.patreon.com/login"
    assert closed == ["tab-1"]


def test_release_worker_running_from_status_matches_kick_workerRunning():
    assert check.release_worker_running_from_status({"runtime": {"running": True, "workerId": "w1"}}) is True
    assert check.release_worker_running_from_status({"runtime": {"running": False}}) is False
    assert check.release_worker_running_from_status({"runtime": {}}) is False
    assert check.release_worker_running_from_status({"counts": {"pending": 1}}) is False
    assert check.release_worker_running_from_status(None) is False


def test_parse_schtasks_status_and_running():
    output = "Folder: \\\nHostName:      DAVIDS-PC\nTaskName:      \\AzureInkbladeReleaseWorker\nStatus:        Running\nLogon Mode:    Interactive only\n"
    assert check.parse_schtasks_status(output) == "Running"
    assert check.task_state_is_running("Running")
    assert check.task_state_is_running(" running ")
    assert not check.task_state_is_running("Ready")
    assert not check.task_state_is_running("Disabled")
    ready = "TaskName: \\AzureInkbladeReleaseWorker\nStatus: Ready\n"
    assert check.parse_schtasks_status(ready) == "Ready"
    try:
        check.parse_schtasks_status("TaskName: \\AzureInkbladeReleaseWorker\n")
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected missing Status to fail")


def test_query_task_state_raises_on_schtasks_failure():
    class Done:
        returncode = 1
        stdout = ""
        stderr = "ERROR: The system cannot find the file specified.\n"

    try:
        check.query_release_worker_task_state(run_fn=lambda *a, **k: Done())
    except RuntimeError as exc:
        assert "cannot find the file" in str(exc).lower() or "ERROR" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def _refuse_kwargs(status=None, task="Ready", status_exc=None, task_exc=None):
    def status_fn():
        if status_exc:
            raise status_exc
        return status if status is not None else {"runtime": {"running": False}}

    def task_state_fn():
        if task_exc:
            raise task_exc
        return task

    called = {"n": 0}

    def fake_check(_target):
        called["n"] += 1
        raise AssertionError("must not open a tab when the worker is active")

    return status_fn, task_state_fn, fake_check, called


def test_run_refuses_when_status_reports_worker_running():
    status_fn, task_state_fn, fake_check, called = _refuse_kwargs(
        status={"runtime": {"running": True, "workerId": "w1"}}, task="Ready",
    )
    result = check.run_sign_in_check(
        available_fn=lambda: True, check_one_fn=fake_check,
        status_fn=status_fn, task_state_fn=task_state_fn,
    )
    assert result["ok"] is False and result["reason"] == "worker_active"
    assert result["workerRunning"] is True and result["taskState"] == "Ready"
    assert result["targets"] == [] and called["n"] == 0
    assert "worker_active" in result["message"]


def test_run_refuses_when_release_worker_task_is_running():
    status_fn, task_state_fn, fake_check, called = _refuse_kwargs(
        status={"runtime": {"running": False}}, task="Running",
    )
    result = check.run_sign_in_check(
        available_fn=lambda: True, check_one_fn=fake_check,
        status_fn=status_fn, task_state_fn=task_state_fn,
    )
    assert result["reason"] == "worker_active" and result["taskState"] == "Running"
    assert result["workerRunning"] is False and called["n"] == 0


def test_run_fail_closed_when_status_check_errors():
    status_fn, task_state_fn, fake_check, called = _refuse_kwargs(
        status_exc=ConnectionError("status refused"), task="Ready",
    )
    result = check.run_sign_in_check(
        available_fn=lambda: True, check_one_fn=fake_check,
        status_fn=status_fn, task_state_fn=task_state_fn,
        db_activity_fn=lambda: (_ for _ in ()).throw(OSError("db unreadable")),
    )
    assert result["reason"] == "worker_active" and called["n"] == 0
    assert "status:" in result["workerCheckError"] and "ConnectionError" in result["workerCheckError"]
    assert "db:OSError" in result["workerCheckError"]


def test_run_fail_closed_when_task_state_check_errors():
    status_fn, task_state_fn, fake_check, called = _refuse_kwargs(
        status={"runtime": {"running": False}}, task_exc=RuntimeError("schtasks failed"),
    )
    result = check.run_sign_in_check(
        available_fn=lambda: True, check_one_fn=fake_check,
        status_fn=status_fn, task_state_fn=task_state_fn,
    )
    assert result["reason"] == "worker_active" and called["n"] == 0
    assert "task:" in result["workerCheckError"] and "schtasks failed" in result["workerCheckError"]


def test_main_exits_nonzero_on_worker_active(capsys, monkeypatch):
    monkeypatch.setattr(check, "run_sign_in_check", lambda: {
        "ok": False, "reason": "worker_active", "workerRunning": True,
        "taskState": "Ready", "signedIn": False, "bridgeReady": False, "targets": [],
        "message": "Refused: the release worker is active (worker_active).",
    })
    assert check.main([]) == 2
    captured = capsys.readouterr()
    assert '"reason": "worker_active"' in captured.out



# --- status endpoint timeout must not be a false worker_active (2026-12-12 8:00 AM) ---

def test_status_timeout_with_idle_db_and_ready_task_is_not_worker_active():
    def status_fn():
        raise TimeoutError("timed out")
    probe = check.inspect_release_worker(
        status_fn=status_fn, task_state_fn=lambda: "Ready", db_activity_fn=lambda: False,
    )
    assert probe["reason"] == ""
    assert probe["workerRunning"] is False
    assert probe["workerCheckError"].startswith("status_fallback:status:TimeoutError")


def test_status_timeout_with_db_job_in_flight_is_worker_active():
    def status_fn():
        raise TimeoutError("timed out")
    probe = check.inspect_release_worker(
        status_fn=status_fn, task_state_fn=lambda: "Ready", db_activity_fn=lambda: True,
    )
    assert probe["reason"] == "worker_active" and probe["workerRunning"] is True


def test_status_timeout_with_running_task_is_worker_active():
    def status_fn():
        raise TimeoutError("timed out")
    probe = check.inspect_release_worker(
        status_fn=status_fn, task_state_fn=lambda: "Running", db_activity_fn=lambda: False,
    )
    assert probe["reason"] == "worker_active"


def test_run_sign_in_check_proceeds_when_status_times_out_but_worker_idle():
    seen = []
    def status_fn():
        raise TimeoutError("timed out")
    def one(target):
        seen.append(target["id"])
        return {"id": target["id"], "signedIn": True, "finalUrl": target["url"]}
    result = check.run_sign_in_check(
        available_fn=lambda: True, check_one_fn=one, status_fn=status_fn,
        task_state_fn=lambda: "Ready", db_activity_fn=lambda: False,
    )
    assert result.get("reason") != "worker_active"
    assert seen == ["patreon", "royalroad"]


def _make_jobs_db(path, rows):
    import sqlite3
    conn = sqlite3.connect(path)
    conn.execute("create table release_automation_jobs (job_key text, status text, started_at text, completed_at text)")
    conn.executemany("insert into release_automation_jobs values (?,?,?,?)", rows)
    conn.commit(); conn.close()


def test_db_activity_idle_when_only_completed_or_old_jobs(tmp_path):
    import time
    db = tmp_path / "automation_state.db"
    now = time.mktime(time.strptime("2026-12-12 08:00:00", "%Y-%m-%d %H:%M:%S"))
    _make_jobs_db(db, [
        ("a", "verified", "2026-12-12 07:50:00", "2026-12-12 07:51:00"),
        ("b", "pending", "", ""),
        ("c", "blocked", "2026-12-09 14:15:00", ""),
    ])
    assert check.db_release_worker_activity(db, now=now) is False


def test_db_activity_true_for_running_or_recent_unfinished(tmp_path):
    import time
    now = time.mktime(time.strptime("2026-12-12 08:00:00", "%Y-%m-%d %H:%M:%S"))
    db1 = tmp_path / "one.db"
    _make_jobs_db(db1, [("a", "running", "2026-12-12 06:00:00", "")])
    assert check.db_release_worker_activity(db1, now=now) is True
    db2 = tmp_path / "two.db"
    _make_jobs_db(db2, [("b", "retrying", "2026-12-12 07:40:00", "")])
    assert check.db_release_worker_activity(db2, now=now) is True


def test_db_activity_missing_db_raises(tmp_path):
    import pytest
    with pytest.raises(FileNotFoundError):
        check.db_release_worker_activity(tmp_path / "nope.db")
