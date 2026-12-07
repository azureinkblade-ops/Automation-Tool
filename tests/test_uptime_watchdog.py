from tools import uptime_watchdog as wd

NOW = 1_000_000.0


def _state(**kw):
    base = {
        "app_listening": True,
        "cdp_listening": True,
        "worker_active": False,
        "server_launcher_running": False,
        "chrome_launcher_running": False,
        "last_server_launch_at": None,
        "last_chrome_launch_at": None,
    }
    base.update(kw)
    return base


def test_all_up_does_nothing():
    d = wd.decide(_state(), now=NOW)
    assert d["actions"] == []
    assert d["notes"] == {"server": "up", "chrome": "up"}


def test_app_down_starts_only_the_server_when_worker_check_failed():
    # Chrome stays fail-closed; the server start no longer opens a browser or 9222.
    d = wd.decide(_state(app_listening=False, cdp_listening=False, worker_active=None), now=NOW)
    assert d["actions"] == [wd.ACTION_START_SERVER]
    assert d["notes"]["chrome"] == "down_worker_check_failed_fail_closed"


def test_both_down_and_worker_idle_starts_server_and_chrome_helper():
    d = wd.decide(_state(app_listening=False, cdp_listening=False, worker_active=False), now=NOW)
    assert d["actions"] == [wd.ACTION_START_SERVER, wd.ACTION_START_CHROME]


def test_app_down_with_launcher_in_flight_is_not_repeated():
    d = wd.decide(_state(app_listening=False, server_launcher_running=True), now=NOW)
    assert d["actions"] == []
    assert d["notes"]["server"] == "down_launcher_already_running"


def test_app_down_within_cooldown_is_not_repeated():
    d = wd.decide(_state(app_listening=False, last_server_launch_at=NOW - 60), now=NOW)
    assert d["actions"] == []
    d = wd.decide(_state(app_listening=False, last_server_launch_at=NOW - wd.LAUNCH_COOLDOWN_SECONDS - 1), now=NOW)
    assert d["actions"] == [wd.ACTION_START_SERVER]


def test_cdp_down_and_worker_idle_starts_chrome_helper():
    d = wd.decide(_state(cdp_listening=False, worker_active=False), now=NOW)
    assert d["actions"] == [wd.ACTION_START_CHROME]


def test_cdp_down_while_worker_active_does_not_launch():
    d = wd.decide(_state(cdp_listening=False, worker_active=True), now=NOW)
    assert d["actions"] == []
    assert d["notes"]["chrome"] == "down_worker_active"


def test_cdp_down_worker_check_failed_fails_closed():
    d = wd.decide(_state(cdp_listening=False, worker_active=None), now=NOW)
    assert d["actions"] == []
    assert d["notes"]["chrome"] == "down_worker_check_failed_fail_closed"


def test_cdp_down_chrome_launcher_running_or_cooldown():
    assert wd.decide(_state(cdp_listening=False, chrome_launcher_running=True), now=NOW)["actions"] == []
    assert wd.decide(_state(cdp_listening=False, last_chrome_launch_at=NOW - 30), now=NOW)["actions"] == []


def test_launcher_detection_ignores_lingering_start_bat_cmd_and_watchdog_itself():
    procs = [
        {"pid": 1, "command_line": 'cmd.exe /c "C:\\x\\start.bat"'},
        {"pid": 2, "command_line": "powershell -File scripts\\uptime_watchdog.ps1"},
    ]
    assert not wd.launcher_running(procs, wd.SERVER_LAUNCH_MARKERS)
    procs.append({"pid": 3, "command_line": "powershell -File C:\\x\\scripts\\launch_automation_tool.ps1"})
    assert wd.launcher_running(procs, wd.SERVER_LAUNCH_MARKERS)
    assert not wd.launcher_running(procs, wd.SERVER_LAUNCH_MARKERS, self_pid=3)


def test_worker_process_detection():
    assert wd.worker_process_running([{"pid": 9, "command_line": "pythonw grok-jobs\\release_worker_kick.py"}])
    assert not wd.worker_process_running([{"pid": 9, "command_line": "python app.py"}])


def test_dry_run_writes_status_and_log_without_starting(tmp_path, monkeypatch):
    monkeypatch.setattr(wd, "port_listening", lambda port, **_: False)
    monkeypatch.setattr(wd, "list_processes", lambda: [])
    monkeypatch.setattr(wd, "worker_active_now", lambda procs, up: False)

    def boom(*a, **k):
        raise AssertionError("must not start anything in dry run")

    monkeypatch.setattr(wd, "start_server", boom)
    monkeypatch.setattr(wd, "start_chrome_helper", boom)
    status = wd.run_once(tmp_path, dry_run=True)
    assert status["actions"] == [wd.ACTION_START_SERVER, wd.ACTION_START_CHROME]
    assert (tmp_path / "grok-jobs" / "watchdog" / "status.json").is_file()
    assert (tmp_path / "grok-jobs" / "watchdog" / "watchdog.log").read_text().count("\n") == 1
    assert status["ok"] is False


def test_live_run_records_launch_time_for_cooldown(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(wd, "port_listening", lambda port, **_: port == wd.APP_PORT)
    monkeypatch.setattr(wd, "http_ok", lambda url, **_: True)
    monkeypatch.setattr(wd, "list_processes", lambda: [])
    monkeypatch.setattr(wd, "worker_active_now", lambda procs, up: False)

    class CP:
        returncode = 0

    monkeypatch.setattr(wd, "start_chrome_helper", lambda root: calls.append(root) or CP())
    first = wd.run_once(tmp_path)
    assert first["actions"] == [wd.ACTION_START_CHROME] and len(calls) == 1
    second = wd.run_once(tmp_path)
    assert second["actions"] == [] and len(calls) == 1
    assert second["notes"]["chrome"] == "down_recent_launch_cooldown"


def test_main_is_quiet_when_lock_held(tmp_path):
    lock = tmp_path / "grok-jobs" / "watchdog" / "watchdog.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("1")
    assert wd.main(["--root", str(tmp_path), "--dry-run"]) == 0
    assert not (tmp_path / "grok-jobs" / "watchdog" / "status.json").exists()


def test_server_launch_argv_is_canonical_python_app_only(tmp_path):
    python = tmp_path / ".venv-gpu" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    argv = wd.server_launch_argv(tmp_path)
    assert argv == [str(python.resolve()), "app.py"]
    joined = " ".join(argv).lower()
    assert "start.bat" not in joined
    assert "launch_automation_tool" not in joined
    assert "chrome" not in joined
    assert "http://" not in joined
