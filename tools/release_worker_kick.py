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
import subprocess
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(os.environ.get("RELEASE_KICK_ROOT") or r"C:\Users\David\Documents\Automation tool")
BASE_URL = "http://127.0.0.1:8765"
CHROME_BRIDGE_URL = "http://127.0.0.1:9222"
BRIDGE_WAIT_SECONDS = 300.0
BRIDGE_POLL_SECONDS = 15.0
LOG_PATH = ROOT / "grok-jobs" / "release_worker_kick_log.json"
LOG_KEEP = 300
SETTLE_SECONDS = 6.0
LAUNCHER_SCRIPT = Path("scripts") / "launch_chrome_helper.ps1"
LAUNCHER_TIMEOUT_SECONDS = 90.0
CREATE_NO_WINDOW = 0x08000000
PROFILE_PICKER_PREFIX = "chrome://profile-picker"

KICK_WRAPPER_SOURCE = "\n".join([
    '"""Thin entry point for the AzureInkbladeReleaseWorker task. Implementation: tools/release_worker_kick.py."""',
    "from __future__ import annotations",
    "",
    "import sys",
    "from pathlib import Path",
    "",
    "_ROOT = Path(__file__).resolve().parents[1]",
    "if str(_ROOT) not in sys.path:",
    "    sys.path.insert(0, str(_ROOT))",
    "",
    "from tools.release_worker_kick import main",
    "",
    'if __name__ == "__main__":',
    "    raise SystemExit(main())",
    "",
])


def write_kick_wrapper(path: Path) -> Path:
    """Write the thin CRLF grok-jobs entry point that imports tools.release_worker_kick.main (UTF-8, no BOM)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = KICK_WRAPPER_SOURCE.replace("\r\n", "\n").replace("\n", "\r\n")
    if not text.endswith("\r\n"):
        text += "\r\n"
    path.write_bytes(text.encode("utf-8"))
    return path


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


def chrome_bridge_ready(url: str = CHROME_BRIDGE_URL, timeout: float = 2.0) -> bool:
    """True when the helper Chrome debug port answers. Never reads cookies or storage."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
            return 200 <= status < 500
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def chrome_bridge_usable(url: str = CHROME_BRIDGE_URL, timeout: float = 2.0) -> bool:
    """True when 9222 answers and has a real page, not only chrome://profile-picker. Never reads cookies or storage."""
    if not chrome_bridge_ready(url, timeout=timeout):
        return False
    try:
        list_url = url.rstrip("/") + "/json/list"
        with urllib.request.urlopen(list_url, timeout=timeout) as response:
            targets = json.loads(response.read().decode("utf-8"))
        if not isinstance(targets, list):
            return False
        return any(
            isinstance(target, dict)
            and str(target.get("type") or "") == "page"
            and not str(target.get("url") or "").startswith(PROFILE_PICKER_PREFIX)
            for target in targets
        )
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return False


def launch_chrome_helper(
    *,
    root: Path = ROOT,
    timeout_seconds: float = LAUNCHER_TIMEOUT_SECONDS,
    run_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run scripts/launch_chrome_helper.ps1 hidden, with a timeout. Record only the exit code. Never reads cookies.

    The launcher itself pins --profile-directory=Default and will not kill an existing Chrome (including a
    profile-picker window). This function does not start a release.
    """
    launcher = Path(root) / LAUNCHER_SCRIPT
    result: dict[str, Any] = {"exitCode": None, "timedOut": False, "error": ""}
    if not launcher.is_file():
        result["error"] = "launcher_missing"
        return result
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-WindowStyle", "Hidden",
        "-File",
        str(launcher),
    ]
    kwargs: dict[str, Any] = {
        "args": cmd,
        "timeout": float(timeout_seconds),
        "capture_output": True,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    runner = run_fn or subprocess.run
    try:
        done = runner(**kwargs)
    except subprocess.TimeoutExpired:
        result["timedOut"] = True
        result["error"] = "timeout"
        return result
    except OSError as exc:
        result["error"] = f"launch_failed:{type(exc).__name__}"
        return result
    result["exitCode"] = int(getattr(done, "returncode", 1) or 0)
    return result


def helper_launcher_pins_default_profile(script_text: str) -> bool:
    """True when the helper launch script uses the dedicated profile, Default, and default-browser guards."""
    text = str(script_text or "")
    has_default = 'ProfileDirectory = "Default"' in text and "--profile-directory=$ProfileDirectory" in text
    has_dir = "AzureInkbladeAutomationChrome" in text
    has_handoff = "--no-first-run" in text and "--no-default-browser-check" in text
    has_gate = "AzureInkbladeAutomationChrome" in text and "picker_recent" in text and "worker_active" in text
    return has_default and has_dir and has_handoff and has_gate


def wait_for_chrome_bridge(
    *,
    ready_fn: Callable[[], bool] = chrome_bridge_ready,
    sleep_fn: Callable[[float], None] = time.sleep,
    wait_seconds: float = BRIDGE_WAIT_SECONDS,
    poll_seconds: float = BRIDGE_POLL_SECONDS,
    clock_fn: Callable[[], float] = time.monotonic,
) -> bool:
    """Poll until the Chrome debug bridge answers, or until wait_seconds elapses."""
    if ready_fn():
        return True
    deadline = clock_fn() + max(0.0, float(wait_seconds))
    interval = max(0.0, float(poll_seconds))
    while clock_fn() < deadline:
        sleep_fn(interval)
        if ready_fn():
            return True
    return False


def _issue_looks_like_chrome_bridge(text: str) -> bool:
    raw = str(text or "").strip().lower()
    compact = raw.replace(" ", "").replace("_", "").replace("-", "")
    if "chromebridge" in compact:
        return True
    if "9222" in raw:
        return True
    if "browser preflight failed" in raw:
        return True
    if "chrome is not reachable" in raw:
        return True
    if "remote-debugging-port" in raw:
        return True
    return False


def issues_are_only_chrome_bridge(issues: Sequence[Any] | None, checks: Mapping[str, Any] | None) -> bool:
    """True when a refused start's failed checks / issues are only the 9222 Chrome bridge."""
    failed = [name for name, ok in (checks or {}).items() if not ok]
    if any(name != "chromeBridge" for name in failed):
        return False
    leftover = [item for item in (issues or []) if not _issue_looks_like_chrome_bridge(str(item))]
    if leftover:
        return False
    if failed == ["chromeBridge"]:
        return True
    listed = [str(item).strip() for item in (issues or []) if str(item).strip()]
    return bool(listed) and all(_issue_looks_like_chrome_bridge(item) for item in listed)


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


def _bridge_down_message(wait_seconds: float) -> str:
    seconds = int(wait_seconds)
    return (
        f"Existing Chrome is not reachable at {CHROME_BRIDGE_URL} after waiting {seconds}s. "
        "Close Chrome, restart it with --remote-debugging-port=9222, then retry."
    )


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
    ready_fn: Callable[[], bool] | None = None,
    port_ready_fn: Callable[[], bool] | None = None,
    usable_fn: Callable[[], bool] | None = None,
    launch_fn: Callable[[], dict[str, Any]] | None = None,
    wait_seconds: float = BRIDGE_WAIT_SECONDS,
    poll_seconds: float = BRIDGE_POLL_SECONDS,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"at": now_fn(), "dryRun": bool(dry_run), "action": "", "reason": ""}
    # ready_fn stays the wait/POST predicate for tests. Production waits for a usable (non-picker) page.
    # Launch only when the debug port itself does not answer — never kill or replace an existing window.
    if ready_fn is None:
        bridge_usable_fn = usable_fn or chrome_bridge_usable
        bridge_port_fn = port_ready_fn or chrome_bridge_ready
    else:
        bridge_usable_fn = usable_fn or ready_fn
        bridge_port_fn = port_ready_fn or ready_fn
    helper_launch_fn = launch_fn or launch_chrome_helper

    def finish(action: str, reason: str, **extra: Any) -> dict[str, Any]:
        entry.update(action=action, reason=reason, **extra)
        try:
            log_fn(entry)
        except Exception as exc:  # logging must never turn a decision into a crash
            entry["logError"] = str(exc)[:200]
        return entry

    def wait_for_bridge() -> bool:
        return wait_for_chrome_bridge(
            ready_fn=bridge_usable_fn,
            sleep_fn=sleep_fn,
            wait_seconds=wait_seconds,
            poll_seconds=poll_seconds,
            clock_fn=clock_fn,
        )

    def launch_helper_if_port_down(prefix: str) -> None:
        """If 9222 is down or not usable (profile-picker only), run the helper launcher once and record its exit code."""
        if bridge_usable_fn():
            return
        launched = helper_launch_fn() or {}
        entry[f"{prefix}Launched"] = True
        if "exitCode" in launched:
            entry[f"{prefix}LaunchExit"] = launched.get("exitCode")
        if launched.get("timedOut"):
            entry[f"{prefix}LaunchTimedOut"] = True
        if launched.get("error"):
            entry[f"{prefix}LaunchError"] = str(launched.get("error"))[:200]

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
    launch_helper_if_port_down("helper")
    if not wait_for_bridge():
        msg = _bridge_down_message(wait_seconds)
        issues = [msg]
        if entry.get("helperLaunched"):
            if entry.get("helperLaunchTimedOut"):
                issues.append("helper launch timed out")
            elif "helperLaunchExit" in entry:
                issues.append(f"helper launch exit code: {entry.get('helperLaunchExit')}")
        return finish(
            "not_started",
            "preflight_failed",
            pending=pending,
            preflightReady=False,
            preflightIssues=issues,
            preflightChecks={"chromeBridge": False},
            preflightBrowser=msg,
            bridgeWaited=True,
        )
    try:
        started = post_start_fn()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return finish("error", "start_failed", error=str(exc)[:200], pending=pending)
    preflight, issues, checks = preflight_fields(started)
    ready = preflight.get("ready") if preflight else None
    refused = (
        ready is False
        or (
            preflight
            and ready is not True
            and not started.get("alreadyRunning")
            and not started.get("nothingClaimable")
            and started.get("ok") is False
        )
    )
    if (not started.get("started")) and refused and issues_are_only_chrome_bridge(issues, checks):
        entry["bridgeRetry"] = True
        launch_helper_if_port_down("retryHelper")
        if wait_for_bridge():
            try:
                started = post_start_fn()
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                return finish("error", "start_failed", error=str(exc)[:200], pending=pending, bridgeRetry=True)
        else:
            msg = _bridge_down_message(wait_seconds)
            issues = list(issues) + [msg]
            if entry.get("retryHelperLaunched"):
                if entry.get("retryHelperLaunchTimedOut"):
                    issues.append("retry helper launch timed out")
                elif "retryHelperLaunchExit" in entry:
                    issues.append(f"retry helper launch exit code: {entry.get('retryHelperLaunchExit')}")
            return finish(
                "not_started",
                "preflight_failed",
                pending=pending,
                alreadyRunning=False,
                nothingClaimable=False,
                preflightReady=False,
                preflightIssues=issues,
                preflightChecks={"chromeBridge": False, **{k: v for k, v in checks.items() if k != "chromeBridge"}},
                preflightBrowser=msg,
                bridgeRetry=True,
                bridgeWaited=True,
            )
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
