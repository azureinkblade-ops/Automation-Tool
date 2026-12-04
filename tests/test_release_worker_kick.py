import json
import urllib.error

from tools import release_worker_kick as rk


def _fake(status, started=None, after=None):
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
        return started or {"ok": True, "started": True, "preflight": {"ready": True}}

    return get, post, logs, posts


def run(status, **kw):
    started = kw.pop("started", None)
    after = kw.pop("after", None)
    get, post, logs, posts = _fake(status, started, after)
    result = rk.kick(get_status_fn=get, post_start_fn=post, log_fn=logs.append, sleep_fn=lambda s: None,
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
