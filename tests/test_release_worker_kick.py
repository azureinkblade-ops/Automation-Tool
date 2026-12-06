import json
from pathlib import Path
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
    launch_exit = kw.pop("launch_exit", 0)
    launch_timed_out = kw.pop("launch_timed_out", False)
    launches = kw.pop("launches", None)
    get, post, logs, posts = _fake(status, started, after, posts_queue)
    kw.setdefault("ready_fn", lambda: True)
    kw.setdefault("sleep_fn", lambda s: None)
    if "launch_fn" not in kw:
        def _launch():
            if launches is not None:
                launches.append(1)
            return {
                "exitCode": None if launch_timed_out else launch_exit,
                "timedOut": bool(launch_timed_out),
                "error": "timeout" if launch_timed_out else "",
            }
        kw["launch_fn"] = _launch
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
    # port-down check consumes the first ready() call, then wait polls twice until up; settle_seconds=0
    assert sleeps == [15, 0] and state["n"] == 3
    assert result.get("helperLaunched") is True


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
    assert result.get("helperLaunched") is True
    assert result.get("helperLaunchExit") == 0
    assert any("helper launch exit code: 0" in item for item in result["preflightIssues"])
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

    launches = []
    result, posts, _ = run(PENDING, dry_run=True, ready_fn=ready, launches=launches)
    assert posts == [] and result["action"] == "dry_run" and calls["n"] == 0
    assert launches == [] and result.get("helperLaunched") is not True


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


def test_already_up_does_not_launch_helper():
    launches = []
    result, posts, _ = run(PENDING, launches=launches, ready_fn=lambda: True)
    assert posts == [1] and result["action"] == "started"
    assert launches == [] and result.get("helperLaunched") is not True


def test_port_down_launches_helper_then_waits_then_posts():
    state = {"n": 0}
    launches = []

    def ready():
        state["n"] += 1
        return state["n"] >= 2

    result, posts, _ = run(
        PENDING,
        ready_fn=ready,
        launches=launches,
        launch_exit=0,
        sleep_fn=lambda s: None,
        settle_seconds=0,
        wait_seconds=300,
        poll_seconds=15,
        clock_fn=lambda: 0.0,
    )
    # clock stays 0 so wait_for_chrome_bridge only does the immediate ready check after launch
    assert launches == [1]
    assert result.get("helperLaunched") is True and result.get("helperLaunchExit") == 0
    assert posts == [1] and result["action"] == "started"


def test_launch_timeout_is_logged_and_still_waits_without_post_if_down():
    launches = []
    clock = {"t": 0.0}

    def sleep(seconds):
        clock["t"] += seconds

    result, posts, _ = run(
        PENDING,
        ready_fn=lambda: False,
        launches=launches,
        launch_timed_out=True,
        sleep_fn=sleep,
        clock_fn=lambda: clock["t"],
        wait_seconds=45,
        poll_seconds=15,
    )
    assert launches == [1] and posts == []
    assert result["reason"] == "preflight_failed" and rk.kick_exit_code(result) == 2
    assert result.get("helperLaunchTimedOut") is True
    assert any("helper launch timed out" in item for item in result["preflightIssues"])


def test_only_bridge_refusal_launches_helper_once_before_retry_if_port_down():
    launches = []
    posts_seen = {"n": 0}

    def usable():
        if posts_seen["n"] == 0:
            return True
        return len(launches) > 0

    def get():
        if posts_seen["n"] == 0:
            return PENDING
        return {"counts": {"pending": 5}, "runtime": {"running": True, "attempted": 1}}

    def post():
        posts_seen["n"] += 1
        if posts_seen["n"] == 1:
            return PREFLIGHT_REFUSED
        return PREFLIGHT_OK

    result = rk.kick(
        get_status_fn=get,
        post_start_fn=post,
        log_fn=lambda e: None,
        simulate_fn=lambda: {},
        now_fn=lambda: "T",
        sleep_fn=lambda s: None,
        settle_seconds=0,
        usable_fn=usable,
        launch_fn=lambda: (launches.append(1) or {"exitCode": 0, "timedOut": False, "error": ""}),
    )
    posts = [1] * posts_seen["n"]
    assert posts == [1, 1]
    assert launches == [1]
    assert result.get("bridgeRetry") is True
    assert result.get("retryHelperLaunched") is True and result.get("retryHelperLaunchExit") == 0
    assert result.get("helperLaunched") is not True
    assert result["action"] == "started" and rk.kick_exit_code(result) == 0


def test_only_bridge_refusal_stays_failed_without_second_post_if_retry_launch_still_down():
    launches = []
    clock = {"t": 0.0}
    posts_seen = {"n": 0}

    def sleep(seconds):
        clock["t"] += seconds

    def port():
        # Up at kick start (before any POST); down when we consider the retry.
        return posts_seen["n"] == 0

    def usable():
        return posts_seen["n"] == 0

    def get():
        if posts_seen["n"] == 0:
            return PENDING
        return {"counts": {"pending": 5}, "runtime": {"running": False}}

    def post():
        posts_seen["n"] += 1
        if posts_seen["n"] == 1:
            return PREFLIGHT_REFUSED
        raise AssertionError("second POST must not run when the retry wait stays down")

    result = rk.kick(
        get_status_fn=get,
        post_start_fn=post,
        log_fn=lambda e: None,
        simulate_fn=lambda: {},
        now_fn=lambda: "T",
        sleep_fn=sleep,
        clock_fn=lambda: clock["t"],
        port_ready_fn=port,
        usable_fn=usable,
        launch_fn=lambda: (launches.append(1) or {"exitCode": 2, "timedOut": False, "error": ""}),
        wait_seconds=45,
        poll_seconds=15,
        settle_seconds=0,
    )
    assert posts_seen["n"] == 1
    assert launches == [1]
    assert result["reason"] == "preflight_failed" and result.get("bridgeRetry") is True
    assert result.get("retryHelperLaunched") is True and result.get("retryHelperLaunchExit") == 2
    assert any("retry helper launch exit code: 2" in item for item in result["preflightIssues"])
    assert rk.kick_exit_code(result) == 2


def test_profile_picker_only_is_not_usable_and_does_not_post():
    launches = []
    clock = {"t": 0.0}

    def sleep(seconds):
        clock["t"] += seconds

    result, posts, _ = run(
        PENDING,
        port_ready_fn=lambda: True,
        ready_fn=lambda: False,
        launches=launches,
        sleep_fn=sleep,
        clock_fn=lambda: clock["t"],
        wait_seconds=45,
        poll_seconds=15,
    )
    assert posts == []
    assert launches == [1] and result.get("helperLaunched") is True
    assert result["reason"] == "preflight_failed" and rk.kick_exit_code(result) == 2


class _FakeHttp:
    def __init__(self, body, status=200):
        self.status = status
        self._body = body if isinstance(body, bytes) else body.encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_chrome_bridge_usable_rejects_profile_picker_only(monkeypatch):
    def urlopen(url, timeout=2.0):
        if "/json/list" in str(url):
            return _FakeHttp('[{"type":"page","url":"chrome://profile-picker"}]')
        return _FakeHttp("{}", status=200)

    monkeypatch.setattr(rk.urllib.request, "urlopen", urlopen)
    assert rk.chrome_bridge_ready() is True
    assert rk.chrome_bridge_usable() is False


def test_chrome_bridge_usable_accepts_a_non_picker_page(monkeypatch):
    def urlopen(url, timeout=2.0):
        if "/json/list" in str(url):
            return _FakeHttp(
                '[{"type":"page","url":"chrome://profile-picker"},'
                '{"type":"page","url":"https://www.patreon.com/posts"}]'
            )
        return _FakeHttp("{}", status=200)

    monkeypatch.setattr(rk.urllib.request, "urlopen", urlopen)
    assert rk.chrome_bridge_usable() is True


def test_launch_helper_is_hidden_timed_and_pins_default_profile(tmp_path):
    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        class Done:
            returncode = 0
        return Done()

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    launcher = scripts / "launch_chrome_helper.ps1"
    launcher.write_text('$ProfileDirectory = "Default"\n--profile-directory=$ProfileDirectory\n', encoding="utf-8")
    result = rk.launch_chrome_helper(root=tmp_path, timeout_seconds=45, run_fn=fake_run)
    assert result["exitCode"] == 0 and result["timedOut"] is False
    cmd = captured["args"]
    assert cmd[0] == "powershell.exe"
    assert "-WindowStyle" in cmd and "Hidden" in cmd
    assert "-File" in cmd and str(launcher) in cmd
    assert captured["timeout"] == 45
    assert captured.get("stdin") is not None
    source = Path(rk.__file__).resolve().parents[1] / "scripts" / "launch_chrome_helper.ps1"
    assert rk.helper_launcher_pins_default_profile(source.read_text(encoding="utf-8"))


def test_launch_helper_timeout_is_recorded(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "launch_chrome_helper.ps1").write_text("placeholder", encoding="utf-8")

    def boom(**kwargs):
        raise rk.subprocess.TimeoutExpired(cmd=kwargs.get("args"), timeout=kwargs.get("timeout"))

    result = rk.launch_chrome_helper(root=tmp_path, timeout_seconds=5, run_fn=boom)
    assert result["timedOut"] is True and result["exitCode"] is None and result["error"] == "timeout"
