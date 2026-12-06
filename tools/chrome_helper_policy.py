"""Decide whether the Chrome helper may close a profile-picker window.

The helper Chrome uses a dedicated user-data-dir (AzureInkbladeAutomationChrome),
not David's normal Chrome profile. This module only decides and logs; it never
closes a process by itself.

A close is allowed only when all of the following hold:

- port 9222 answers and the only open page is chrome://profile-picker
- every close candidate's command line contains AzureInkbladeAutomationChrome
  (David's normal Chrome, which does not, is never touched)
- the same worker-active check as tools.platform_sign_in_check.inspect_release_worker
  reports idle; active OR any check error refuses with worker_active (fail closed)
- the automation Chrome has been running at least 10 minutes
- it has shown only the picker on two checks at least 60 seconds apart
  (otherwise picker_recent)

A successful decision records the PIDs, a timestamp, and the reason for the launch log.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from tools.platform_sign_in_check import REASON_WORKER_ACTIVE, inspect_release_worker

AUTOMATION_USER_DATA_DIR_NAME = "AzureInkbladeAutomationChrome"
MIN_PICKER_UPTIME_SECONDS = 10 * 60
MIN_PICKER_CHECK_GAP_SECONDS = 60
REASON_PICKER_RECENT = "picker_recent"
REASON_NOT_OURS = "not_automation_profile"
REASON_NOT_PICKER = "not_profile_picker_only"
REASON_CLOSE_AND_RELAUNCH = "picker_stale_relaunch"
LOG_KEEP = 200


def command_line_has_automation_user_data_dir(command_line: str, marker: str = AUTOMATION_USER_DATA_DIR_NAME) -> bool:
    return marker.lower() in str(command_line or "").lower()


def is_automation_chrome_process(process: Mapping[str, Any], marker: str = AUTOMATION_USER_DATA_DIR_NAME) -> bool:
    return command_line_has_automation_user_data_dir(str(process.get("command_line") or process.get("CommandLine") or ""), marker)


def automation_pids(processes: Sequence[Mapping[str, Any]], marker: str = AUTOMATION_USER_DATA_DIR_NAME) -> list[int]:
    pids: list[int] = []
    seen: set[int] = set()
    for proc in processes or []:
        if not is_automation_chrome_process(proc, marker):
            continue
        try:
            pid = int(proc.get("pid") or proc.get("ProcessId") or 0)
        except (TypeError, ValueError):
            continue
        if pid > 0 and pid not in seen:
            seen.add(pid)
            pids.append(pid)
    return pids


def command_line_is_main_browser(command_line: str) -> bool:
    """True for the browser process itself (no Chrome --type=gpu-process/renderer/...)."""
    compact = str(command_line or "")
    return "--type=" not in compact.lower()


def main_automation_browser_pid(processes: Sequence[Mapping[str, Any]], marker: str = AUTOMATION_USER_DATA_DIR_NAME) -> int | None:
    """PID of our user-data-dir Chrome process that has no --type= flag.

    Prefers a process that also advertises --remote-debugging-port=9222 when more than one matches.
    """
    mains: list[tuple[bool, int]] = []
    for proc in processes or []:
        if not is_automation_chrome_process(proc, marker):
            continue
        cmd = str(proc.get("command_line") or proc.get("CommandLine") or "")
        if not command_line_is_main_browser(cmd):
            continue
        try:
            pid = int(proc.get("pid") or proc.get("ProcessId") or 0)
        except (TypeError, ValueError):
            continue
        if pid > 0:
            mains.append(("9222" in cmd, pid))
    if not mains:
        return None
    mains.sort(key=lambda item: (not item[0], item[1]))
    return mains[0][1]


def oldest_automation_uptime_seconds(processes: Sequence[Mapping[str, Any]], marker: str = AUTOMATION_USER_DATA_DIR_NAME) -> float | None:
    ages = []
    for proc in processes or []:
        if not is_automation_chrome_process(proc, marker):
            continue
        try:
            ages.append(float(proc.get("running_seconds")))
        except (TypeError, ValueError):
            continue
    return max(ages) if ages else None


def build_chrome_launch_arguments(
    *,
    user_data_dir: str,
    extension_dir: str,
    profile_directory: str = "Default",
    port: int = 9222,
) -> list[str]:
    """Flags for the helper Chrome. Paths are separate argv items (no broken Start-Process quotes)."""
    return [
        f"--user-data-dir={user_data_dir}",
        f"--profile-directory={profile_directory}",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={int(port)}",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        f"--load-extension={extension_dir}",
    ]


def build_chrome_launch_argument_string(**kwargs: Any) -> str:
    """Single CommandLine string with quoted paths so spaces in 'Automation tool' stay intact."""
    parts: list[str] = []
    for item in build_chrome_launch_arguments(**kwargs):
        if " " in item and not item.startswith('"'):
            key, _, value = item.partition("=")
            if value:
                parts.append(f'{key}="{value}"')
            else:
                parts.append(f'"{item}"')
        else:
            parts.append(item)
    return " ".join(parts)


def _now_text(now_fn: Callable[[], str] | None = None) -> str:
    return (now_fn or (lambda: time.strftime("%Y-%m-%d %H:%M:%S")))()


def append_picker_close_log(
    log_path: Path,
    *,
    pids: Sequence[int],
    reason: str,
    at: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a close (or refused-close) entry with timestamp, PIDs, and reason. Never reads cookies."""
    entry: dict[str, Any] = {
        "at": at or _now_text(),
        "action": "closed_profile_picker" if pids and reason == REASON_CLOSE_AND_RELAUNCH else "picker_close_refused",
        "pids": [int(p) for p in pids],
        "reason": str(reason),
    }
    if extra:
        for key, value in extra.items():
            if key not in entry:
                entry[key] = value
    path = Path(log_path)
    try:
        existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
        if not isinstance(existing, list):
            existing = []
    except (OSError, ValueError):
        existing = []
    existing.append(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing[-LOG_KEEP:], indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return entry


def load_picker_watch(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_picker_watch(path: Path, state: Mapping[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(state), indent=1), encoding="utf-8")
    os.replace(tmp, path)


def clear_picker_watch(path: Path) -> None:
    """Drop the picker-watch file. Call when 9222 is down or a usable (non-picker-only) page is up."""
    path = Path(path)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    stale = path.with_suffix(".tmp")
    try:
        stale.unlink(missing_ok=True)
    except OSError:
        pass


def decide_profile_picker_close(
    *,
    port_answers: bool,
    only_picker: bool,
    processes: Sequence[Mapping[str, Any]],
    now_ts: float | None = None,
    watch_state: Mapping[str, Any] | None = None,
    inspect_fn: Callable[[], Mapping[str, Any]] | None = None,
    min_uptime_seconds: float = MIN_PICKER_UPTIME_SECONDS,
    min_gap_seconds: float = MIN_PICKER_CHECK_GAP_SECONDS,
) -> dict[str, Any]:
    """Return whether the launcher may close the automation profile-picker Chrome.

    This function never closes a process. Callers must still filter by the returned pids.
    """
    now = time.time() if now_ts is None else float(now_ts)
    decision: dict[str, Any] = {
        "allowClose": False,
        "reason": "",
        "pids": [],
        "watch": dict(watch_state or {}),
        "workerRunning": False,
        "taskState": "",
        "workerCheckError": "",
    }
    ours = automation_pids(processes)
    decision["pids"] = list(ours)

    if not port_answers or not only_picker:
        decision["reason"] = REASON_NOT_PICKER
        return decision
    if not ours:
        decision["reason"] = REASON_NOT_OURS
        decision["pids"] = []
        return decision
    if main_automation_browser_pid(processes) is None:
        decision["reason"] = REASON_NOT_OURS
        return decision

    try:
        probe = inspect_fn() if inspect_fn is not None else inspect_release_worker()
    except Exception as exc:  # fail closed
        decision["reason"] = REASON_WORKER_ACTIVE
        decision["workerCheckError"] = f"inspect:{type(exc).__name__}:{str(exc)[:200]}"
        return decision
    probe = probe or {}
    decision["workerRunning"] = bool(probe.get("workerRunning"))
    decision["taskState"] = str(probe.get("taskState") or "")
    decision["workerCheckError"] = str(probe.get("workerCheckError") or "")
    if probe.get("reason") == REASON_WORKER_ACTIVE or decision["workerCheckError"]:
        decision["reason"] = REASON_WORKER_ACTIVE
        return decision

    age = oldest_automation_uptime_seconds(processes)
    decision["runningSeconds"] = age
    main_pid = main_automation_browser_pid(processes)
    decision["mainPid"] = main_pid
    previous = dict(watch_state or {})
    try:
        prev_main = int(previous["mainPid"]) if previous.get("mainPid") is not None else None
    except (TypeError, ValueError):
        prev_main = None
    prev_ts = previous.get("firstPickerAt")
    try:
        prev_ts_f = float(prev_ts) if prev_ts is not None else None
    except (TypeError, ValueError):
        prev_ts_f = None
    same_main = main_pid is not None and prev_main == main_pid
    aged_enough = age is not None and age >= float(min_uptime_seconds)
    gap_ok = prev_ts_f is not None and same_main and (now - prev_ts_f) >= float(min_gap_seconds)

    if not aged_enough or not gap_ok:
        if not same_main or prev_ts_f is None:
            decision["watch"] = {"mainPid": main_pid, "firstPickerAt": now, "onlyPicker": True}
        else:
            decision["watch"] = {"mainPid": main_pid, "firstPickerAt": prev_ts_f, "onlyPicker": True}
        decision["reason"] = REASON_PICKER_RECENT
        return decision

    decision["allowClose"] = True
    decision["reason"] = REASON_CLOSE_AND_RELAUNCH
    decision["watch"] = {}
    return decision


def main(argv: list[str] | None = None) -> int:
    """CLI for the launcher: read a decide payload on stdin, print the decision JSON. Never closes a process."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Decide whether the helper may close a profile-picker Chrome. Never closes one.")
    parser.add_argument("--decide", action="store_true", required=True)
    parser.add_argument("--watch", default="", help="Optional picker-watch JSON path to read and update")
    parser.add_argument("--log", default="", help="Optional launch log path; close/refuse entries are appended")
    parser.add_argument("--now", default="", help="Optional YYYY-MM-DD HH:MM:SS for the log timestamp")
    args = parser.parse_args(argv)
    if hasattr(sys.stdin, "buffer"):
        raw = sys.stdin.buffer.read().decode("utf-8-sig")
    else:
        raw = sys.stdin.read()
        if raw.startswith("\ufeff"):
            raw = raw.lstrip("\ufeff")
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        print(json.dumps({"allowClose": False, "reason": REASON_WORKER_ACTIVE, "pids": [], "workerCheckError": f"stdin:{exc}"}))
        return 2
    if not isinstance(payload, dict):
        payload = {}
    watch = dict(payload.get("watch") or {})
    watch_path = Path(args.watch) if str(args.watch).strip() else None
    if watch_path and not watch:
        watch = load_picker_watch(watch_path)
    processes = payload.get("processes") or []
    decision = decide_profile_picker_close(
        port_answers=bool(payload.get("port_answers")),
        only_picker=bool(payload.get("only_picker")),
        processes=processes if isinstance(processes, list) else [],
        now_ts=payload.get("now_ts"),
        watch_state=watch,
        # Live launcher uses inspect_release_worker (same check as the sign-in tool).
    )
    if watch_path is not None:
        save_picker_watch(watch_path, decision.get("watch") or {})
    if args.log:
        append_picker_close_log(
            Path(args.log),
            pids=decision.get("pids") or [],
            reason=str(decision.get("reason") or ""),
            at=args.now or None,
            extra={"allowClose": bool(decision.get("allowClose")), "workerCheckError": decision.get("workerCheckError") or ""},
        )
    print(json.dumps(decision))
    return 0 if decision.get("allowClose") else 2


if __name__ == "__main__":
    raise SystemExit(main())
