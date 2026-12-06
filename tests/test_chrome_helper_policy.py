from __future__ import annotations

import json
from pathlib import Path

from tools import chrome_helper_policy as policy
from tools.platform_sign_in_check import REASON_WORKER_ACTIVE

IDLE = {"reason": "", "workerRunning": False, "taskState": "Ready", "workerCheckError": ""}
OURS = r'chrome.exe --user-data-dir=C:\Users\David\AppData\Local\AzureInkbladeAutomationChrome --profile-directory=Default --remote-debugging-port=9222'
DAVIDS = r'chrome.exe --user-data-dir=C:\Users\David\AppData\Local\Google\Chrome\User Data'


def _proc(pid, cmd, running_seconds):
    return {"pid": pid, "command_line": cmd, "running_seconds": running_seconds}


def test_worker_active_refuses_close():
    result = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[_proc(71432, OURS, 3600)],
        now_ts=1_000_000,
        watch_state={"pids": [71432], "firstPickerAt": 1_000_000 - 120},
        inspect_fn=lambda: {"reason": REASON_WORKER_ACTIVE, "workerRunning": True, "taskState": "Running", "workerCheckError": ""},
    )
    assert result["allowClose"] is False
    assert result["reason"] == REASON_WORKER_ACTIVE
    assert result["workerRunning"] is True


def test_worker_check_error_fails_closed():
    result = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[_proc(71432, OURS, 3600)],
        now_ts=1_000_000,
        watch_state={"pids": [71432], "firstPickerAt": 1_000_000 - 120},
        inspect_fn=lambda: {"reason": REASON_WORKER_ACTIVE, "workerRunning": False, "taskState": "", "workerCheckError": "status:URLError:refused"},
    )
    assert result["allowClose"] is False
    assert result["reason"] == REASON_WORKER_ACTIVE
    assert result["workerCheckError"]

    def boom():
        raise RuntimeError("schtasks failed")

    result = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[_proc(71432, OURS, 3600)],
        now_ts=1_000_000,
        watch_state={"pids": [71432], "firstPickerAt": 1_000_000 - 120},
        inspect_fn=boom,
    )
    assert result["allowClose"] is False
    assert result["reason"] == REASON_WORKER_ACTIVE
    assert "RuntimeError" in result["workerCheckError"]


def test_picker_recent_if_uptime_under_10_minutes_or_second_check_too_soon():
    # First look: old enough, but no prior check 60s ago.
    first = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[_proc(71432, OURS, 3600)],
        now_ts=1_000_000,
        watch_state={},
        inspect_fn=lambda: IDLE,
    )
    assert first["allowClose"] is False and first["reason"] == policy.REASON_PICKER_RECENT
    assert first["watch"]["pids"] == [71432] and first["watch"]["firstPickerAt"] == 1_000_000

    # Second look only 30s later.
    too_soon = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[_proc(71432, OURS, 3630)],
        now_ts=1_000_030,
        watch_state=first["watch"],
        inspect_fn=lambda: IDLE,
    )
    assert too_soon["allowClose"] is False and too_soon["reason"] == policy.REASON_PICKER_RECENT

    # Uptime under 10 minutes, even with a 60s-apart prior check.
    young = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[_proc(71432, OURS, 9 * 60)],
        now_ts=1_000_120,
        watch_state={"pids": [71432], "firstPickerAt": 1_000_000},
        inspect_fn=lambda: IDLE,
    )
    assert young["allowClose"] is False and young["reason"] == policy.REASON_PICKER_RECENT


def test_allows_close_only_for_our_user_data_dir_after_two_stale_checks():
    david = _proc(111, DAVIDS, 7200)
    ours = _proc(71432, OURS, 3600)
    result = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[david, ours],
        now_ts=1_000_120,
        watch_state={"pids": [71432], "firstPickerAt": 1_000_000},
        inspect_fn=lambda: IDLE,
    )
    assert result["allowClose"] is True
    assert result["reason"] == policy.REASON_CLOSE_AND_RELAUNCH
    assert result["pids"] == [71432]
    assert 111 not in result["pids"]

    # David's Chrome alone, even if 9222 shows a picker, must never be closeable.
    foreign = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[david],
        now_ts=1_000_120,
        watch_state={"pids": [111], "firstPickerAt": 1_000_000},
        inspect_fn=lambda: IDLE,
    )
    assert foreign["allowClose"] is False
    assert foreign["reason"] == policy.REASON_NOT_OURS
    assert foreign["pids"] == []


def test_pid_log_includes_timestamp_pids_and_reason(tmp_path: Path):
    log_path = tmp_path / "chrome_helper_launch_log.json"
    entry = policy.append_picker_close_log(
        log_path,
        pids=[71432],
        reason=policy.REASON_CLOSE_AND_RELAUNCH,
        at="2026-12-06 09:00:00",
    )
    assert entry["at"] == "2026-12-06 09:00:00"
    assert entry["pids"] == [71432]
    assert entry["reason"] == policy.REASON_CLOSE_AND_RELAUNCH
    assert entry["action"] == "closed_profile_picker"
    data = json.loads(log_path.read_text(encoding="utf-8"))
    assert data[-1] == entry

    refused = policy.append_picker_close_log(
        log_path,
        pids=[71432],
        reason=policy.REASON_PICKER_RECENT,
        at="2026-12-06 09:01:00",
    )
    assert refused["action"] == "picker_close_refused"
    assert refused["reason"] == policy.REASON_PICKER_RECENT
    assert refused["pids"] == [71432]
    assert refused["at"] == "2026-12-06 09:01:00"


def test_launch_args_pin_default_profile_and_avoid_default_browser_handoff():
    args = policy.build_chrome_launch_arguments(
        user_data_dir=r"C:\Users\David\AppData\Local\AzureInkbladeAutomationChrome",
        extension_dir=r"C:\Users\David\Documents\Automation tool\chrome-helper",
    )
    text = policy.build_chrome_launch_argument_string(
        user_data_dir=r"C:\Users\David\AppData\Local\AzureInkbladeAutomationChrome",
        extension_dir=r"C:\Users\David\Documents\Automation tool\chrome-helper",
    )
    assert "--profile-directory=Default" in args
    assert any(a.startswith("--user-data-dir=") and "AzureInkbladeAutomationChrome" in a for a in args)
    assert "--no-first-run" in args and "--no-default-browser-check" in args
    assert "--load-extension=" in text and '"C:\\Users\\David\\Documents\\Automation tool\\chrome-helper"' in text
    assert "Google\\Chrome\\User Data" not in text
