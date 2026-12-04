"""Tests for tools/daily_pack_build.py with the cadence runner stubbed (no GPU, no ComfyUI, no ffprobe)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from tools import daily_pack_build as dpb

KOHYA = "D5D22D74E4D1669198C148BA36AA69D98BD231E36D6414578DF9310969FE85FF"
OTHER = "0" * 64
TZ = dt.timezone(dt.timedelta(hours=-7))
BUSY_TEXT = "held GPU_PREFLIGHT:RESEARCH_PROCESS_RUNNING:pid=1234:python research_render.py"


class Clock:
    def __init__(self, start=None):
        self.t = start or dt.datetime(2026, 12, 3, 22, 0, tzinfo=TZ)
        self.sleeps: list[float] = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += dt.timedelta(seconds=seconds)


def write_pack(pack: Path, date: str, *, commit="c0ffee", lora=KOHYA, held=0, clip_seconds=5.0, drop_prov=False,
               drop_media=False, tag="v1") -> dict:
    media = pack / "media"
    media.mkdir(parents=True, exist_ok=True)
    still = media / "EN-still-src.png"
    still.write_bytes(b"png-" + tag.encode() + date.encode())
    copy = media / "EN-still.png"
    copy.write_bytes(still.read_bytes())  # copy without its own provenance: matched by sha256
    clip = media / "clip.mp4"
    clip.write_bytes(b"mp4-" + str(clip_seconds).encode())
    if not drop_prov:
        sha = hashlib.sha256(still.read_bytes()).hexdigest()
        (media / "EN-still-src.png.v2provenance.json").write_text(json.dumps(
            {"lora_sha256": lora, "output_sha256": sha, "execution_status": "success"}))
    if drop_media:
        clip.unlink()
    items = [
        {"id": "a", "status": "ready", "hold_reason": "", "media": ["media/EN-still.png", "media/clip.mp4"]},
        {"id": "b", "status": "held" if held else "ready", "hold_reason": "GPU_X" if held else "", "media": ["media/EN-still-src.png"]},
    ]
    manifest = {"status": "ready" if not held else "partial", "sourceCommit": commit,
                "summary": {"expected": 2, "ready": 2 - held, "held": held, "awaiting_approval": 0, "awaiting_david_post": 0},
                "items": items, "mediaPreflight": {"ok": True}}
    (pack / "manifest.json").write_text(json.dumps(manifest))
    return manifest


class Runner:
    """Stub for weekday_cadence_runner: records calls, writes a pack in the staging root like the real runner does."""

    def __init__(self, behaviours=None, **pack_kwargs):
        self.calls: list[tuple[str, Path, str]] = []
        self.behaviours = list(behaviours or [])
        self.pack_kwargs = pack_kwargs

    def __call__(self, date, stage_root, source_commit):
        self.calls.append((date, stage_root, source_commit))
        mode = self.behaviours.pop(0) if self.behaviours else "pass"
        pack = stage_root / "daily-social" / date
        if mode == "busy":
            return 3, BUSY_TEXT
        if mode == "crash":
            return 1, "boom"
        kw = dict(self.pack_kwargs)
        if mode == "hold":
            kw["held"] = 1
        write_pack(pack, date, commit=source_commit, **kw)
        return (0 if mode != "hold" else 0), "ok"


def fake_git(dirty_files=None, head="a" * 40):
    def run(*args):
        if args[0] == "rev-parse":
            return head + "\n"
        return "".join(f" M {p}\0" for p in (dirty_files or []))
    return run


@pytest.fixture
def env(tmp_path):
    (tmp_path / "grok-jobs").mkdir()
    (tmp_path / "daily-social").mkdir()
    clock = Clock()

    def make(runner=None, **kw):
        runner = runner or Runner()
        b = dpb.PackBuilder(tmp_path, now=clock.now, sleep=clock.sleep, run_runner=runner,
                            probe_duration=lambda p: float(p.read_bytes().split(b"-")[1]), git=kw.pop("git", fake_git()),
                            alive=kw.pop("alive", lambda pid: False), **kw)
        return b, runner

    return tmp_path, clock, make


def log(root):
    return json.loads((root / "grok-jobs" / "daily_pack_build_log.json").read_text())["entries"]


def status(root):
    return json.loads((root / "grok-jobs" / "daily_pack_build_status.json").read_text())


def test_pass_swaps_and_removes_staging(env):
    root, _, make = env
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    live = root / "daily-social" / "2026-12-08"
    assert (live / "manifest.json").is_file() and (live / "media" / "clip.mp4").is_file()
    assert not [p for p in (root / "daily-social").iterdir() if ".staging-" in p.name]
    assert runner.calls[0][1].name.startswith("2026-12-08.staging-")
    assert log(root)[-1]["results"][0]["result"] == "built"


def test_partial_hold_does_not_swap_and_keeps_live_pack(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", held=1, tag="old")  # existing failing pack
    before = {p.name: p.read_bytes() for p in live.rglob("*") if p.is_file()}
    b, runner = make(Runner(["hold"]))
    assert b.run(dates=["2026-12-08"]) == 1
    after = {p.name: p.read_bytes() for p in live.rglob("*") if p.is_file()}
    assert before == after
    assert not [p for p in (root / "daily-social").iterdir() if "-prev-" in p.name]
    res = log(root)[-1]["results"][0]
    assert res["result"] == "partial" and any(r.startswith("HELD") for r in res["reasons"])
    assert [p for p in (root / "daily-social").iterdir() if ".staging-" in p.name]  # kept for diagnosis
    assert "2026-12-08" in status(root)["missingDates"]


def test_runner_crash_and_no_pack_leave_live_untouched(env):
    root, _, make = env
    b, _ = make(Runner(["crash"]))
    assert b.run(dates=["2026-12-08"]) == 1
    assert not (root / "daily-social" / "2026-12-08").exists()
    assert log(root)[-1]["results"][0]["result"] == "failed"


@pytest.mark.parametrize("kwargs,reason", [
    ({"lora": OTHER}, "STILL_LORA_SHA_NOT_KOHYA"),
    ({"drop_prov": True}, "STILL_PROVENANCE_MISSING"),
    ({"clip_seconds": 2.9}, "CLIP_TOO_SHORT"),
    ({"drop_media": True}, "MEDIA_MISSING"),
])
def test_validation_failures_do_not_swap(env, kwargs, reason):
    root, _, make = env
    b, _ = make(Runner(**kwargs))
    assert b.run(dates=["2026-12-08"]) == 1
    assert not (root / "daily-social" / "2026-12-08").exists()
    assert any(reason in r for r in log(root)[-1]["results"][0]["reasons"])


def test_clip_exactly_three_seconds_passes(env):
    root, _, make = env
    b, _ = make(Runner(clip_seconds=3.0))
    assert b.run(dates=["2026-12-08"]) == 0


def test_existing_passing_pack_is_skipped_unless_force(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", tag="old")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    assert runner.calls == []
    assert log(root)[-1]["results"][0]["result"] == "skipped_passing"
    assert b.run(dates=["2026-12-08"], force=True) == 0
    assert len(runner.calls) == 1
    prevs = [p for p in (root / "daily-social").iterdir() if "-prev-" in p.name]
    assert len(prevs) == 1 and prevs[0].name.startswith("2026-12-08-prev-")
    assert (prevs[0] / "media" / "EN-still-src.png").read_bytes().startswith(b"png-old")
    assert (live / "media" / "EN-still-src.png").read_bytes().startswith(b"png-v1")


def test_failing_existing_pack_is_replaced_and_kept_as_prev(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", lora=OTHER, tag="old")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    assert len(runner.calls) == 1
    assert [p.name for p in (root / "daily-social").iterdir() if "-prev-" in p.name]
    assert b.pack_passes("2026-12-08")["ok"]


@pytest.mark.parametrize("date", ["2026-12-03", "2026-12-02", "2026-11-23"])
def test_today_or_earlier_is_refused(env, date):
    root, _, make = env
    b, runner = make()
    assert b.run(dates=[date]) == 4
    assert runner.calls == [] and not (root / "daily-social" / date).exists()
    assert log(root)[-1]["results"][0]["result"] == "refused_past"


def test_force_allows_today(env):
    root, _, make = env
    b, runner = make()
    assert b.run(dates=["2026-12-03"], force=True) == 0
    assert len(runner.calls) == 1


def test_source_commit_clean_is_head_and_reaches_runner_and_manifest(env):
    root, _, make = env
    b, runner = make(git=fake_git())
    assert b.run(dates=["2026-12-08"]) == 0
    assert runner.calls[0][2] == "a" * 40
    manifest = json.loads((root / "daily-social" / "2026-12-08" / "manifest.json").read_text())
    assert manifest["sourceCommit"] == "a" * 40


def test_source_commit_dirty_hashes_the_hand_applied_files(env):
    root, _, make = env
    (root / "tools").mkdir()
    (root / "tools" / "x.py").write_text("one")
    (root / "app.py").write_text("app1")
    git = fake_git(["tools/x.py", "app.py", "backups/old.py", "grok-jobs/x.py", "daily-social/y"])
    s1 = dpb.git_state(root, git)
    assert s1["dirty"] and s1["sourceCommit"].startswith("a" * 40 + "+dirty:") and s1["dirtyFiles"] == ["app.py", "tools/x.py"]
    assert dpb.git_state(root, git)["sourceCommit"] == s1["sourceCommit"]  # deterministic
    (root / "tools" / "x.py").write_text("two")
    assert dpb.git_state(root, git)["sourceCommit"] != s1["sourceCommit"]
    b, runner = make(git=git)
    assert b.run(dates=["2026-12-08"]) == 0
    manifest = json.loads((root / "daily-social" / "2026-12-08" / "manifest.json").read_text())
    assert manifest["sourceCommit"] == dpb.git_state(root, git)["sourceCommit"] and "+dirty:" in manifest["sourceCommit"]
    assert log(root)[-1]["dirty"] is True


def test_source_commit_with_a_real_git_repo(tmp_path):
    def g(*a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tmp_path, check=True, capture_output=True)
    g("init", "-q")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "a.py").write_text("1")
    g("add", "-A")
    g("commit", "-qm", "x")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True).stdout.strip()
    assert dpb.git_state(tmp_path) == {"head": head, "dirty": False, "dirtyFiles": [], "sourceCommit": head}
    (tmp_path / "tools" / "a.py").write_text("2")  # tracked modification
    (tmp_path / "tools" / "new_mod.py").write_text("n")  # untracked hand-applied file
    (tmp_path / "grok-jobs").mkdir()
    (tmp_path / "grok-jobs" / "ignored.json").write_text("{}")
    st = dpb.git_state(tmp_path)
    assert st["dirty"] and st["dirtyFiles"] == ["tools/a.py", "tools/new_mod.py"] and st["sourceCommit"].startswith(head + "+dirty:")


def test_next_builds_missing_dates_in_order_one_at_a_time(env):
    root, clock, make = env
    write_pack(root / "daily-social" / "2026-12-08", "2026-12-08")  # already passing
    b, runner = make()
    assert b.run(next_n=4) == 0
    # window = next 4 weekdays from the first bank day: 12/7, 12/8, 12/9, 12/10
    assert [c[0] for c in runner.calls] == ["2026-12-07", "2026-12-09", "2026-12-10"]
    res = {r["date"]: r["result"] for r in log(root)[-1]["results"]}
    assert res == {"2026-12-07": "built", "2026-12-08": "skipped_passing", "2026-12-09": "built", "2026-12-10": "built"}
    assert status(root)["missingDates"] == []
    assert b.run(next_n=4) == 0 and len(runner.calls) == 3  # idempotent


def test_next_skips_weekends_and_never_includes_today_or_past():
    assert dpb.window_dates(dt.date(2026, 12, 4), 3, None) == ["2026-12-07", "2026-12-08", "2026-12-09"]
    assert dpb.window_dates(dt.date(2026, 12, 8), 2, "2026-12-07") == ["2026-12-09", "2026-12-10"]
    assert dpb.window_dates(dt.date(2026, 12, 3), 4, "2026-12-07")[0] == "2026-12-07"


def test_next_continues_to_later_dates_after_one_fails(env):
    root, _, make = env
    b, runner = make(Runner(["hold", "pass"]))
    assert b.run(next_n=2) == 1
    assert [r["result"] for r in log(root)[-1]["results"]] == ["partial", "built"]
    assert status(root)["missingDates"][0] == "2026-12-07"


def test_gpu_busy_retries_every_15_minutes_then_succeeds(env):
    root, clock, make = env
    b, runner = make(Runner(["busy", "busy", "busy", "pass"]))
    assert b.run(dates=["2026-12-08"]) == 0
    assert clock.sleeps == [900, 900, 900]
    assert len(runner.calls) == 4
    res = log(root)[-1]["results"][0]
    assert res["result"] == "built" and res["attempts"] == 4 and res["gpuBusyWaitedSeconds"] == 2700


def test_gpu_busy_for_four_hours_exits_nonzero_with_reason(env):
    root, clock, make = env
    b, runner = make(Runner(["busy"] * 100))
    write_pack(root / "daily-social" / "2026-12-08", "2026-12-08", lora=OTHER, tag="old")
    before = (root / "daily-social" / "2026-12-08" / "manifest.json").read_bytes()
    assert b.run(dates=["2026-12-08", "2026-12-09"]) == 5
    assert sum(clock.sleeps) == 4 * 3600 and set(clock.sleeps) == {900}
    assert len(runner.calls) == 17  # first try + 16 retries
    entry = log(root)[-1]
    assert entry["reason"] == "GPU_BUSY" and entry["exit"] == 5
    assert entry["results"][0]["result"] == "gpu_busy" and "GPU_BUSY" in entry["results"][0]["reasons"]
    assert entry["results"][1]["result"] == "not_attempted"  # the shared budget is spent
    assert (root / "daily-social" / "2026-12-08" / "manifest.json").read_bytes() == before
    assert status(root)["lastResult"] == "GPU_BUSY"


def test_gpu_busy_detected_from_manifest_hold_reason(env):
    root, clock, make = env

    def runner(date, stage_root, source_commit, _n=[0]):
        _n[0] += 1
        pack = stage_root / "daily-social" / date
        if _n[0] == 1:
            write_pack(pack, date, held=1, commit=source_commit)
            m = json.loads((pack / "manifest.json").read_text())
            m["items"][1]["hold_reason"] = "GPU_PREFLIGHT:PORT_8188_IN_USE:pid=9:python"
            (pack / "manifest.json").write_text(json.dumps(m))
            return 0, ""
        write_pack(pack, date, commit=source_commit)
        return 0, ""

    b, _ = make(runner)
    assert b.run(dates=["2026-12-08"]) == 0 and clock.sleeps == [900]


def test_status_records_last_success_next_run_and_missing_dates(env):
    root, clock, make = env
    b, _ = make()
    assert b.run(next_n=4) == 0
    st = status(root)
    assert st["lastSuccessDate"] == "2026-12-03" and st["lastExit"] == 0 and st["missingDates"] == []
    assert st["windowDates"] == ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
    assert st["nextExpectedRun"].startswith("2026-12-04T01:00:00")
    assert st["missed"] is False
    b2, _ = make(Runner(["hold"] * 4))
    clock.t = dt.datetime(2026, 12, 4, 1, 0, tzinfo=TZ)
    (root / "daily-social" / "2026-12-10").rename(root / "daily-social" / "gone")
    assert b2.run(next_n=4) == 1
    st = status(root)
    assert st["lastSuccessDate"] == "2026-12-03"  # not advanced by a failed run
    assert st["missingDates"] == ["2026-12-10"]
    assert st["nextExpectedRun"].startswith("2026-12-04T05:00:00")


def test_missed_marker_when_scheduled_runs_were_skipped(env):
    root, clock, make = env
    b, _ = make()
    assert b.run(next_n=1) == 0
    assert status(root)["missed"] is False
    clock.t = dt.datetime(2026, 12, 5, 9, 0, tzinfo=TZ)  # David was not logged on for 1:00 and 5:00 on 12/4 and 12/5
    st = b.refresh_status()
    assert st["missed"] is True
    assert st["missedSlots"] == [f"2026-12-04T{h}:00:00-07:00" for h in ("01", "05")] + [f"2026-12-05T{h}:00:00-07:00" for h in ("01", "05")]
    assert st["nextExpectedRun"].startswith("2026-12-06T01:00:00")
    # a real run records what it missed, then clears the live marker
    assert b.run(next_n=1) == 0
    assert log(root)[-1]["missedSlotsBeforeThisRun"] == st["missedSlots"]
    assert status(root)["missed"] is False and status(root)["lastMissedSlots"] == st["missedSlots"]


def test_never_run_is_not_reported_as_missed(env):
    _, _, make = env
    b, _ = make()
    assert b.refresh_status()["missed"] is False


def test_second_run_while_first_is_active_is_a_harmless_noop(env):
    root, _, make = env
    b, runner = make(alive=lambda pid: True)
    (root / "grok-jobs" / "daily_pack_build.lock").write_text(json.dumps({"pid": 4242, "startedAt": dpb._iso(b.now())}))
    assert b.run(next_n=4) == 0
    assert runner.calls == [] and log(root)[-1]["result"] == "skipped_locked"


def test_stale_lock_is_taken_over(env):
    root, _, make = env
    b, runner = make(alive=lambda pid: False)
    (root / "grok-jobs" / "daily_pack_build.lock").write_text(json.dumps({"pid": 4242, "startedAt": dpb._iso(b.now())}))
    assert b.run(dates=["2026-12-08"]) == 0 and len(runner.calls) == 1
    assert not (root / "grok-jobs" / "daily_pack_build.lock").exists()


def test_dry_run_writes_nothing(env):
    root, _, make = env
    b, runner = make()
    assert b.run(next_n=2, dry_run=True) == 0
    assert runner.calls == [] and not (root / "grok-jobs" / "daily_pack_build_log.json").exists()


def test_weekend_date_is_not_attempted(env):
    root, _, make = env
    b, runner = make()
    assert b.run(dates=["2026-12-12"]) == 1 and runner.calls == []