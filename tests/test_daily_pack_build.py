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


SKIP_NOTE = "IDENTITY_CHECK_SKIPPED:NOT_GOVERNED_DEPICTION"
REJECT_NOTE = "IDENTITY_REVIEW_NOTE:EN:decision=REJECT_REVIEW:because=test"


def write_pack(pack: Path, date: str, *, commit="c0ffee", lora=KOHYA, held=0, clip_seconds=5.0, drop_prov=False,
               drop_media=False, tag="v1", identity_review_note=SKIP_NOTE) -> dict:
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
        {"id": "a", "status": "ready", "hold_reason": "", "media": ["media/EN-still.png", "media/clip.mp4"],
         "identity_review_note": identity_review_note},
        {"id": "b", "status": "held" if held else "ready", "hold_reason": "GPU_X" if held else "",
         "media": ["media/EN-still-src.png"], "identity_review_note": identity_review_note},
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
    ({"clip_seconds": 2.8}, "CLIP_TOO_SHORT"),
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


def test_clip_at_shared_duration_floor_passes(env):
    root, _, make = env
    b, _ = make(Runner(clip_seconds=2.9))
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


def approve_pack(pack, by="Research", when="2026-12-03T22:00:00-07:00"):
    manifest = pack / "manifest.json"
    rec = {"date": pack.name, "by": by, "when": when,
           "manifestSha256": hashlib.sha256(manifest.read_bytes()).hexdigest()}
    (pack / "APPROVED.json").write_text(json.dumps(rec))
    return rec


def test_window_of_five_covers_next_friday():
    assert dpb.window_dates(dt.date(2026, 12, 3), 5, "2026-12-07") == [
        "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11",
    ]


def test_approved_passing_pack_is_not_rebuilt(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", tag="old")
    rec = approve_pack(live)
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    assert runner.calls == []
    entry = log(root)[-1]["results"][0]
    assert entry["result"] == "skipped_approved"
    assert (live / "media" / "EN-still-src.png").read_bytes().startswith(b"png-old")
    st = status(root)
    assert st["approvedPacks"][0]["by"] == "Research"
    assert st["approvedPacks"][0]["manifestSha256"] == rec["manifestSha256"]
    assert st["approvedFailedValidation"] == []


def test_approved_pack_failed_validation_is_not_swapped(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", tag="old")
    approve_pack(live)
    (live / "media" / "clip.mp4").unlink()
    before = {p.relative_to(live): p.read_bytes() for p in live.rglob("*") if p.is_file()}
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 1
    assert runner.calls == []
    after = {p.relative_to(live): p.read_bytes() for p in live.rglob("*") if p.is_file()}
    assert before == after
    assert not [p for p in (root / "daily-social").iterdir() if "-prev-" in p.name or ".staging-" in p.name]
    entry = log(root)[-1]
    assert entry["reason"] == "APPROVED_PACK_FAILED_VALIDATION" and entry["exit"] == 1
    assert entry["results"][0]["result"] == "approved_pack_failed_validation"
    assert any("MEDIA_MISSING" in r for r in entry["results"][0]["reasons"])
    assert status(root)["approvedFailedValidation"] == ["2026-12-08"]
    assert status(root)["lastResult"] == "APPROVED_PACK_FAILED_VALIDATION"


def test_approved_manifest_sha_mismatch_is_not_swapped(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", tag="old")
    approve_pack(live)
    manifest = json.loads((live / "manifest.json").read_text())
    manifest["sourceCommit"] = "changed"
    (live / "manifest.json").write_text(json.dumps(manifest))
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 1 and runner.calls == []
    reasons = log(root)[-1]["results"][0]["reasons"]
    assert any("APPROVED_MANIFEST_SHA_MISMATCH" in r for r in reasons)
    assert json.loads((live / "manifest.json").read_text())["sourceCommit"] == "changed"


def test_force_rebuilds_approved_pack_and_moves_marker_to_prev(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", tag="old")
    approve_pack(live, by="Ada")
    b, runner = make()
    assert b.run(dates=["2026-12-08"], force=True) == 0
    assert len(runner.calls) == 1
    prevs = [p for p in (root / "daily-social").iterdir() if "-prev-" in p.name]
    assert len(prevs) == 1
    assert (prevs[0] / "APPROVED.json").is_file()
    assert json.loads((prevs[0] / "APPROVED.json").read_text())["by"] == "Ada"
    assert not (live / "APPROVED.json").exists()
    assert (live / "media" / "EN-still-src.png").read_bytes().startswith(b"png-v1")
    assert status(root)["approvedPacks"] == []


def test_approve_and_unapprove_write_status(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08")
    b, _ = make()
    assert b.approve("2026-12-08", "Research") == 0
    rec = json.loads((live / "APPROVED.json").read_text())
    assert rec["by"] == "Research" and rec["date"] == "2026-12-08" and rec["when"]
    assert rec["manifestSha256"] == hashlib.sha256((live / "manifest.json").read_bytes()).hexdigest()
    st = status(root)
    assert st["lastApprovalAction"]["result"] == "approved"
    assert st["approvedPacks"][0]["by"] == "Research"
    assert b.unapprove("2026-12-08") == 0
    assert not (live / "APPROVED.json").exists()
    assert status(root)["approvedPacks"] == []
    assert status(root)["lastApprovalAction"]["result"] == "unapproved"
    assert b.unapprove("2026-12-08") == 0  # idempotent
    assert log(root)[-1]["result"] == "already_unapproved"


def test_approve_refuses_missing_and_failing_pack(env):
    root, _, make = env
    b, _ = make()
    assert b.approve("2026-12-08", "Research") == 1
    write_pack(root / "daily-social" / "2026-12-08", "2026-12-08", held=1)
    assert b.approve("2026-12-08", "Research") == 1
    assert not (root / "daily-social" / "2026-12-08" / "APPROVED.json").exists()
    assert "PACK_FAILED_VALIDATION" in log(root)[-1]["reasons"]


def test_approve_requires_by_on_cli(env):
    with pytest.raises(SystemExit):
        dpb.main(["--approve", "2026-12-08"])


def test_approve_cli_roundtrip(env, monkeypatch):
    root, _, make = env
    write_pack(root / "daily-social" / "2026-12-08", "2026-12-08")
    make()  # ensure dirs
    monkeypatch.setattr(dpb, "default_probe_duration", lambda p: float(p.read_bytes().split(b"-")[1]))
    assert dpb.main(["--root", str(root), "--approve", "2026-12-08", "--by", "Ada"]) == 0
    assert json.loads((root / "daily-social" / "2026-12-08" / "APPROVED.json").read_text())["by"] == "Ada"
    assert dpb.main(["--root", str(root), "--unapprove", "2026-12-08"]) == 0
    assert not (root / "daily-social" / "2026-12-08" / "APPROVED.json").exists()


def test_approve_while_locked_fails(env):
    root, _, make = env
    write_pack(root / "daily-social" / "2026-12-08", "2026-12-08")
    b, _ = make(alive=lambda pid: True)
    (root / "grok-jobs" / "daily_pack_build.lock").write_text(json.dumps({"pid": 4242, "startedAt": dpb._iso(b.now())}))
    assert b.approve("2026-12-08", "Research") == 1
    assert not (root / "daily-social" / "2026-12-08" / "APPROVED.json").exists()
    assert log(root)[-1]["result"] == "approve_locked"


def test_recover_from_prev_when_live_missing(env):
    root, _, make = env
    write_pack(root / "daily-social" / "2026-12-08-prev-20261203-010000", "2026-12-08", tag="prev")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    live = root / "daily-social" / "2026-12-08"
    assert (live / "media" / "EN-still-src.png").read_bytes().startswith(b"png-prev")
    assert not (root / "daily-social" / "2026-12-08-prev-20261203-010000").exists()
    assert runner.calls == []  # restored passing pack is skipped
    assert log(root)[-1]["recoveries"] == [
        {"date": "2026-12-08", "result": "restored_from_prev", "from": "2026-12-08-prev-20261203-010000"}
    ]


def test_recover_from_passing_staging(env):
    root, _, make = env
    stage = root / "daily-social" / "2026-12-08.staging-20261203-010000"
    write_pack(stage / "daily-social" / "2026-12-08", "2026-12-08", tag="staged")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    assert (root / "daily-social" / "2026-12-08" / "media" / "EN-still-src.png").read_bytes().startswith(b"png-staged")
    assert not stage.exists()
    assert runner.calls == []
    assert log(root)[-1]["recoveries"][0]["result"] == "restored_from_staging"


def test_recover_does_not_use_failing_staging(env):
    root, _, make = env
    stage = root / "daily-social" / "2026-12-08.staging-20261203-010000"
    write_pack(stage / "daily-social" / "2026-12-08", "2026-12-08", held=1, tag="bad")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 1  # RECOVERY_NO_VALID_CANDIDATE, even if the later build succeeds
    assert len(runner.calls) == 1
    assert stage.exists()  # left for diagnosis; too new to clean up
    entry = log(root)[-1]
    assert entry["reason"] == "RECOVERY_NO_VALID_CANDIDATE" and entry["exit"] == 1
    assert entry["recoveries"][0]["result"] == "RECOVERY_NO_VALID_CANDIDATE"
    assert (root / "daily-social" / "2026-12-08" / "media" / "EN-still-src.png").read_bytes().startswith(b"png-v1")


def test_recover_prefers_passing_staging_over_unapproved_prev(env):
    root, _, make = env
    write_pack(root / "daily-social" / "2026-12-08-prev-20261203-010000", "2026-12-08", tag="old")
    stage = root / "daily-social" / "2026-12-08.staging-20261203-020000"
    write_pack(stage / "daily-social" / "2026-12-08", "2026-12-08", tag="new")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    assert (root / "daily-social" / "2026-12-08" / "media" / "EN-still-src.png").read_bytes().startswith(b"png-new")
    assert (root / "daily-social" / "2026-12-08-prev-20261203-010000").is_dir()
    assert not stage.exists()
    assert runner.calls == []
    assert log(root)[-1]["recoveries"][0]["result"] == "restored_from_staging"


def test_recover_approved_prev_wins_over_passing_staging(env):
    """A mid --force swap can leave an approved -prev- and a new passing staging pack; approval wins."""
    root, _, make = env
    prev = root / "daily-social" / "2026-12-08-prev-20261203-010000"
    write_pack(prev, "2026-12-08", tag="approved-old")
    approve_pack(prev, by="Ada")
    stage = root / "daily-social" / "2026-12-08.staging-20261203-020000"
    write_pack(stage / "daily-social" / "2026-12-08", "2026-12-08", tag="new")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    live = root / "daily-social" / "2026-12-08"
    assert (live / "media" / "EN-still-src.png").read_bytes().startswith(b"png-approved-old")
    assert (live / "APPROVED.json").is_file()
    assert json.loads((live / "APPROVED.json").read_text())["by"] == "Ada"
    assert not prev.exists()
    assert stage.exists()  # staging was not used
    assert runner.calls == []
    rec = log(root)[-1]["recoveries"][0]
    assert rec["result"] == "restored_from_approved_prev" and rec["from"] == prev.name
    assert status(root)["approvedPacks"][0]["by"] == "Ada"


def test_recover_approved_prev_sha_mismatch_loses_to_passing_staging(env):
    root, _, make = env
    prev = root / "daily-social" / "2026-12-08-prev-20261203-010000"
    write_pack(prev, "2026-12-08", tag="approved-old")
    approve_pack(prev, by="Ada")
    manifest = json.loads((prev / "manifest.json").read_text())
    manifest["sourceCommit"] = "changed"
    (prev / "manifest.json").write_text(json.dumps(manifest))
    stage = root / "daily-social" / "2026-12-08.staging-20261203-020000"
    write_pack(stage / "daily-social" / "2026-12-08", "2026-12-08", tag="new")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    assert (root / "daily-social" / "2026-12-08" / "media" / "EN-still-src.png").read_bytes().startswith(b"png-new")
    assert prev.is_dir() and (prev / "APPROVED.json").is_file()
    assert not stage.exists()
    assert runner.calls == []
    assert log(root)[-1]["recoveries"][0]["result"] == "restored_from_staging"


def test_recover_validates_before_restore_skips_failing_newer_prev(env):
    root, _, make = env
    older = root / "daily-social" / "2026-12-08-prev-20261201-010000"
    newer = root / "daily-social" / "2026-12-08-prev-20261203-010000"
    write_pack(older, "2026-12-08", tag="good")
    write_pack(newer, "2026-12-08", held=1, tag="bad")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    live = root / "daily-social" / "2026-12-08"
    assert (live / "media" / "EN-still-src.png").read_bytes().startswith(b"png-good")
    assert not older.exists()
    assert newer.is_dir()  # failing newer prev was not restored
    assert runner.calls == []
    rec = log(root)[-1]["recoveries"][0]
    assert rec["result"] == "restored_from_prev" and rec["from"] == "2026-12-08-prev-20261201-010000"


def test_recover_no_valid_candidate_restores_nothing_and_exits_nonzero(env):
    root, _, make = env
    prev = root / "daily-social" / "2026-12-08-prev-20261203-010000"
    stage = root / "daily-social" / "2026-12-08.staging-20261203-020000"
    write_pack(prev, "2026-12-08", held=1, tag="bad-prev")
    write_pack(stage / "daily-social" / "2026-12-08", "2026-12-08", held=1, tag="bad-stage")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 1
    assert prev.is_dir() and stage.is_dir()
    assert not (root / "daily-social" / "2026-12-08" / "APPROVED.json").exists()
    # a later build may still succeed, but the failed recovery is the run reason
    assert len(runner.calls) == 1
    assert (root / "daily-social" / "2026-12-08" / "media" / "EN-still-src.png").read_bytes().startswith(b"png-v1")
    entry = log(root)[-1]
    assert entry["reason"] == "RECOVERY_NO_VALID_CANDIDATE" and entry["exit"] == 1
    rec = entry["recoveries"][0]
    assert rec["result"] == "RECOVERY_NO_VALID_CANDIDATE" and rec["date"] == "2026-12-08"
    assert status(root)["lastResult"] == "RECOVERY_NO_VALID_CANDIDATE"


def test_recover_does_not_overwrite_live(env):
    root, _, make = env
    write_pack(root / "daily-social" / "2026-12-08", "2026-12-08", tag="live")
    write_pack(root / "daily-social" / "2026-12-08-prev-20261203-010000", "2026-12-08", tag="prev")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    assert (root / "daily-social" / "2026-12-08" / "media" / "EN-still-src.png").read_bytes().startswith(b"png-live")
    assert (root / "daily-social" / "2026-12-08-prev-20261203-010000").is_dir()
    assert runner.calls == []
    assert log(root)[-1]["recoveries"] == []


def test_cleanup_keeps_newest_two_prevs(env):
    root, _, make = env
    social = root / "daily-social"
    write_pack(social / "2026-12-08", "2026-12-08")
    for i, tag in enumerate(["a", "b", "c", "d"], 1):
        write_pack(social / f"2026-12-08-prev-2026120{i}-010000", "2026-12-08", tag=tag)
    b, _ = make()
    assert b.run(dates=["2026-12-09"]) == 0
    prevs = sorted(p.name for p in social.iterdir() if "-prev-" in p.name)
    assert prevs == ["2026-12-08-prev-20261203-010000", "2026-12-08-prev-20261204-010000"]
    assert (social / "2026-12-08").is_dir()
    deleted = {c["path"] for c in log(root)[-1]["cleanup"] if c["action"] == "deleted_prev"}
    assert deleted == {"2026-12-08-prev-20261201-010000", "2026-12-08-prev-20261202-010000"}


def test_cleanup_deletes_old_staging_only_and_spares_foreign_folders(env):
    import os
    root, clock, make = env
    social = root / "daily-social"
    old = social / "2026-12-08.staging-20261129-010000"
    recent = social / "2026-12-08.staging-20261202-010000"
    write_pack(old / "daily-social" / "2026-12-08", "2026-12-08", held=1, tag="old")
    write_pack(recent / "daily-social" / "2026-12-08", "2026-12-08", held=1, tag="new")
    old_ts = (clock.t - dt.timedelta(days=4)).timestamp()
    recent_ts = (clock.t - dt.timedelta(days=1)).timestamp()
    os.utime(old, (old_ts, old_ts))
    os.utime(recent, (recent_ts, recent_ts))
    (social / "2026-12-07-run160730").mkdir()
    (social / "copy-bank").mkdir()
    write_pack(social / "2026-12-07", "2026-12-07")
    write_pack(social / "2026-12-08", "2026-12-08")  # live pack present so leftover staging is cleanup, not recovery
    b, _ = make()
    assert b.run(dates=["2026-12-09"]) == 0
    assert not old.exists() and recent.exists()
    assert (social / "2026-12-07-run160730").is_dir()
    assert (social / "copy-bank").is_dir()
    assert (social / "2026-12-07").is_dir()
    assert log(root)[-1]["cleanup"] == [{"action": "deleted_staging", "path": old.name}]


def test_cleanup_never_deletes_live_or_approved_prev(env):
    root, _, make = env
    social = root / "daily-social"
    write_pack(social / "2026-12-08", "2026-12-08", tag="live")
    approve_pack(social / "2026-12-08")
    # oldest prev is approved; plus three unapproved prevs
    approved_prev = social / "2026-12-08-prev-20261201-010000"
    write_pack(approved_prev, "2026-12-08", tag="approved-old")
    approve_pack(approved_prev, by="Ada")
    for i, tag in enumerate(["x", "y", "z"], 2):
        write_pack(social / f"2026-12-08-prev-2026120{i}-010000", "2026-12-08", tag=tag)
    b, _ = make()
    assert b.run(dates=["2026-12-09"]) == 0
    assert (social / "2026-12-08" / "APPROVED.json").is_file()
    assert approved_prev.is_dir() and (approved_prev / "APPROVED.json").is_file()
    prevs = sorted(p.name for p in social.iterdir() if "-prev-" in p.name)
    assert prevs == [
        "2026-12-08-prev-20261201-010000",  # approved, kept even though oldest
        "2026-12-08-prev-20261203-010000",
        "2026-12-08-prev-20261204-010000",
    ]


def test_task_wrapper_is_crlf_and_imports_committed_main(tmp_path):
    wrapper = tmp_path / "grok-jobs" / "daily_pack_build.py"
    dpb.write_task_wrapper(wrapper)
    data = wrapper.read_bytes()
    assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")
    assert not data.startswith(b"\xef\xbb\xbf")
    assert b"from tools.daily_pack_build import main" in data
    # Run it against an isolated root: put the committed module on sys.path via the wrapper's parent.
    tools = tmp_path / "tools"
    tools.mkdir()
    import shutil
    shutil.copy(dpb.__file__, tools / "daily_pack_build.py")
    import tools.media_validity as mv
    import tools.i2v_presentation_adapter as pres
    import tools.video_frame_probe as vfp
    shutil.copy(mv.__file__, tools / "media_validity.py")
    shutil.copy(pres.__file__, tools / "i2v_presentation_adapter.py")
    shutil.copy(vfp.__file__, tools / "video_frame_probe.py")
    import tools.pack_posted as pp
    import tools.rejected_clip_shas as rcs
    shutil.copy(pp.__file__, tools / "pack_posted.py")
    shutil.copy(rcs.__file__, tools / "rejected_clip_shas.py")
    tools.joinpath("__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "daily-social").mkdir()
    (tmp_path / "grok-jobs").mkdir(exist_ok=True)
    import subprocess, sys
    done = subprocess.run([sys.executable, str(wrapper), "--root", str(tmp_path), "--status"],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    st = json.loads((tmp_path / "grok-jobs" / "daily_pack_build_status.json").read_text())
    assert st["windowDays"] == 5 and "2026-12-11" in st.get("windowDates", st.get("windowDates", []))


def write_source_still(path: Path, payload: bytes, *, lora=KOHYA):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    (path.parent / (path.name + ".v2provenance.json")).write_text(json.dumps({
        "lora_sha256": lora, "output_sha256": sha, "execution_status": "success",
        "output_path": str(path),
    }))
    return sha


def test_next_skips_valid_unapproved_packs(env):
    """A live pack that validates is skipped by --next even when Social has not approved it."""
    root, _, make = env
    write_pack(root / "daily-social" / "2026-12-08", "2026-12-08")
    assert not (root / "daily-social" / "2026-12-08" / "APPROVED.json").exists()
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    assert runner.calls == []
    assert log(root)[-1]["results"][0]["result"] == "skipped_passing"


def test_recover_approved_prev_with_deleted_clip_is_not_restored(env):
    """Approval SHA match is not enough: a prev that fails validate_pack must not be restored."""
    root, _, make = env
    prev = root / "daily-social" / "2026-12-08-prev-20261203-010000"
    write_pack(prev, "2026-12-08", tag="approved-old")
    approve_pack(prev, by="Ada")
    (prev / "media" / "clip.mp4").unlink()
    assert json.loads((prev / "APPROVED.json").read_text())["manifestSha256"] == hashlib.sha256((prev / "manifest.json").read_bytes()).hexdigest()
    stage = root / "daily-social" / "2026-12-08.staging-20261203-020000"
    write_pack(stage / "daily-social" / "2026-12-08", "2026-12-08", tag="new")
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 0
    live = root / "daily-social" / "2026-12-08"
    assert (live / "media" / "EN-still-src.png").read_bytes().startswith(b"png-new")
    assert prev.is_dir() and (prev / "APPROVED.json").is_file()
    assert not stage.exists()
    assert runner.calls == []
    assert log(root)[-1]["recoveries"][0]["result"] == "restored_from_staging"


def test_recover_broken_approved_prev_alone_is_no_valid_candidate(env):
    root, _, make = env
    prev = root / "daily-social" / "2026-12-08-prev-20261203-010000"
    write_pack(prev, "2026-12-08", tag="approved-old")
    approve_pack(prev, by="Ada")
    (prev / "media" / "clip.mp4").unlink()
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 1
    # The broken approved prev is not restored; a later build of the missing date may still succeed.
    assert prev.is_dir() and (prev / "APPROVED.json").is_file()
    assert (prev / "media" / "EN-still-src.png").read_bytes().startswith(b"png-approved-old")
    assert len(runner.calls) == 1
    rec = log(root)[-1]
    assert rec["recoveries"][0]["result"] == "RECOVERY_NO_VALID_CANDIDATE"
    assert rec["reason"] == "RECOVERY_NO_VALID_CANDIDATE"
    assert rec["exit"] == 1


def test_identity_reject_review_is_needs_review_and_is_not_rebuilt(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", identity_review_note=REJECT_NOTE)
    b, runner = make()
    assert b.run(dates=["2026-12-08"]) == 1
    assert runner.calls == []
    rec = log(root)[-1]
    assert rec["results"][0]["result"] == "needs_review"
    assert rec["reason"] == "NEEDS_REVIEW"
    assert rec["exit"] == 1
    assert any("IDENTITY_REJECT_REVIEW" in r for r in rec["results"][0]["reasons"])
    st = status(root)
    assert "2026-12-08" in st["needsReviewDates"]
    assert "2026-12-08" not in st["missingDates"]
    assert (live / "media" / "EN-still.png").is_file()


def test_identity_missing_and_malformed_need_review(env):
    root, _, make = env
    missing = root / "daily-social" / "2026-12-08"
    write_pack(missing, "2026-12-08", identity_review_note="")
    check = dpb.validate_pack(missing, lambda p: 5.0)
    assert not check["ok"] and check["identityOnly"]
    assert any("IDENTITY_MISSING" in r for r in check["reasons"])
    malformed = root / "daily-social" / "2026-12-09"
    write_pack(malformed, "2026-12-09", identity_review_note="IDENTITY_REVIEW_NOTE:EN:because=no-decision")
    check = dpb.validate_pack(malformed, lambda p: 5.0)
    assert not check["ok"] and check["identityOnly"]
    assert any("IDENTITY_MALFORMED" in r for r in check["reasons"])
    b, runner = make()
    assert b.run(next_n=3) == 1  # 12/8 and 12/9 need review; 12/7 is built
    assert "2026-12-08" not in [c[0] for c in runner.calls]
    assert "2026-12-09" not in [c[0] for c in runner.calls]
    assert "2026-12-07" in [c[0] for c in runner.calls]


def test_clip_reject_note_needs_sha_bound_review(env):
    root, _, make = env
    pack = root / "daily-social" / "2026-12-08"
    write_pack(pack, "2026-12-08")
    manifest = json.loads((pack / "manifest.json").read_text())
    manifest["items"].append({
        "id": "EN-tiktok", "status": "ready", "hold_reason": "",
        "media": ["media/clip.mp4"], "identity_review_note": REJECT_NOTE,
    })
    manifest["summary"]["expected"] = 3
    manifest["summary"]["ready"] = 3
    (pack / "manifest.json").write_text(json.dumps(manifest))
    check = dpb.validate_pack(pack, lambda p: 5.0)
    assert not check["ok"] and check["identityOnly"]
    assert any("IDENTITY_REJECT_REVIEW:EN-tiktok:media/clip.mp4" in r for r in check["reasons"])
    b, _ = make()
    assert b.review_item("2026-12-08", "EN-tiktok", "Social", verdict="pass") == 0
    rec = json.loads((pack / "REVIEWS.json").read_text())["items"]["EN-tiktok"]
    assert rec["sha256"] == hashlib.sha256((pack / "media" / "clip.mp4").read_bytes()).hexdigest()
    assert rec["media"] == "media/clip.mp4"
    assert dpb.validate_pack(pack, lambda p: 5.0)["ok"]
    # a later replace of the clip invalidates the review
    (pack / "media" / "clip.mp4").write_bytes(b"mp4-9.0")
    check = dpb.validate_pack(pack, lambda p: 9.0)
    assert not check["ok"] and check["identityOnly"]


def test_review_clears_identity_only_while_sha_matches(env, monkeypatch):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", identity_review_note=REJECT_NOTE)
    b, _ = make()
    assert b.approve("2026-12-08", "Social") == 1  # still needs reviews
    assert not (live / "APPROVED.json").exists()
    assert b.review_item("2026-12-08", "a", "Social", verdict="pass") == 0
    assert b.review_item("2026-12-08", "b", "Social", verdict="pass") == 0
    reviews = json.loads((live / "REVIEWS.json").read_text())
    sha_a = hashlib.sha256((live / "media" / "EN-still.png").read_bytes()).hexdigest()
    assert reviews["items"]["a"]["sha256"] == sha_a
    assert reviews["items"]["a"]["by"] == "Social" and reviews["items"]["a"]["verdict"] == "pass"
    check = dpb.validate_pack(live, lambda p: 5.0)
    assert check["ok"]
    # a later replace of the still invalidates the review
    (live / "media" / "EN-still.png").write_bytes(b"png-replaced-bytes")
    (live / "media" / "EN-still-src.png").write_bytes(b"png-replaced-bytes")
    sha = hashlib.sha256(b"png-replaced-bytes").hexdigest()
    (live / "media" / "EN-still-src.png.v2provenance.json").write_text(json.dumps({
        "lora_sha256": KOHYA, "output_sha256": sha, "execution_status": "success"}))
    check = dpb.validate_pack(live, lambda p: 5.0)
    assert not check["ok"] and check["identityOnly"]
    # re-review + one-step approve
    monkeypatch.setattr(dpb, "default_probe_duration", lambda p: 5.0)
    assert dpb.main(["--root", str(root), "--approve", "2026-12-08", "--by", "Social",
                     "--reviewed-items", "a,b"]) == 0
    assert (live / "APPROVED.json").is_file()
    rec = json.loads((live / "APPROVED.json").read_text())
    assert rec["by"] == "Social"
    ids = {r["id"] for r in rec["reviews"]}
    assert ids >= {"a", "b"}
    assert dpb.validate_pack(live, lambda p: 5.0)["ok"]


def test_review_cli_roundtrip(env, monkeypatch):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", identity_review_note=REJECT_NOTE)
    make()
    monkeypatch.setattr(dpb, "default_probe_duration", lambda p: 5.0)
    assert dpb.main(["--root", str(root), "--review", "2026-12-08", "--item", "a", "--by", "Social", "--verdict", "pass"]) == 0
    rec = json.loads((live / "REVIEWS.json").read_text())["items"]["a"]
    assert rec["by"] == "Social" and rec["sha256"]


def test_replace_item_success_and_refusals(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08")
    b, _ = make()
    src = root / "incoming" / "EN-still.png"
    new_bytes = b"png-replacement-still"
    write_source_still(src, new_bytes)
    assert b.replace_item("2026-12-08", "a", src, "Research") == 0
    assert (live / "media" / "EN-still.png").read_bytes() == new_bytes
    # shared same-sha copy is updated too
    assert (live / "media" / "EN-still-src.png").read_bytes() == new_bytes
    assert (live / "media" / "EN-still.png.v2provenance.json").is_file()
    prevs = [p for p in (root / "daily-social").iterdir() if p.name.startswith("2026-12-08-prev-")]
    assert prevs
    backups = [p for p in (root / "daily-social").iterdir() if "itemprev" in p.name]
    assert backups
    # approved pack is refused
    assert b.approve("2026-12-08", "Social") == 0
    src2 = root / "incoming" / "EN-still-2.png"
    write_source_still(src2, b"png-second-replacement")
    assert b.replace_item("2026-12-08", "a", src2, "Research") == 1
    assert "PACK_IS_APPROVED" in " ".join(log(root)[-1]["reasons"])
    assert (live / "media" / "EN-still.png").read_bytes() == new_bytes
    assert b.unapprove("2026-12-08") == 0
    # missing sidecar
    bare = root / "incoming" / "bare.png"
    bare.write_bytes(b"png-no-sidecar")
    assert b.replace_item("2026-12-08", "a", bare, "Research") == 1
    assert "PROVENANCE_SIDECAR_MISSING" in " ".join(log(root)[-1]["reasons"])
    # legacy / mismatched lora
    bad_lora = root / "incoming" / "legacy.png"
    write_source_still(bad_lora, b"png-legacy-lora", lora="DEADBEEF" * 8)
    assert b.replace_item("2026-12-08", "a", bad_lora, "Research") == 1
    assert "LEGACY_OR_MISMATCHED_LORA_SHA" in " ".join(log(root)[-1]["reasons"])
    # output sha mismatch
    mismatch = root / "incoming" / "mismatch.png"
    write_source_still(mismatch, b"png-claimed")
    (mismatch.parent / (mismatch.name + ".v2provenance.json")).write_text(json.dumps({
        "lora_sha256": KOHYA, "output_sha256": "00" * 32, "execution_status": "success"}))
    assert b.replace_item("2026-12-08", "a", mismatch, "Research") == 1
    assert "OUTPUT_SHA256_MISMATCH" in " ".join(log(root)[-1]["reasons"])


def test_replace_item_invalidates_prior_review(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", identity_review_note=REJECT_NOTE)
    b, _ = make()
    assert b.review_item("2026-12-08", "a", "Social") == 0
    assert b.review_item("2026-12-08", "b", "Social") == 0
    assert dpb.validate_pack(live, lambda p: 5.0)["ok"]
    src = root / "incoming" / "EN-still.png"
    write_source_still(src, b"png-after-review")
    assert b.replace_item("2026-12-08", "a", src, "Research") == 0
    check = dpb.validate_pack(live, lambda p: 5.0)
    assert not check["ok"] and check["identityOnly"]


def test_swap_rewrites_sidecar_path_fields_not_shas(env):
    root, _, make = env

    class PathRunner(Runner):
        def __call__(self, date, stage_root, source_commit):
            code, text = super().__call__(date, stage_root, source_commit)
            pack = stage_root / "daily-social" / date
            still = pack / "media" / "EN-still-src.png"
            sha = hashlib.sha256(still.read_bytes()).hexdigest()
            side = pack / "media" / "EN-still-src.png.v2provenance.json"
            side.write_text(json.dumps({
                "lora_sha256": KOHYA,
                "output_sha256": sha,
                "IMAGE_PATH": str(still),
                "output_path": str(still),
                "output_identity": str(still),
                "execution_status": "success",
            }))
            return code, text

    b, runner = make(PathRunner())
    assert b.run(dates=["2026-12-08"]) == 0
    live = root / "daily-social" / "2026-12-08"
    side = json.loads((live / "media" / "EN-still-src.png.v2provenance.json").read_text())
    live_still = str((live / "media" / "EN-still-src.png").resolve())
    assert side["IMAGE_PATH"] == live_still
    assert side["output_path"] == live_still
    assert side["output_identity"] == live_still
    assert ".staging-" not in side["IMAGE_PATH"]
    assert side["output_sha256"] == hashlib.sha256((live / "media" / "EN-still-src.png").read_bytes()).hexdigest()
    assert side["lora_sha256"] == KOHYA


def test_rewrite_sidecar_paths_repairs_existing_pack_in_place(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08")
    still = live / "media" / "EN-still-src.png"
    sha = hashlib.sha256(still.read_bytes()).hexdigest()
    stale = r"C:\Users\David\Documents\Automation tool\daily-social\2026-12-08.staging-20261203-215331\daily-social\2026-12-08\media\EN-still-src.png"
    side = live / "media" / "EN-still-src.png.v2provenance.json"
    side.write_text(json.dumps({
        "lora_sha256": KOHYA, "output_sha256": sha, "IMAGE_PATH": stale,
        "output_path": stale, "output_identity": stale,
    }))
    assert dpb.rewrite_sidecar_paths(live) == 1
    rec = json.loads(side.read_text())
    assert rec["IMAGE_PATH"].endswith("EN-still-src.png")
    assert "staging-" not in rec["IMAGE_PATH"]
    assert rec["output_sha256"] == sha and rec["lora_sha256"] == KOHYA


def test_approve_force_without_reviews_refuses(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08", identity_review_note=REJECT_NOTE)
    b, _ = make()
    assert b.approve("2026-12-08", "Social", force=True) == 1
    assert not (live / "APPROVED.json").exists()
    assert "IDENTITY_REVIEW_REQUIRED" in " ".join(log(root)[-1]["reasons"])
    # force still cannot skip reviews; reviewed-items clears and approves
    assert b.approve("2026-12-08", "Social", force=True, reviewed_items=["a", "b"]) == 0
    assert (live / "APPROVED.json").is_file()
    assert dpb.validate_pack(live, lambda p: 5.0)["ok"]


def test_replace_item_rewrites_provider_json(env):
    root, _, make = env
    live = root / "daily-social" / "2026-12-08"
    write_pack(live, "2026-12-08")
    old_provider = live / "media" / "EN-still.png.provider.json"
    old_provider.write_text(json.dumps({
        "prompt": "old still prompt", "target": str(live / "media" / "EN-still.png"),
        "v2OutputSha256": hashlib.sha256((live / "media" / "EN-still.png").read_bytes()).hexdigest(),
    }))
    b, _ = make()
    src = root / "incoming" / "EN-still.png"
    new_bytes = b"png-provider-rewrite"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(new_bytes)
    sha = hashlib.sha256(new_bytes).hexdigest()
    (src.parent / (src.name + ".v2provenance.json")).write_text(json.dumps({
        "lora_sha256": KOHYA, "output_sha256": sha, "execution_status": "success",
        "prompt": "new still prompt from sidecar",
    }))
    (src.parent / (src.name + ".provider.json")).write_text(json.dumps({
        "prompt": "new still prompt from sidecar", "target": str(src),
        "v2OutputSha256": sha,
    }))
    assert b.replace_item("2026-12-08", "a", src, "Research") == 0
    rec = json.loads((live / "media" / "EN-still.png.provider.json").read_text())
    assert rec["v2OutputSha256"] == sha
    assert rec["output_sha256"] == sha
    assert rec["prompt"] == "new still prompt from sidecar"
    assert rec["target"].endswith("EN-still.png")
    assert "incoming" not in rec["target"].replace("/", "\\")
    backups = list((root / "daily-social").glob("2026-12-08-itemprev-*/a/EN-still.png.provider.json"))
    assert backups
    assert json.loads(backups[0].read_text())["prompt"] == "old still prompt"


def test_cleanup_prunes_itemprev_and_old_replace_staging(env):
    root, clock, make = env
    social = root / "daily-social"
    for stamp in ("20261201-010000", "20261202-010000", "20261203-010000"):
        folder = social / f"2026-12-08-itemprev-{stamp}" / "a"
        folder.mkdir(parents=True)
        (folder / "EN-still.png").write_bytes(b"old")
    old_stage = social / "2026-12-08.replace-staging-20261129-010000"
    (old_stage / "daily-social" / "2026-12-08").mkdir(parents=True)
    (old_stage / "daily-social" / "2026-12-08" / "marker.txt").write_text("stale")
    fresh_stage = social / "2026-12-08.replace-staging-20261203-010000"
    (fresh_stage / "daily-social" / "2026-12-08").mkdir(parents=True)
    (fresh_stage / "daily-social" / "2026-12-08" / "marker.txt").write_text("fresh")
    # mtimes: clock is 2026-12-03 22:00; make old staging look 4 days old
    import os
    old_ts = (clock.now() - dt.timedelta(days=4)).timestamp()
    os.utime(old_stage, (old_ts, old_ts))
    b, _ = make()
    actions = b.cleanup()
    kinds = {a["action"]: a["path"] for a in actions if "path" in a}
    assert any(a["action"] == "deleted_itemprev" for a in actions)
    leftover = sorted(p.name for p in social.iterdir() if "-itemprev-" in p.name)
    assert leftover == ["2026-12-08-itemprev-20261202-010000", "2026-12-08-itemprev-20261203-010000"]
    assert not old_stage.exists()
    assert fresh_stage.is_dir()
