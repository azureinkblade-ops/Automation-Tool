from __future__ import annotations

import json
import os
import shutil
import subprocess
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
        watch_state={"mainPid": 71432, "firstPickerAt": 1_000_000 - 120},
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
        watch_state={"mainPid": 71432, "firstPickerAt": 1_000_000 - 120},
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
        watch_state={"mainPid": 71432, "firstPickerAt": 1_000_000 - 120},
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
    assert first["watch"]["mainPid"] == 71432 and first["watch"]["firstPickerAt"] == 1_000_000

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
        watch_state={"mainPid": 71432, "firstPickerAt": 1_000_000},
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
        watch_state={"mainPid": 71432, "firstPickerAt": 1_000_000},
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
        watch_state={"mainPid": 111, "firstPickerAt": 1_000_000},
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


def test_watch_keys_on_main_browser_pid_not_child_set():
    main = _proc(71432, OURS, 3600)
    child_a = _proc(80001, OURS + " --type=renderer", 3600)
    child_b = _proc(80002, OURS + " --type=renderer", 3600)
    first = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[main, child_a],
        now_ts=1_000_000,
        watch_state={},
        inspect_fn=lambda: IDLE,
    )
    assert first["reason"] == policy.REASON_PICKER_RECENT
    assert first["watch"]["mainPid"] == 71432
    # Child PID changed; main browser PID did not. Second check 120s later may close.
    second = policy.decide_profile_picker_close(
        port_answers=True,
        only_picker=True,
        processes=[main, child_b],
        now_ts=1_000_120,
        watch_state=first["watch"],
        inspect_fn=lambda: IDLE,
    )
    assert second["allowClose"] is True
    assert second["mainPid"] == 71432
    assert 80002 in second["pids"] and 80001 not in second["pids"]


def test_clear_picker_watch_removes_file(tmp_path: Path):
    path = tmp_path / "chrome_helper_picker_watch.json"
    policy.save_picker_watch(path, {"mainPid": 71432, "firstPickerAt": 1.0})
    assert path.is_file()
    policy.clear_picker_watch(path)
    assert not path.exists()


def test_launch_script_parse_and_close_loop_renames_pid(tmp_path: Path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "launch_chrome_helper.ps1"
    text = script.read_text(encoding="utf-8")
    assert "foreach ($pid" not in text.lower()
    assert "foreach ($procId in $ids)" in text
    assert "$PID" not in text.replace("Never use $PID (automatic).", "")

    ps = shutil.which("powershell") or shutil.which("powershell.exe")
    if os.name != "nt" or not ps:
        # Syntax is still checked above; the live close-loop run is Windows-only.
        return

    cmd = (
        "$errs = $null; $tok = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseFile("
        f"'{script}', [ref]$tok, [ref]$errs); "
        "if ($errs -and $errs.Count) { $errs | ForEach-Object { $_.ToString() }; exit 1 } "
        "else { Write-Output 'PARSE_OK'; exit 0 }"
    )
    # Use a here-file for the parse command to avoid quoting issues
    parse_ps1 = tmp_path / "parse.ps1"
    parse_ps1.write_text(
        "$errs = $null\n$tok = $null\n"
        "$path = " + json.dumps(str(script)) + "\n"
        "[void][System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$tok, [ref]$errs)\n"
        "if ($errs -and $errs.Count) { $errs | ForEach-Object { $_.ToString() }; exit 1 }\n"
        "Write-Output 'PARSE_OK'\nexit 0\n",
        encoding="utf-8",
    )
    parsed = subprocess.run([ps, "-NoProfile", "-File", str(parse_ps1)], capture_output=True, text=True, timeout=60)
    assert parsed.returncode == 0, parsed.stdout + parsed.stderr
    assert "PARSE_OK" in parsed.stdout

    ours = r"C:\Users\David\AppData\Local\AzureInkbladeAutomationChrome"
    david = r"C:\Users\David\AppData\Local\Google\Chrome\User Data"
    processes = [
        {"pid": 71432, "command_line": f'chrome.exe --user-data-dir={ours} --remote-debugging-port=9222', "running_seconds": 3600},
        {"pid": 80001, "command_line": f'chrome.exe --user-data-dir={ours} --type=renderer', "running_seconds": 3600},
        {"pid": 111, "command_line": f'chrome.exe --user-data-dir={david}', "running_seconds": 7200},
    ]
    proc_file = tmp_path / "procs.json"
    proc_file.write_text(json.dumps(processes), encoding="utf-8")
    kill_log = tmp_path / "fake-kill.log"
    run = subprocess.run(
        [ps, "-NoProfile", "-File", str(script),
         "-SelfTestClose", "-FakeKillLog", str(kill_log), "-FakeProcessJson", str(proc_file)],
        capture_output=True, text=True, timeout=60,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    killed = [line.strip().lstrip("\ufeff") for line in kill_log.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    assert "71432" in killed and "80001" in killed
    assert "111" not in killed


def test_decide_stdin_accepts_utf8_bom(capsys, monkeypatch):
    """PowerShell 5.1 may prefix stdin JSON with a UTF-8 BOM; that must not refuse as a parse error."""
    import io
    import json
    import sys
    from tools import chrome_helper_policy as policy

    payload = {
        "processes": [],
        "pages": [],
        "workerActive": False,
        "workerCheckError": "",
    }
    raw = b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8")

    class _Stdin:
        def __init__(self, data: bytes) -> None:
            self.buffer = io.BytesIO(data)

    monkeypatch.setattr(sys, "stdin", _Stdin(raw))
    rc = policy.main(["--decide"])
    out = capsys.readouterr().out
    decision = json.loads(out)
    assert "stdin:" not in str(decision.get("workerCheckError") or "")
    assert decision.get("allowClose") is False
    assert rc == 2
