"""Read-only Patreon and Royal Road sign-in check via the helper Chrome on port 9222.

Opens each destination in a new tab on the already-running debug Chrome, reports
signedIn from the final host+path only (login redirect vs logged-in page), then
closes that tab. Never reads, prints, or exports cookies, storage, or query strings.
Does not start the release worker, does not POST /api/release-automation-start,
and does not change the existing browser session.

Refuses to run (reason worker_active) while the release worker is active:
the same runtime.running field preflight/status reports as workerRunning, plus
the AzureInkbladeReleaseWorker scheduled task state. If the status endpoint
errors or times out, a read-only release_automation_jobs check stands in for it;
any error in that fallback or the task check fails closed (worker_active) and no
tab is opened.
"""
from __future__ import annotations

import argparse
import subprocess
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

CHROME_BRIDGE_URL = "http://127.0.0.1:9222"
STATUS_URL = "http://127.0.0.1:8765/api/release-automation-status"
RELEASE_WORKER_TASK_NAME = "AzureInkbladeReleaseWorker"
REASON_WORKER_ACTIVE = "worker_active"
PATREON_CREATOR_POSTS_URL = "https://www.patreon.com/posts"
ROYAL_ROAD_AUTHOR_DASHBOARD_URL = "https://www.royalroad.com/author-dashboard"
NAVIGATION_TIMEOUT_SECONDS = 30.0
NAVIGATION_POLL_SECONDS = 0.5

TARGETS = (
    {"id": "patreon", "label": "Patreon creator posts", "url": PATREON_CREATOR_POSTS_URL},
    {"id": "royalroad", "label": "Royal Road author dashboard", "url": ROYAL_ROAD_AUTHOR_DASHBOARD_URL},
)


def redacted_url(url: str) -> str:
    """Scheme, host, and path only. Query, fragment, userinfo, and tokens are dropped."""
    parsed = urlparse(str(url or "").strip())
    if not parsed.scheme and not parsed.netloc:
        path = parsed.path or ""
        return path.split("?", 1)[0].split("#", 1)[0]
    host = parsed.hostname or parsed.netloc.split("@")[-1].split(":")[0]
    if parsed.port:
        netloc = f"{host}:{parsed.port}"
    else:
        netloc = host or parsed.netloc.split("@")[-1]
    path = parsed.path or ""
    return f"{parsed.scheme}://{netloc}{path}"


def _host_path(url: str) -> tuple[str, str]:
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or parsed.netloc.split("@")[-1].split(":")[0] or "").lower()
    path = (parsed.path or "/").lower()
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return host, path


def classify_patreon_signed_in(final_url: str) -> bool:
    """True when the tab stayed on a logged-in Patreon page, not a login redirect."""
    host, path = _host_path(final_url)
    if not host:
        return False
    if host == "login.patreon.com" or host.endswith(".login.patreon.com"):
        return False
    if "patreon.com" not in host:
        return False
    if path == "/login" or path.startswith("/login/") or path.startswith("/auth") or "/login" in path:
        return False
    return True


def classify_royal_road_signed_in(final_url: str) -> bool:
    """True when the tab landed on the author dashboard, not a login redirect."""
    host, path = _host_path(final_url)
    if not host or "royalroad.com" not in host:
        return False
    if path == "/account/login" or path.startswith("/account/login"):
        return False
    if path == "/login" or path.startswith("/login/"):
        return False
    return "author-dashboard" in path


def classify_signed_in(target_id: str, final_url: str) -> bool:
    if target_id == "patreon":
        return classify_patreon_signed_in(final_url)
    if target_id == "royalroad":
        return classify_royal_road_signed_in(final_url)
    raise ValueError(f"unknown target: {target_id}")


def _http_json(url: str, method: str = "GET", timeout: float = 10.0) -> Any:
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
    if not raw.strip():
        return {}
    return json.loads(raw)


def chrome_bridge_available(base_url: str = CHROME_BRIDGE_URL, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(base_url, timeout=timeout) as response:
            return 200 <= int(getattr(response, "status", 200) or 200) < 500
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def release_worker_running_from_status(status: Mapping[str, Any] | None) -> bool:
    """True when /api/release-automation-status reports runtime.running (kick's workerRunning)."""
    status = status or {}
    runtime = status.get("runtime") if isinstance(status.get("runtime"), dict) else {}
    return bool(runtime.get("running"))


def parse_schtasks_status(output: str) -> str:
    """Return the Status field from ``schtasks /Query /FO LIST`` output."""
    for line in str(output or "").splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("status:"):
            value = stripped.split(":", 1)[1].strip()
            if value:
                return value
    raise RuntimeError("schtasks output had no Status field")


def task_state_is_running(state: str) -> bool:
    return str(state or "").strip().lower() == "running"


def fetch_release_automation_status(url: str = STATUS_URL, timeout: float = 20.0) -> dict[str, Any]:
    payload = _http_json(url, timeout=timeout)
    if not isinstance(payload, dict):
        raise RuntimeError("release-automation-status returned a non-object")
    return payload


def query_release_worker_task_state(*, run_fn: Callable[..., Any] | None = None) -> str:
    """Query AzureInkbladeReleaseWorker via schtasks. Raises if the state cannot be read."""
    run = subprocess.run if run_fn is None else run_fn
    done = run(
        ["schtasks", "/Query", "/TN", RELEASE_WORKER_TASK_NAME, "/FO", "LIST", "/V"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if int(getattr(done, "returncode", 1) or 0) != 0:
        err = (getattr(done, "stderr", None) or getattr(done, "stdout", None) or "schtasks failed")
        raise RuntimeError(str(err).strip()[:300] or "schtasks failed")
    return parse_schtasks_status(getattr(done, "stdout", "") or "")


RELEASE_DB_PATH = Path(__file__).resolve().parent.parent / "automation_state.db"
DB_RECENT_START_SECONDS = 45 * 60


def db_release_worker_activity(
    db_path: Path | str | None = None,
    *,
    now: float | None = None,
    recent_seconds: int = DB_RECENT_START_SECONDS,
) -> bool:
    """Read-only fallback: True when release_automation_jobs shows a job in flight.

    A job is in flight when its status is running/retrying-in-progress, or it was
    started within recent_seconds and has not completed. Raises if the DB cannot be read.
    """
    path = Path(db_path) if db_path is not None else RELEASE_DB_PATH
    if not path.exists():
        raise FileNotFoundError(str(path))
    uri = "file:" + urllib.parse.quote(str(path).replace("\\", "/")) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        rows = conn.execute(
            "select status, started_at, completed_at from release_automation_jobs "
            "where status = 'running' or (started_at <> '' and started_at is not null "
            "and (completed_at = '' or completed_at is null))"
        ).fetchall()
    finally:
        conn.close()
    current = time.time() if now is None else now
    for status, started_at, _completed in rows:
        if str(status or "") == "running":
            return True
        try:
            started = time.mktime(time.strptime(str(started_at)[:19], "%Y-%m-%d %H:%M:%S"))
        except (TypeError, ValueError):
            continue
        if 0 <= current - started <= recent_seconds:
            return True
    return False


def inspect_release_worker(
    *,
    status_fn: Callable[[], Mapping[str, Any]] | None = None,
    task_state_fn: Callable[[], str] | None = None,
    db_activity_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Report whether the release worker is active.

    The primary signal is runtime.running from /api/release-automation-status. When that
    endpoint errors or times out (it can hang on :8765 while no worker runs, which used to
    surface as a false worker_active), fall back to the read-only release_automation_jobs
    table: no in-flight job plus a non-Running scheduled task means idle. The fallback is
    recorded in workerCheckError (prefix status_fallback:) so callers that require a clean
    status check, such as the Chrome close policy, still refuse. Any fallback error, or a
    task state read failure, fails closed as worker_active.
    """
    info: dict[str, Any] = {
        "reason": "",
        "workerRunning": False,
        "taskState": "",
        "workerCheckError": "",
    }
    status_error = ""
    try:
        status = (status_fn or fetch_release_automation_status)()
        info["workerRunning"] = release_worker_running_from_status(status)
    except Exception as exc:
        status_error = f"status:{type(exc).__name__}:{str(exc)[:200]}"
    try:
        state = (task_state_fn or query_release_worker_task_state)()
        info["taskState"] = str(state or "")
    except Exception as exc:  # fail closed
        info["reason"] = REASON_WORKER_ACTIVE
        info["workerCheckError"] = (status_error + ";" if status_error else "") + f"task:{type(exc).__name__}:{str(exc)[:200]}"
        return info
    if status_error:
        try:
            db_active = bool((db_activity_fn or db_release_worker_activity)())
        except Exception as exc:  # fail closed
            info["reason"] = REASON_WORKER_ACTIVE
            info["workerCheckError"] = f"{status_error};db:{type(exc).__name__}:{str(exc)[:200]}"
            return info
        info["workerRunning"] = db_active
        info["workerCheckError"] = f"status_fallback:{status_error};db_active={db_active}"
    if info["workerRunning"] or task_state_is_running(info["taskState"]):
        info["reason"] = REASON_WORKER_ACTIVE
    return info


def _worker_active_result(probe: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "ok": False,
        "reason": REASON_WORKER_ACTIVE,
        "workerRunning": bool(probe.get("workerRunning")),
        "taskState": str(probe.get("taskState") or ""),
        "workerCheckError": str(probe.get("workerCheckError") or ""),
        "signedIn": False,
        "bridgeReady": False,
        "targets": [],
        "message": "Refused: the release worker is active (worker_active).",
    }


def _list_targets(base_url: str) -> list[dict[str, Any]]:
    payload = _http_json(f"{base_url.rstrip('/')}/json")
    return payload if isinstance(payload, list) else []


def _open_tab(base_url: str, url: str) -> dict[str, Any]:
    # Prefer PUT /json/new (current Chrome) and fall back to GET if needed.
    encoded = urllib.parse.quote(url, safe=":/")
    new_url = f"{base_url.rstrip('/')}/json/new?{encoded}"
    last_exc: Exception | None = None
    for method in ("PUT", "GET"):
        try:
            payload = _http_json(new_url, method=method, timeout=15.0)
            if isinstance(payload, dict) and payload.get("id"):
                return payload
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_exc = exc
    raise RuntimeError(f"could not open a new Chrome tab: {last_exc}")


def _close_tab(base_url: str, target_id: str) -> None:
    close_url = f"{base_url.rstrip('/')}/json/close/{urllib.parse.quote(target_id, safe='')}"
    try:
        urllib.request.urlopen(urllib.request.Request(close_url, method="GET"), timeout=10.0).read()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        try:
            urllib.request.urlopen(urllib.request.Request(close_url, method="PUT"), timeout=10.0).read()
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            pass


def _current_url(base_url: str, target_id: str) -> str:
    for item in _list_targets(base_url):
        if str(item.get("id") or "") == target_id:
            return str(item.get("url") or "")
    return ""


def _wait_for_navigation(
    base_url: str,
    target_id: str,
    *,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout_seconds: float = NAVIGATION_TIMEOUT_SECONDS,
    poll_seconds: float = NAVIGATION_POLL_SECONDS,
) -> str:
    deadline = clock_fn() + timeout_seconds
    last = _current_url(base_url, target_id)
    stable = 0
    while clock_fn() < deadline:
        sleep_fn(poll_seconds)
        current = _current_url(base_url, target_id)
        if current and current == last and not current.startswith("chrome://") and current not in {"about:blank", "about:newtab"}:
            host, _path = _host_path(current)
            if host and not current.startswith("data:"):
                stable += 1
                if stable >= 2:
                    return current
        else:
            stable = 0
        last = current or last
    return last


def check_one(
    target: Mapping[str, str],
    *,
    base_url: str = CHROME_BRIDGE_URL,
    open_tab_fn: Callable[[str, str], dict[str, Any]] | None = None,
    wait_fn: Callable[[str, str], str] | None = None,
    close_tab_fn: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    target_id = str(target["id"])
    start_url = str(target["url"])
    opener = open_tab_fn or _open_tab
    waiter = wait_fn or (lambda _base, tab_id: _wait_for_navigation(_base, tab_id))
    closer = close_tab_fn or _close_tab
    tab_id = ""
    try:
        opened = opener(base_url, start_url)
        tab_id = str(opened.get("id") or "")
        final_url = waiter(base_url, tab_id) or str(opened.get("url") or "")
        signed_in = classify_signed_in(target_id, final_url)
        return {
            "id": target_id,
            "label": target.get("label") or target_id,
            "signedIn": bool(signed_in),
            "url": redacted_url(final_url),
        }
    finally:
        if tab_id:
            closer(base_url, tab_id)


def run_sign_in_check(
    *,
    base_url: str = CHROME_BRIDGE_URL,
    available_fn: Callable[[], bool] | None = None,
    check_one_fn: Callable[[Mapping[str, str]], dict[str, Any]] | None = None,
    status_fn: Callable[[], Mapping[str, Any]] | None = None,
    task_state_fn: Callable[[], str] | None = None,
    inspect_fn: Callable[[], Mapping[str, Any]] | None = None,
    db_activity_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    probe = inspect_fn() if inspect_fn is not None else inspect_release_worker(
        status_fn=status_fn, task_state_fn=task_state_fn, db_activity_fn=db_activity_fn,
    )
    if probe.get("reason") == REASON_WORKER_ACTIVE:
        return _worker_active_result(probe)
    available = chrome_bridge_available if available_fn is None else available_fn
    if not available():
        return {
            "ok": False,
            "bridgeReady": False,
            "signedIn": False,
            "message": f"Helper Chrome is not reachable at {base_url}. David has to start the helper and sign in himself.",
            "targets": [],
        }
    checker = check_one_fn or (lambda target: check_one(target, base_url=base_url))
    targets = [checker(item) for item in TARGETS]
    all_signed_in = all(bool(item.get("signedIn")) for item in targets) if targets else False
    unsigned = [item["label"] for item in targets if not item.get("signedIn")]
    message = "signed in" if all_signed_in else (
        "David has to sign in himself: " + ", ".join(unsigned) + "."
    )
    return {
        "ok": True,
        "bridgeReady": True,
        "signedIn": all_signed_in,
        "message": message,
        "targets": targets,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Patreon and Royal Road sign-in check via Chrome 9222")
    parser.parse_args(argv)
    result = run_sign_in_check()
    # Only host+path is present on each target.url; no cookies, storage, or query strings.
    print(json.dumps(result, indent=1))
    if result.get("reason") == REASON_WORKER_ACTIVE:
        return 2
    if not result.get("bridgeReady"):
        return 2
    return 0 if result.get("signedIn") else 1


if __name__ == "__main__":
    sys.exit(main())
