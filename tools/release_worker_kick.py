"""Kick the release worker (idempotent).

The release worker (app.py ``release_automation_worker``) is not a daemon: it claims jobs until nothing is claimable and then exits, and nothing
starts it on a schedule. A Windows scheduled task runs this script a few times a day; it POSTs ``/api/release-automation-start`` only when that
is useful and safe, and records every decision in ``grok-jobs/release_worker_kick_log.json``.

It does nothing (and says why in the log) when: the server is unreachable, a worker is already running, the operator paused or stopped the
worker, or no job is pending/retrying. Job selection is entirely the app's ``claim_next_release_job`` (scheduled_for guard, heldFor, order rules);
this script never touches the DB except in ``--dry-run``, where it replays the claim on a throw-away copy.

stdlib only; no secrets are read.

    python release_worker_kick.py              # kick
    python release_worker_kick.py --dry-run    # decide + simulate the claim on a DB copy, POST nothing
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

ROOT = Path(os.environ.get("RELEASE_KICK_ROOT") or r"C:\Users\David\Documents\Automation tool")
BASE_URL = "http://127.0.0.1:8765"
LOG_PATH = ROOT / "grok-jobs" / "release_worker_kick_log.json"
LOG_KEEP = 300
SETTLE_SECONDS = 6.0


def _http(method: str, url: str, timeout: float = 60.0) -> dict[str, Any]:
    request = urllib.request.Request(url, data=(b"{}" if method == "POST" else None), method=method,
                                     headers={"Content-Type": "application/json"} if method == "POST" else {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


def get_status(base_url: str = BASE_URL) -> dict[str, Any]:
    return _http("GET", f"{base_url}/api/release-automation-status", timeout=20.0)


def post_start(base_url: str = BASE_URL) -> dict[str, Any]:
    return _http("POST", f"{base_url}/api/release-automation-start", timeout=90.0)


def simulate_claim(root: Path = ROOT) -> dict[str, Any]:
    """Replay claim_next_release_job against a throw-away copy of the DB. Returns {"wouldClaim": <job|None>}."""
    db = Path(root) / "automation_state.db"
    tmp = Path(tempfile.mkdtemp(prefix="release-kick-dry-"))
    try:
        src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        dst = sqlite3.connect(tmp / "automation_state.db")
        src.backup(dst)
        dst.close()
        src.close()
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        import automation_db  # the app's own claim query

        job = automation_db.claim_next_release_job(tmp, "release-kick-dry-run")
        brief = None if not job else {"novel": job.get("novel"), "chapter": job.get("chapter"), "stage": job.get("stage"),
                                      "scheduledFor": str(job.get("scheduledFor") or "")[:10]}
        return {"wouldClaim": brief}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def append_log(entry: dict[str, Any], log_path: Path = LOG_PATH) -> None:
    try:
        existing = json.loads(log_path.read_text(encoding="utf-8")) if log_path.is_file() else []
        if not isinstance(existing, list):
            existing = []
    except (OSError, ValueError):
        existing = []
    existing.append(entry)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = log_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing[-LOG_KEEP:], indent=1), encoding="utf-8")
    os.replace(tmp, log_path)


def preflight_fields(started: dict[str, Any] | None) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Pull every preflight issue out of a /api/release-automation-start response."""
    started = started or {}
    preflight = started.get("preflight") if isinstance(started.get("preflight"), dict) else {}
    checks = preflight.get("checks") if isinstance(preflight.get("checks"), dict) else {}
    issues: list[str] = []
    seen: set[str] = set()

    def add(item: Any) -> None:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            issues.append(text)

    for item in preflight.get("issues") or []:
        add(item)
    browser = str(preflight.get("browser") or "").strip()
    if browser and preflight.get("ready") is False:
        add(browser)
    message = str(started.get("message") or "").strip()
    if message and (preflight.get("ready") is False or started.get("ok") is False):
        add(message)
    for name, ok in checks.items():
        if not ok:
            add(f"check failed: {name}")
    return preflight, issues, checks


def kick_exit_code(result: Mapping[str, Any]) -> int:
    """Non-zero when the scheduled start was refused, so Task Scheduler records a failure."""
    if result.get("reason") in {"server_unreachable", "start_failed", "preflight_failed"}:
        return 2
    if result.get("action") == "not_started" and result.get("preflightReady") is False:
        return 2
    return 0


def format_preflight_failure(result: Mapping[str, Any]) -> str:
    issues = [str(i) for i in (result.get("preflightIssues") or []) if str(i).strip()]
    lines = [
        "PREFLIGHT_FAILED: start refused; Task Scheduler should record a failure.",
        "preflightReady: false",
    ]
    if issues:
        lines.append("issues:")
        lines.extend("  - " + item for item in issues)
    else:
        fallback = str(result.get("preflightBrowser") or result.get("message") or "preflight failed").strip()
        lines.append(fallback)
    return "\n".join(lines)


def kick(
    *,
    dry_run: bool = False,
    get_status_fn: Callable[[], dict[str, Any]] = get_status,
    post_start_fn: Callable[[], dict[str, Any]] = post_start,
    simulate_fn: Callable[[], dict[str, Any]] = simulate_claim,
    log_fn: Callable[[dict[str, Any]], None] = append_log,
    sleep_fn: Callable[[float], None] = time.sleep,
    settle_seconds: float = SETTLE_SECONDS,
    now_fn: Callable[[], str] = lambda: time.strftime("%Y-%m-%d %H:%M:%S"),
) -> dict[str, Any]:
    entry: dict[str, Any] = {"at": now_fn(), "dryRun": bool(dry_run), "action": "", "reason": ""}

    def finish(action: str, reason: str, **extra: Any) -> dict[str, Any]:
        entry.update(action=action, reason=reason, **extra)
        try:
            log_fn(entry)
        except Exception as exc:  # logging must never turn a decision into a crash
            entry["logError"] = str(exc)[:200]
        return entry

    try:
        status = get_status_fn()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return finish("skipped", "server_unreachable", error=str(exc)[:200])
    counts = status.get("counts") if isinstance(status.get("counts"), dict) else {}
    runtime = status.get("runtime") if isinstance(status.get("runtime"), dict) else {}
    pending = int(counts.get("pending") or 0) + int(counts.get("retrying") or 0)
    entry["counts"] = counts
    if runtime.get("running"):
        return finish("skipped", "already_running", workerId=runtime.get("workerId"))
    if runtime.get("paused") or runtime.get("stopped"):
        return finish("skipped", "paused_or_stopped_by_operator")
    if not pending:
        return finish("skipped", "nothing_pending")
    if dry_run:
        sim = simulate_fn()
        return finish("dry_run", "would_post_start", pending=pending, **sim)
    try:
        started = post_start_fn()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return finish("error", "start_failed", error=str(exc)[:200], pending=pending)
    attempted = None
    if started.get("started"):
        sleep_fn(settle_seconds)
        try:
            after = get_status_fn()
            after_runtime = after.get("runtime") if isinstance(after.get("runtime"), dict) else {}
            attempted = after_runtime.get("attempted")
            entry["workerRunning"] = bool(after_runtime.get("running"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            pass
    preflight, issues, checks = preflight_fields(started)
    ready = preflight.get("ready") if preflight else None
    extra = {
        "pending": pending,
        "alreadyRunning": bool(started.get("alreadyRunning")),
        "nothingClaimable": bool(started.get("nothingClaimable")),
        "preflightReady": ready,
        "preflightIssues": issues,
        "preflightChecks": checks,
        "attempted": attempted,
    }
    if started.get("message"):
        extra["message"] = str(started.get("message"))
    if preflight.get("browser"):
        extra["preflightBrowser"] = preflight.get("browser")
    if started.get("started"):
        return finish("started", "posted_start", **extra)
    if ready is False or (preflight and ready is not True and not started.get("alreadyRunning") and not started.get("nothingClaimable") and started.get("ok") is False):
        return finish("not_started", "preflight_failed", **extra)
    return finish("not_started", "posted_start", **extra)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Idempotently start the release worker")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    result = kick(dry_run=args.dry_run)
    print(json.dumps(result, indent=1))
    code = kick_exit_code(result)
    if code and (result.get("reason") == "preflight_failed" or result.get("preflightReady") is False):
        print(format_preflight_failure(result), file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
