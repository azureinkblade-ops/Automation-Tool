"""Uptime watchdog for the Automation Tool app (:8765) and the helper Chrome (:9222).

Run every 10 minutes by the AzureInkbladeWatchdog scheduled task (and at logon) through
scripts/uptime_watchdog.ps1. Quiet and idempotent:

- If nothing is LISTENING on 127.0.0.1:8765, start only the Python app via
  ``tools.server_control.start_server`` (canonical ``.venv-gpu`` interpreter, no browser, no
  Chrome helper). ``launch_automation_tool.ps1 -NoChromeHelper`` still opens the default
  browser on http://127.0.0.1:8765/, and ``start.bat`` does the same, so neither is used.
  A listener that is slow or busy is never restarted.
- If nothing is listening on 127.0.0.1:9222 and no release worker or kick is active, run
  scripts/launch_chrome_helper.ps1 (dedicated AzureInkbladeAutomationChrome profile only).
  A worker-check error fails closed (no launch).
- A start already in flight (a launch_automation_tool.ps1 / launch_chrome_helper.ps1
  process alive, or a launch within the cooldown) is not repeated.
- Writes grok-jobs/watchdog/status.json atomically and appends one JSON line per run to
  grok-jobs/watchdog/watchdog.log.

Never reads cookies, browser storage, .env files or tokens. Only TCP/HTTP probes on localhost,
the release-automation status endpoint, the scheduled-task state, and process command lines.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

ROOT = Path(__file__).resolve().parent.parent
APP_PORT = 8765
CDP_PORT = 9222
LAUNCH_COOLDOWN_SECONDS = 8 * 60
LOG_MAX_BYTES = 2 * 1024 * 1024

ACTION_START_SERVER = "start_server"
ACTION_START_CHROME = "start_chrome_helper"

# Only the launcher PowerShell counts as "in flight": after the app exits, start.bat's cmd window can
# sit at its final `pause` forever, so a lingering cmd /c start.bat must not block a restart.
SERVER_LAUNCH_MARKERS = ("launch_automation_tool.ps1",)
CHROME_LAUNCH_MARKERS = ("launch_chrome_helper.ps1",)
WORKER_MARKERS = ("release_worker_kick.py", "release_worker.py")


def watchdog_dir(root: Path = ROOT) -> Path:
    return root / "grok-jobs" / "watchdog"


def port_listening(port: int, host: str = "127.0.0.1", timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def http_ok(url: str, timeout: float = 5.0) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # localhost only
            return 200 <= int(resp.status) < 300
    except Exception:
        return False


def _matches(command_line: str, markers: Iterable[str]) -> bool:
    low = str(command_line or "").lower()
    return any(m.lower() in low for m in markers)


def launcher_running(processes: Iterable[Mapping[str, Any]], markers: Iterable[str], *, self_pid: int | None = None) -> bool:
    markers = tuple(markers)
    for proc in processes:
        if self_pid is not None and int(proc.get("pid") or 0) == self_pid:
            continue
        cmd = str(proc.get("command_line") or "")
        if "uptime_watchdog" in cmd.lower():
            continue
        if _matches(cmd, markers):
            return True
    return False


def worker_process_running(processes: Iterable[Mapping[str, Any]]) -> bool:
    return launcher_running(processes, WORKER_MARKERS)


def within_cooldown(last_at: float | None, now: float, cooldown: float = LAUNCH_COOLDOWN_SECONDS) -> bool:
    return last_at is not None and 0 <= now - float(last_at) < cooldown


def decide(state: Mapping[str, Any], *, now: float, cooldown: float = LAUNCH_COOLDOWN_SECONDS) -> dict[str, Any]:
    """Pure decision. ``state`` keys:

    app_listening, cdp_listening (bool); worker_active (bool or None = check failed);
    server_launcher_running, chrome_launcher_running (bool);
    last_server_launch_at, last_chrome_launch_at (epoch seconds or None).

    Returns {"actions": [...], "notes": {...}}. The server start never opens a browser or the
    helper Chrome, so a down :9222 is started separately (when the release worker is idle).
    """
    actions: list[str] = []
    notes: dict[str, str] = {}
    app_up = bool(state.get("app_listening"))
    cdp_up = bool(state.get("cdp_listening"))
    if app_up:
        notes["server"] = "up"
    elif state.get("server_launcher_running"):
        notes["server"] = "down_launcher_already_running"
    elif within_cooldown(state.get("last_server_launch_at"), now, cooldown):
        notes["server"] = "down_recent_launch_cooldown"
    else:
        actions.append(ACTION_START_SERVER)
        notes["server"] = "down_starting"

    worker = state.get("worker_active")
    if cdp_up:
        notes["chrome"] = "up"
    elif worker is None:
        notes["chrome"] = "down_worker_check_failed_fail_closed"
    elif worker:
        notes["chrome"] = "down_worker_active"
    elif state.get("chrome_launcher_running"):
        notes["chrome"] = "down_launcher_already_running"
    elif within_cooldown(state.get("last_chrome_launch_at"), now, cooldown):
        notes["chrome"] = "down_recent_launch_cooldown"
    else:
        actions.append(ACTION_START_CHROME)
        notes["chrome"] = "down_starting"
    return {"actions": actions, "notes": notes}


# ---------------------------------------------------------------- live probes / effects

def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def list_processes() -> list[dict[str, Any]]:
    """Process id + command line only (Win32_Process). Empty list on any error."""
    if os.name != "nt":
        return []
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='cmd.exe' OR Name='powershell.exe' OR "
        "Name='pwsh.exe' OR Name='python.exe' OR Name='pythonw.exe'\" | "
        "Select-Object @{n='pid';e={$_.ProcessId}},@{n='command_line';e={$_.CommandLine}} | ConvertTo-Json -Compress"
    )
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=60, creationflags=_no_window_flags(),
        ).stdout
        data = json.loads(out or "[]")
        if isinstance(data, dict):
            data = [data]
        return [d for d in data if isinstance(d, dict)]
    except Exception:
        return []


def worker_active_now(processes: list[Mapping[str, Any]], app_up: bool) -> bool | None:
    """True/False, or None when the check itself failed (callers fail closed)."""
    if worker_process_running(processes):
        return True
    try:
        sys.path.insert(0, str(ROOT))
        from tools.platform_sign_in_check import (  # noqa: WPS433
            REASON_WORKER_ACTIVE,
            inspect_release_worker,
            query_release_worker_task_state,
            task_state_is_running,
        )
    except Exception:
        return None
    if not app_up:
        # The status endpoint is on the app; with the app down, only the task state can answer.
        try:
            return bool(task_state_is_running(query_release_worker_task_state()))
        except Exception:
            return None
    try:
        probe = inspect_release_worker()
    except Exception:
        return None
    if probe.get("workerCheckError"):
        return None
    return probe.get("reason") == REASON_WORKER_ACTIVE


def _spawn_detached(args: list[str], cwd: Path) -> int:
    flags = 0
    for name in ("CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
        flags |= getattr(subprocess, name, 0)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000 if os.name == "nt" else 0)
    for extra in (breakaway, 0):
        try:
            proc = subprocess.Popen(
                args, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=flags | extra, close_fds=True,
            )
            return int(proc.pid)
        except OSError:
            if not extra:
                raise
    raise OSError("spawn failed")


def canonical_app_python(root: Path = ROOT) -> Path:
    """Same interpreter tools.server_control.require_canonical_python selects: .venv-gpu, never Codex."""
    python = (Path(root) / ".venv-gpu" / "Scripts" / "python.exe").resolve()
    if not python.is_file():
        raise FileNotFoundError(f"canonical interpreter missing: {python}")
    return python


def server_launch_argv(root: Path = ROOT) -> list[str]:
    """The argv used to start only the app. Never start.bat or a browser URL."""
    return [str(canonical_app_python(root)), "app.py"]


def start_server(root: Path = ROOT) -> int:
    """Start only app.py with the canonical .venv-gpu interpreter.

    Never opens a browser and never starts the Chrome helper.
    ``launch_automation_tool.ps1`` supports ``-NoChromeHelper``, but it still runs
    ``Start-Process http://127.0.0.1:8765/``, and ``start.bat`` calls that launcher,
    so neither is used here. ``tools.server_control.start_server`` is the existing
    no-browser path.
    """
    from tools import server_control as sc

    saved_root, saved_logs = sc.ROOT, sc.SERVER_LOG_DIR
    try:
        sc.ROOT = Path(root)
        sc.SERVER_LOG_DIR = Path(root) / "server-logs"
        result = sc.start_server(APP_PORT)
    finally:
        sc.ROOT, sc.SERVER_LOG_DIR = saved_root, saved_logs
    return int(result["pid"])


def start_chrome_helper(root: Path = ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(root / "scripts" / "launch_chrome_helper.ps1")],
        cwd=str(root), stdin=subprocess.DEVNULL, capture_output=True, text=True,
        timeout=180, creationflags=_no_window_flags(),
    )


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def append_log(path: Path, entry: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


def wait_for(pred: Callable[[], bool], seconds: float, step: float = 2.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(step)
    return pred()


def run_once(root: Path = ROOT, *, dry_run: bool = False) -> dict[str, Any]:
    wd = watchdog_dir(root)
    status_path = wd / "status.json"
    prev = read_json(status_path)
    now = time.time()
    app_up = port_listening(APP_PORT)
    cdp_up = port_listening(CDP_PORT)
    procs = list_processes()
    self_pid = os.getpid()
    state = {
        "app_listening": app_up,
        "cdp_listening": cdp_up,
        "worker_active": None if cdp_up else worker_active_now(procs, app_up),
        "server_launcher_running": launcher_running(procs, SERVER_LAUNCH_MARKERS, self_pid=self_pid),
        "chrome_launcher_running": launcher_running(procs, CHROME_LAUNCH_MARKERS, self_pid=self_pid),
        "last_server_launch_at": prev.get("last_server_launch_at"),
        "last_chrome_launch_at": prev.get("last_chrome_launch_at"),
    }
    decision = decide(state, now=now)
    results: dict[str, Any] = {}
    last_server = prev.get("last_server_launch_at")
    last_chrome = prev.get("last_chrome_launch_at")
    if not dry_run:
        if ACTION_START_SERVER in decision["actions"]:
            try:
                results["start_server_pid"] = start_server(root)
                last_server = now
                results["server_up_after"] = wait_for(lambda: port_listening(APP_PORT), 60)
            except Exception as exc:
                results["start_server_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        if ACTION_START_CHROME in decision["actions"]:
            try:
                cp = start_chrome_helper(root)
                last_chrome = now
                results["chrome_helper_exit"] = cp.returncode
            except Exception as exc:
                results["chrome_helper_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    app_http = http_ok(f"http://127.0.0.1:{APP_PORT}/") if port_listening(APP_PORT) else False
    cdp_after = port_listening(CDP_PORT)
    status = {
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "checked_at_epoch": now,
        "dry_run": dry_run,
        "app_8765": {"listening_before": app_up, "listening": port_listening(APP_PORT), "http_200": app_http},
        "cdp_9222": {"listening_before": cdp_up, "listening": cdp_after},
        "worker_active": state["worker_active"],
        "actions": decision["actions"],
        "notes": decision["notes"],
        "results": results,
        "last_server_launch_at": last_server,
        "last_chrome_launch_at": last_chrome,
        "ok": bool(port_listening(APP_PORT) and cdp_after),
    }
    write_json_atomic(status_path, status)
    append_log(wd / "watchdog.log", {k: status[k] for k in ("checked_at", "actions", "notes", "results", "ok")})
    return status


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Automation Tool uptime watchdog (:8765 app, :9222 helper Chrome)")
    ap.add_argument("--dry-run", action="store_true", help="probe and decide, write status, start nothing")
    ap.add_argument("--root", default=None)
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT
    lock = watchdog_dir(root) / "watchdog.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        if lock.exists() and time.time() - lock.stat().st_mtime > 15 * 60:
            lock.unlink()
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return 0  # another run is in progress; stay quiet
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        status = run_once(root, dry_run=args.dry_run)
    finally:
        try:
            lock.unlink()
        except OSError:
            pass
    return 0 if status.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
