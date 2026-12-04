import json
import shutil
import subprocess
import sys
import urllib.error

from tools import release_worker_kick as rk


def _fake(status, started=None, after=None, posts_queue=None):
    posts, logs = [], []
    calls = {"n": 0}

    def get():
        calls["n"] += 1
        s = status if calls["n"] == 1 or after is None else after
        if isinstance(s, Exception):
            raise s
        return s

    def post():
        posts.append(1)
        if posts_queue is not None:
            return posts_queue[len(posts) - 1]
        return started or {"ok": True, "started": True, "preflight": {"ready": True}}

    return get, post, logs, posts


def run(status, **kw):
    started = kw.pop("started", None)
    after = kw.pop("after", None)
    posts_queue = kw.pop("posts_queue", None)
    get, post, logs, posts = _fake(status, started, after, posts_queue)
    kw.setdefault("ready_fn", lambda: True)
    kw.setdefault("sleep_fn", lambda s: None)
    result = rk.kick(get_status_fn=get, post_start_fn=post, log_fn=logs.append,
                     simulate_fn=lambda: {"wouldClaim": None}, now_fn=lambda: "T", **kw)
    return result, posts, logs


PENDING = {"counts": {"pending": 5}, "runtime": {"running": False}}


def test_starts_when_pending_and_idle_and_logs():
    result, posts, logs = run(PENDING, after={"counts": {"pending": 5}, "runtime": {"running": False, "attempted": 0}})
    assert posts == [1] and result["action"] == "started" and result["attempted"] == 0 and logs == [result]


def test_already_running_does_not_post():
    result, posts, _ = run({"counts": {"pending": 5}, "runtime": {"running": True, "workerId": "w1"}})
    assert posts == [] and result["reason"] == "already_running"


def test_operator_pause_or_stop_is_respected():
    for flag in ("paused", "stopped"):
        result, posts, _ = run({"counts": {"pending": 5}, "runtime": {flag: True}})
        assert posts == [] and result["reason"] == "paused_or_stopped_by_operator"


def test_nothing_pending_does_not_post():
    result, posts, _ = run({"counts": {"verified": 3, "blocked": 2}, "runtime": {}})
    assert posts == [] and result["reason"] == "nothing_pending"


def test_retrying_counts_as_pending():
    result, posts, _ = run({"counts": {"retrying": 1}, "runtime": {}})
    assert posts == [1]


def test_server_down_is_logged_not_raised():
    result, posts, logs = run(urllib.error.URLError("refused"))
    assert posts == [] and result["reason"] == "server_unreachable" and logs


def test_dry_run_never_posts_and_reports_claim():
    result, posts, _ = run(PENDING, dry_run=True)
    assert posts == [] and result["action"] == "dry_run" and result["wouldClaim"] is None


def test_endpoint_already_running_answer_is_not_an_error():
    result, posts, _ = run(PENDING, started={"ok": True, "alreadyRunning": True})
    assert result["action"] == "not_started" and result["alreadyRunning"] is True


def test_log_is_appended_atomically_and_trimmed(tmp_path):
    p = tmp_path / "log.json"
    for i in range(rk.LOG_KEEP + 5):
        rk.append_log({"i": i}, p)
    data = json.loads(p.read_text(encoding="utf-8"))
    assert len(data) == rk.LOG_KEEP and data[-1]["i"] == rk.LOG_KEEP + 4 and not p.with_suffix(".tmp").exists()


BRIDGE_DOWN = "Existing Chrome is not reachable at http://127.0.0.1:9222. Close Chrome, restart it with --remote-debugging-port=9222, then retry. Details: Connection refused"
PREFLIGHT_REFUSED = {
    "ok": False,
    "started": False,
    "message": "Release automation did not start because its browser preflight failed.",
    "preflight": {
        "ready": False,
        "checks": {"chromeBridge": False, "playwrightRuntime": True, "queueReadable": True},
        "browser": BRIDGE_DOWN,
        "pendingJobs": 247,
        "issues": [BRIDGE_DOWN],
    },
}
PREFLIGHT_REFUSED_MULTI = {
    "ok": False,
    "started": False,
    "message": "Release automation did not start because its browser preflight failed.",
    "preflight": {
        "ready": False,
        "checks": {"chromeBridge": False, "playwrightRuntime": False, "queueReadable": True},
        "browser": BRIDGE_DOWN,
        "issues": [BRIDGE_DOWN, "Playwright runtime is missing."],
    },
}
PREFLIGHT_OK = {"ok": True, "started": True, "preflight": {"ready": True, "checks": {"chromeBridge": True}, "issues": []}}


def test_preflight_failure_logs_every_issue_and_exits_nonzero():
    # Playwright is also failed, so this is not an only-bridge refusal and must not retry the POST.
    result, posts, logs = run(PENDING, started=PREFLIGHT_REFUSED_MULTI)
    assert posts == [1]
    assert result["action"] == "not_started" and result["reason"] == "preflight_failed"
    assert result["preflightReady"] is False
    assert BRIDGE_DOWN in result["preflightIssues"]
    assert "Release automation did not start because its browser preflight failed." in result["preflightIssues"]
    assert "check failed: chromeBridge" in result["preflightIssues"]
    assert "check failed: playwrightRuntime" in result["preflightIssues"]
    assert result["preflightChecks"]["chromeBridge"] is False
    assert logs == [result]
    assert rk.kick_exit_code(result) == 2
    text = rk.format_preflight_failure(result)
    assert "PREFLIGHT_FAILED" in text and "preflightReady: false" in text
    assert BRIDGE_DOWN in text and "check failed: chromeBridge" in text


def test_main_exits_nonzero_on_preflight_failure(capsys, monkeypatch):
    monkeypatch.setattr(rk, "kick", lambda **kw: {
        "action": "not_started", "reason": "preflight_failed", "preflightReady": False,
        "preflightIssues": [BRIDGE_DOWN], "dryRun": False,
    })
    assert rk.main([]) == 2
    captured = capsys.readouterr()
    assert '"preflightReady": false' in captured.out.lower() or '"preflightReady": false' in captured.out
    assert "PREFLIGHT_FAILED" in captured.err and BRIDGE_DOWN in captured.err


def test_already_running_and_nothing_claimable_still_exit_zero():
    result, posts, _ = run(PENDING, started={"ok": True, "alreadyRunning": True})
    assert result["action"] == "not_started" and result["alreadyRunning"] is True
    assert result["reason"] == "posted_start" and rk.kick_exit_code(result) == 0
    result, posts, _ = run(PENDING, started={
        "ok": True, "started": False, "nothingClaimable": True,
        "preflight": {"ready": True, "checks": {"chromeBridge": True}, "issues": []},
    })
    assert result["nothingClaimable"] is True and result["preflightReady"] is True
    assert rk.kick_exit_code(result) == 0 and posts == [1]


def test_server_unreachable_and_start_failed_still_exit_nonzero():
    result, posts, _ = run(urllib.error.URLError("refused"))
    assert rk.kick_exit_code(result) == 2 and posts == []
    def boom():
        raise TimeoutError("start timed out")
    result = rk.kick(get_status_fn=lambda: PENDING, post_start_fn=boom, log_fn=lambda e: None,
                     sleep_fn=lambda s: None, simulate_fn=lambda: {}, now_fn=lambda: "T",
                     ready_fn=lambda: True)
    assert result["reason"] == "start_failed" and rk.kick_exit_code(result) == 2


def test_successful_start_exit_zero_includes_preflight_ready():
    result, posts, _ = run(
        PENDING,
        started={"ok": True, "started": True, "preflight": {"ready": True, "checks": {"chromeBridge": True}, "issues": []}},
        after={"counts": {"pending": 5}, "runtime": {"running": True, "attempted": 1}},
    )
    assert result["action"] == "started" and result["preflightReady"] is True
    assert result["preflightIssues"] == [] and rk.kick_exit_code(result) == 0 and posts == [1]


def test_waits_for_bridge_before_post():
    state = {"n": 0}
    sleeps = []
    clock = {"t": 0.0}

    def ready():
        state["n"] += 1
        return state["n"] >= 3

    def sleep(seconds):
        sleeps.append(seconds)
        clock["t"] += seconds

    result, posts, _ = run(
        PENDING,
        ready_fn=ready,
        sleep_fn=sleep,
        clock_fn=lambda: clock["t"],
        wait_seconds=300,
        poll_seconds=15,
        settle_seconds=0,
    )
    assert posts == [1] and result["action"] == "started"
    assert sleeps == [15, 15, 0] and state["n"] == 3


def test_bridge_down_after_wait_exits_preflight_failed_without_post():
    sleeps = []
    clock = {"t": 0.0}

    def sleep(seconds):
        sleeps.append(seconds)
        clock["t"] += seconds

    result, posts, logs = run(
        PENDING,
        ready_fn=lambda: False,
        sleep_fn=sleep,
        clock_fn=lambda: clock["t"],
        wait_seconds=45,
        poll_seconds=15,
    )
    assert posts == []
    assert result["action"] == "not_started" and result["reason"] == "preflight_failed"
    assert result["preflightReady"] is False and result["preflightChecks"]["chromeBridge"] is False
    assert any("9222" in item and "45s" in item for item in result["preflightIssues"])
    assert rk.kick_exit_code(result) == 2
    assert sleeps == [15, 15, 15]
    assert logs == [result]


def test_only_bridge_refusal_retries_post_once_after_wait():
    sleeps = []
    result, posts, _ = run(
        PENDING,
        posts_queue=[PREFLIGHT_REFUSED, PREFLIGHT_OK],
        after={"counts": {"pending": 5}, "runtime": {"running": True, "attempted": 1}},
        ready_fn=lambda: True,
        sleep_fn=sleeps.append,
        settle_seconds=6,
    )
    assert posts == [1, 1]
    assert result["action"] == "started" and result["preflightReady"] is True
    assert result.get("bridgeRetry") is True
    assert rk.kick_exit_code(result) == 0
    assert 6 in sleeps


def test_only_bridge_refusal_stays_failed_after_one_retry():
    result, posts, _ = run(PENDING, started=PREFLIGHT_REFUSED, ready_fn=lambda: True)
    assert posts == [1, 1]
    assert result["action"] == "not_started" and result["reason"] == "preflight_failed"
    assert result["preflightReady"] is False
    assert BRIDGE_DOWN in result["preflightIssues"]
    assert rk.kick_exit_code(result) == 2


def test_non_bridge_refusal_does_not_retry_post():
    result, posts, _ = run(PENDING, started=PREFLIGHT_REFUSED_MULTI, ready_fn=lambda: True)
    assert posts == [1] and result["reason"] == "preflight_failed"


def test_dry_run_does_not_wait_for_bridge():
    calls = {"n": 0}

    def ready():
        calls["n"] += 1
        return False

    result, posts, _ = run(PENDING, dry_run=True, ready_fn=ready)
    assert posts == [] and result["action"] == "dry_run" and calls["n"] == 0


def test_issues_are_only_chrome_bridge_helper():
    _, issues, checks = rk.preflight_fields(PREFLIGHT_REFUSED)
    assert rk.issues_are_only_chrome_bridge(issues, checks)
    _, issues, checks = rk.preflight_fields(PREFLIGHT_REFUSED_MULTI)
    assert not rk.issues_are_only_chrome_bridge(issues, checks)


def test_kick_wrapper_is_crlf_and_imports_committed_main(tmp_path):
    wrapper = tmp_path / "grok-jobs" / "release_worker_kick.py"
    rk.write_kick_wrapper(wrapper)
    data = wrapper.read_bytes()
    assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")
    assert not data.startswith(b"\xef\xbb\xbf")
    assert b"from tools.release_worker_kick import main" in data
    tools = tmp_path / "tools"
    tools.mkdir()
    shutil.copy(rk.__file__, tools / "release_worker_kick.py")
    tools.joinpath("__init__.py").write_text("", encoding="utf-8")
    done = subprocess.run([sys.executable, str(wrapper), "--help"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert "dry-run" in done.stdout
