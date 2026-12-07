"""tools/pack_posted.py: posted.json is written atomically, never touches manifest.json, and is outside the approval hash."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.test_daily_pack_build import Clock, Runner, fake_git, write_pack
from tools import daily_pack_build as dpb
from tools import pack_posted as pp

DATE = "2026-12-08"


@pytest.fixture
def env(tmp_path):
    (tmp_path / "grok-jobs").mkdir()
    (tmp_path / "daily-social").mkdir()
    clock = Clock()

    def make(runner=None):
        return dpb.PackBuilder(tmp_path, now=clock.now, sleep=clock.sleep, run_runner=runner or Runner(),
                               probe_duration=lambda p: float(p.read_bytes().split(b"-")[1]),
                               git=fake_git(), alive=lambda pid: False)

    return tmp_path, make


def pack_with_platforms(root: Path) -> Path:
    live = root / "daily-social" / DATE
    write_pack(live, DATE)
    manifest = json.loads((live / "manifest.json").read_text())
    manifest["items"][0].update(platform="tiktok", posted_url="", posted_at="")
    manifest["items"][1].update(platform="facebook")
    (live / "manifest.json").write_text(json.dumps(manifest))
    return live


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_record_pack_post_writes_only_posted_json(env):
    root, make = env
    b = make()
    live = pack_with_platforms(root)
    assert b.approve(DATE, "Social") == 0
    manifest_bytes = (live / "manifest.json").read_bytes()
    manifest_mtime = (live / "manifest.json").stat().st_mtime_ns
    approved_bytes = (live / "APPROVED.json").read_bytes()
    digest = dpb.pack_files_digest(live)
    entry = pp.record_pack_post(live, "a", "TikTok", "https://www.tiktok.com/@x/video/1", "2026-12-08T09:03:00-07:00")
    assert entry["platform"] == "tiktok" and entry["url"].endswith("/video/1")
    posted = json.loads((live / "posted.json").read_text())
    assert posted["date"] == DATE and posted["posts"][0]["item"] == "a" and posted["posts"][0]["posted_at"] == "2026-12-08T09:03:00-07:00"
    # manifest.json and the approval are byte-identical; the approval hash and the pack digest ignore posted.json
    assert (live / "manifest.json").read_bytes() == manifest_bytes
    assert (live / "manifest.json").stat().st_mtime_ns == manifest_mtime
    assert (live / "APPROVED.json").read_bytes() == approved_bytes
    assert dpb.approval_problems(live, dpb.read_approval(live), b.probe) == []
    assert dpb.pack_files_digest(live) == digest
    assert dpb.PACK_HASH_IGNORED_FILES == {"posted.json", "posted.json.lock"}
    check = dpb.validate_pack(live, b.probe)
    assert check["ok"] and check["posted"] == [{"item": "a", "platform": "tiktok",
                                                 "url": "https://www.tiktok.com/@x/video/1", "posted_at": "2026-12-08T09:03:00-07:00"}]
    assert sorted(p.name for p in live.iterdir() if p.is_file()) == ["APPROVED.json", "manifest.json", "posted.json"]


def test_record_again_replaces_and_keeps_history(env):
    root, _ = env
    live = pack_with_platforms(root)
    pp.record_pack_post(live, "a", "tiktok", "https://t.example/1", "2026-12-08T09:03:00-07:00")
    pp.record_pack_post(live, "b", "facebook", "https://f.example/1", "2026-12-08T09:04:00-07:00")
    pp.record_pack_post(live, "a", "tiktok", "https://t.example/2", "2026-12-08T09:30:00-07:00")
    posts = pp.read_posted(live)["posts"]
    assert len(posts) == 2
    a = next(p for p in posts if p["item"] == "a")
    assert a["url"] == "https://t.example/2" and a["history"][0]["url"] == "https://t.example/1"


@pytest.mark.parametrize("args,expect", [
    (("zzz", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00"), "ITEM_NOT_FOUND:zzz"),
    (("a", "facebook", "https://t.example/1", "2026-12-08T09:00:00-07:00"), "PLATFORM_MISMATCH"),
    (("a", "tiktok", "ftp://t.example/1", "2026-12-08T09:00:00-07:00"), "URL_NOT_HTTP"),
    (("a", "tiktok", "", "2026-12-08T09:00:00-07:00"), "URL_NOT_HTTP"),
    (("a", "tiktok", "https://t.example/1", "yesterday"), "POSTED_AT_NOT_ISO"),
    (("a", "tiktok", "https://t.example/1", ""), "POSTED_AT_MISSING"),
    (("a", "", "https://t.example/1", "2026-12-08T09:00:00-07:00"), "PLATFORM_MISSING"),
    (("", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00"), "ITEM_MISSING"),
])
def test_bad_input_writes_nothing(env, args, expect):
    root, _ = env
    live = pack_with_platforms(root)
    with pytest.raises(pp.PostRecordError, match=expect):
        pp.record_pack_post(live, *args)
    assert not (live / "posted.json").exists() and not (live / "posted.json.lock").exists()


def test_missing_pack_or_manifest(tmp_path):
    with pytest.raises(pp.PostRecordError, match="PACK_MISSING"):
        pp.record_pack_post(tmp_path / "nope", "a", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00")
    (tmp_path / "empty").mkdir()
    with pytest.raises(pp.PostRecordError, match="MANIFEST_MISSING_OR_UNREADABLE"):
        pp.record_pack_post(tmp_path / "empty", "a", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00")


def test_write_is_atomic_when_the_replace_fails(env, monkeypatch):
    root, _ = env
    live = pack_with_platforms(root)
    pp.record_pack_post(live, "a", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00")
    before = (live / "posted.json").read_bytes()
    real = os.replace

    def failing(src, dst, *a, **k):
        if str(dst).endswith("posted.json"):
            raise OSError("simulated crash before the swap")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(pp.os, "replace", failing)
    with pytest.raises(pp.PostRecordError, match="POSTED_WRITE_FAILED"):
        pp.record_pack_post(live, "b", "facebook", "https://f.example/1", "2026-12-08T09:05:00-07:00")
    monkeypatch.undo()
    assert (live / "posted.json").read_bytes() == before  # the old file is intact
    assert not (live / "posted.json.lock").exists()  # the lock is released


def test_lock_busy_then_stale_lock_is_cleared(env, monkeypatch):
    root, _ = env
    live = pack_with_platforms(root)
    lock = live / "posted.json.lock"
    # a live PID and a fresh timestamp must not be broken
    lock.write_text(json.dumps({"pid": os.getpid(), "when": pp._now().isoformat(timespec="seconds")}))
    monkeypatch.setattr(pp, "LOCK_WAIT_SECONDS", 0.2)
    with pytest.raises(pp.PostRecordError, match="POSTED_LOCK_BUSY"):
        pp.record_pack_post(live, "a", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00")
    stale_when = (pp._now() - __import__("datetime").timedelta(minutes=11)).isoformat(timespec="seconds")
    lock.write_text(json.dumps({"pid": os.getpid(), "when": stale_when}))
    pp.record_pack_post(live, "a", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00")
    assert (live / "posted.json").is_file() and not lock.exists()


def test_cli_records_and_shows(env, capsys):
    root, _ = env
    live = pack_with_platforms(root)
    assert pp.main(["--pack", str(live), "--item", "a", "--platform", "tiktok", "--url", "https://t.example/9",
                    "--posted-at", "2026-12-08T09:03:00-07:00"]) == 0
    assert pp.main(["--pack", str(live), "--show"]) == 0
    assert "https://t.example/9" in capsys.readouterr().out
    assert pp.main(["--pack", str(live), "--item", "a", "--platform", "x", "--url", "https://t.example/9",
                    "--posted-at", "2026-12-08T09:03:00-07:00"]) == 1


def test_posted_json_survives_a_rebuild_swap(env):
    root, make = env
    live = root / "daily-social" / DATE
    write_pack(live, DATE, held=1, tag="old")  # failing pack: the builder replaces it with a passing one
    manifest = json.loads((live / "manifest.json").read_text())
    manifest["items"][0]["platform"] = "tiktok"
    (live / "manifest.json").write_text(json.dumps(manifest))
    pp.record_pack_post(live, "a", "tiktok", "https://t.example/1", "2026-12-08T09:03:00-07:00")
    b = make()
    assert b.run(dates=[DATE]) == 0
    assert (live / "media" / "EN-still-src.png").read_bytes().startswith(b"png-v1")  # rebuilt
    assert pp.read_posted(live)["posts"][0]["url"] == "https://t.example/1"


def test_locked_manifest_post_fields_are_not_needed_for_the_hash(env):
    """A manifest that already carries posted_url is hashed as-is; recording a post does not need to edit it."""
    root, make = env
    b = make()
    live = pack_with_platforms(root)
    assert b.approve(DATE, "Social") == 0
    pp.record_pack_post(live, "a", "tiktok", "https://t.example/1", "2026-12-08T09:03:00-07:00")
    assert json.loads((live / "manifest.json").read_text())["items"][0]["posted_url"] == ""

def test_stale_lock_breaks_only_when_pid_dead_or_older_than_ten_minutes(env, monkeypatch):
    root, _ = env
    live = pack_with_platforms(root)
    lock = live / "posted.json.lock"
    monkeypatch.setattr(pp, "LOCK_WAIT_SECONDS", 0.2)
    pp.LOCK_BREAKS.clear()

    # live PID, fresh lock: do not break
    lock.write_text(json.dumps({"pid": os.getpid(), "when": pp._now().isoformat(timespec="seconds")}))
    with pytest.raises(pp.PostRecordError, match="POSTED_LOCK_BUSY"):
        pp.record_pack_post(live, "a", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00")
    assert lock.is_file() and not (live / "posted.json").exists()
    assert pp.LOCK_BREAKS == []

    # dead PID, fresh lock: break, log, then write
    pp.LOCK_BREAKS.clear()
    lock.write_text(json.dumps({"pid": 999999, "when": pp._now().isoformat(timespec="seconds")}))
    pp.record_pack_post(live, "a", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00")
    assert (live / "posted.json").is_file() and not lock.exists()
    assert pp.LOCK_BREAKS and pp.LOCK_BREAKS[-1]["reason"] == "DEAD_PID"

    # live PID, older than 10 minutes: break, log STALE
    pp.LOCK_BREAKS.clear()
    (live / "posted.json").unlink()
    stale_when = (pp._now() - __import__("datetime").timedelta(minutes=11)).isoformat(timespec="seconds")
    lock.write_text(json.dumps({"pid": os.getpid(), "when": stale_when}))
    pp.record_pack_post(live, "a", "tiktok", "https://t.example/2", "2026-12-08T09:10:00-07:00")
    assert json.loads((live / "posted.json").read_text())["posts"][0]["url"] == "https://t.example/2"
    assert not lock.exists()
    assert pp.LOCK_BREAKS and pp.LOCK_BREAKS[-1]["reason"] == "STALE"
    # the lock we wrote records pid + timestamp
    # grab it mid-write via a hook: record_pack_post holds the lock only during the write, so inspect format via _parse_lock on a fixture
    sample = live / "posted.json.lock.sample"
    sample.write_text(json.dumps({"pid": 1, "when": "2026-12-08T09:00:00-07:00"}))
    parsed = pp._parse_lock(sample)
    assert parsed["pid"] == 1 and parsed["when"].startswith("2026-12-08")


def test_break_stale_lock_does_not_delete_a_newer_holder(tmp_path):
    lock = tmp_path / "posted.json.lock"
    fresh = {"pid": os.getpid(), "when": pp._now().isoformat(timespec="seconds")}
    lock.write_text(json.dumps(fresh), encoding="utf-8")
    observed = {"pid": 999999, "when": "2000-01-01T00:00:00"}
    assert pp._break_stale_lock(lock, observed, "STALE") is False
    assert json.loads(lock.read_text(encoding="utf-8")) == fresh
    assert list(tmp_path.glob("posted.json.lock.breaking-*")) == []


def test_concurrent_record_pack_post_no_lost_updates(tmp_path):
    """Many parallel writers; every record is kept and no lost updates."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    live = tmp_path / "daily-social" / DATE
    live.mkdir(parents=True)
    items = []
    for i in range(24):
        items.append({"id": f"item-{i}", "platform": "tiktok", "status": "ready", "media": []})
    (live / "manifest.json").write_text(json.dumps({"status": "ready", "items": items}), encoding="utf-8")

    def write_one(i: int) -> str:
        pp.record_pack_post(
            live, f"item-{i}", "tiktok", f"https://t.example/{i}",
            f"2026-12-08T09:{i:02d}:00-07:00",
        )
        return f"item-{i}"

    # Several rounds so a waiter can overlap a lock holder.
    for _round in range(8):
        if (live / "posted.json").exists():
            (live / "posted.json").unlink()
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(write_one, i) for i in range(24)]
            done = [f.result() for f in as_completed(futs)]
        expected = [f"item-{i}" for i in range(24)]
        assert sorted(done, key=lambda s: int(s.split("-")[1])) == expected
        posts = pp.read_posted(live)["posts"]
        got = sorted((p["item"] for p in posts), key=lambda s: int(s.split("-")[1]))
        assert got == expected, got
        assert len(posts) == 24
        for p in posts:
            i = int(p["item"].split("-")[1])
            assert p["url"] == f"https://t.example/{i}"
        assert not (live / "posted.json.lock").exists()

    # Concurrent replacements of one key keep a history of every previous URL.
    def rewrite(n: int) -> None:
        pp.record_pack_post(live, "item-0", "tiktok", f"https://t.example/update-{n}", "2026-12-08T10:00:00-07:00")

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(rewrite, n) for n in range(16)]
        for f in as_completed(futs):
            f.result()
    posts = pp.read_posted(live)["posts"]
    a = next(p for p in posts if p["item"] == "item-0")
    # 1 current + history of the previous writes (initial plus 15 overwritten)
    seen = {a["url"], *{h.get("url") for h in (a.get("history") or [])}}
    assert len(seen) == 17  # original https://t.example/0 plus 16 updates
    assert len(posts) == 24

