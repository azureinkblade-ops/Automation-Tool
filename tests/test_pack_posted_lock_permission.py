"""PermissionError on posted.json.lock create is contention, not a silent drop."""
import os
from pathlib import Path

import pytest

from tools import pack_posted as pp


DATE = "2026-12-08"


def _pack(tmp_path: Path) -> Path:
    live = tmp_path / "daily-social" / DATE
    live.mkdir(parents=True)
    (live / "manifest.json").write_text(
        '{"status":"ready","items":[{"id":"item-0","platform":"tiktok","status":"ready","media":[]}]}',
        encoding="utf-8",
    )
    return live


def test_permission_error_on_lock_create_retries_then_records(tmp_path, monkeypatch):
    live = _pack(tmp_path)
    opens = {"n": 0}
    real_open = os.open

    def flaky(path, flags, *a, **k):
        if Path(path).name == "posted.json.lock" and flags & os.O_EXCL:
            opens["n"] += 1
            if opens["n"] < 3:
                raise PermissionError(13, "Access is denied")
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", flaky)
    entry = pp.record_pack_post(
        live, "item-0", "tiktok", "https://t.example/0", "2026-12-08T09:00:00-07:00",
    )
    assert opens["n"] == 3
    assert entry["url"] == "https://t.example/0"
    posts = pp.read_posted(live)["posts"]
    assert len(posts) == 1 and posts[0]["item"] == "item-0"
    assert not (live / "posted.json.lock").exists()


def test_persistent_permission_error_raises_busy_and_writes_nothing(tmp_path, monkeypatch):
    live = _pack(tmp_path)
    monkeypatch.setattr(pp, "LOCK_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(pp.time, "sleep", lambda *_: None)

    def always_denied(path, flags, *a, **k):
        if Path(path).name == "posted.json.lock" and flags & os.O_EXCL:
            raise PermissionError(13, "Access is denied")
        raise AssertionError("unexpected open")

    monkeypatch.setattr(os, "open", always_denied)
    with pytest.raises(pp.PostRecordError, match="POSTED_LOCK_BUSY"):
        pp.record_pack_post(
            live, "item-0", "tiktok", "https://t.example/0", "2026-12-08T09:00:00-07:00",
        )
    assert not (live / "posted.json").exists()


def test_atomic_write_failure_is_a_clear_error_and_keeps_previous(tmp_path, monkeypatch):
    live = _pack(tmp_path)
    pp.record_pack_post(live, "item-0", "tiktok", "https://t.example/old", "2026-12-08T09:00:00-07:00")

    def boom(path, payload):
        raise OSError("disk full")

    monkeypatch.setattr(pp, "_atomic_write", boom)
    with pytest.raises(pp.PostRecordError, match="POSTED_WRITE_FAILED"):
        pp.record_pack_post(
            live, "item-0", "tiktok", "https://t.example/new", "2026-12-08T09:01:00-07:00",
        )
    posts = pp.read_posted(live)["posts"]
    assert len(posts) == 1 and posts[0]["url"] == "https://t.example/old"
