"""--with-media preflight back-off reports the actual reason (stubs only, no GPU)."""

from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_weekday_cadence_media import BANK_SNIPPET, FakeLease, _records  # noqa: E402
from tools.weekday_cadence import timezone_for  # noqa: E402
from tools.weekday_cadence_captions import parse_copy_bank  # noqa: E402
from tools.weekday_cadence_config import HOLD_GRAY_LOOK_UNDECIDED, WeekdayCadenceConfig  # noqa: E402
from tools.weekday_cadence_media import (  # noqa: E402
    default_port_owner,
    gpu_preflight,
    redact_command_snippet,
)
from tools.weekday_cadence_runner import run_cadence  # noqa: E402

NETSTAT = """
  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1020
  TCP    127.0.0.1:8188         0.0.0.0:0              LISTENING       5150
  TCP    127.0.0.1:81880        0.0.0.0:0              LISTENING       9999
"""
ROWS = [{"pid": 5150, "name": "python.exe", "command": "python main.py"}]


def test_port_owner_parses_netstat_and_names_the_process():
    assert default_port_owner(8188, netstat_text=NETSTAT, lister=lambda: ROWS) == {
        "pid": "5150",
        "name": "python.exe",
    }
    assert default_port_owner(8765, netstat_text=NETSTAT, lister=lambda: ROWS) is None


def test_port_in_use_reason_has_pid_and_image_name():
    ok, reason = gpu_preflight(
        port=8188,
        port_free=lambda _p: False,
        port_owner=lambda _p: {"pid": 5150, "name": "python.exe"},
        processes=[],
    )
    assert not ok
    assert reason == "GPU_PREFLIGHT:PORT_8188_IN_USE:pid=5150:python.exe"
    ok, reason = gpu_preflight(port=8188, port_free=lambda _p: False, processes=[])
    assert reason == "GPU_PREFLIGHT:PORT_8188_IN_USE:pid=unknown:unknown"


def test_research_reason_has_pid_and_redacted_cmdline_snippet():
    secret = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    cmd = (
        f"python C:\\research\\wan_smoke.py --api-key {secret} --token=abc123 "
        f"COMFY_PASSWORD=hunter2 ComfyUI " + "x" * 200
    )
    ok, reason = gpu_preflight(
        port=8188,
        port_free=lambda _p: True,
        processes=[{"pid": 777, "name": "python.exe", "command": cmd}],
    )
    assert not ok
    assert reason.startswith("GPU_PREFLIGHT:RESEARCH_PROCESS_RUNNING:pid=777:python ")
    for leaked in (secret, "abc123", "hunter2"):
        assert leaked not in reason
    assert "<redacted>" in reason
    assert len(reason) < 200
    ok, reason = gpu_preflight(
        port=8188,
        port_free=lambda _p: True,
        processes=[
            {"pid": 1, "name": "ffmpeg.exe", "command": ""},
            {"pid": 2, "name": "ffmpeg.exe", "command": "ffmpeg -i a"},
        ],
    )
    assert reason == "GPU_PREFLIGHT:RESEARCH_PROCESS_RUNNING:pid=1:ffmpeg.exe:+1_more"


def test_redact_command_snippet_is_single_line_and_bounded():
    out = redact_command_snippet("a\nb\t c --password  p4ss Bearer abcdef")
    assert "\n" not in out and "p4ss" not in out and "abcdef" not in out


TZ = timezone_for("America/Phoenix")
RECORDS = _records(
    ("EN", 140, {"patreonExists": True}),
    ("SF", 126, {"patreonExists": True}),
    ("HA", 99, {"patreonExists": True}),
    ("HP", 148, {"patreonExists": True}),
)
CFG = WeekdayCadenceConfig(chapter_pick="newest_live", novels=("EN", "HP", "HA", "SF"))


def _run(tmp_path, **kwargs):
    return run_cadence(
        target=date(2026, 11, 23),
        stage="pack",
        dry_run=False,
        config=CFG,
        out_root=tmp_path / "out",
        records=RECORDS,
        now=datetime(2026, 11, 22, 16, 0, tzinfo=TZ),
        copy_bank=parse_copy_bank(BANK_SNIPPET),
        with_media=True,
        gpu_lease=FakeLease(),
        bible_preflight=lambda: None,
        generate_still=lambda *a, **k: pytest.fail("must not generate"),
        produce_clip=lambda *a, **k: pytest.fail("must not clip"),
        **kwargs,
    )


def _media_items(result):
    return [i for i in result["items"] if i["platform"] != "x"]


def test_port_busy_holds_every_item_with_pid_name_log_and_summary(tmp_path, capsys):
    result = _run(
        tmp_path,
        media_port_free=lambda _p: False,
        media_processes=[],
        media_port_owner=lambda _p: {"pid": 5150, "name": "python.exe"},
    )
    want = "GPU_PREFLIGHT:PORT_8188_IN_USE:pid=5150:python.exe"
    items = _media_items(result)
    assert items and all(i["status"] == "held" and i["hold_reason"] == want for i in items)
    assert result["mediaPreflight"]["ok"] is False
    assert result["mediaPreflight"]["reason"] == want
    assert {r["id"] for r in result["mediaPreflight"]["heldItems"]} == {i["id"] for i in items}
    out = capsys.readouterr().out
    assert f"MEDIA_PREFLIGHT_BACKOFF ok=False held={len(items)} reason={want}" in out
    log = (Path(result["_dayDir"]) / "media" / "media-preflight.log").read_text(encoding="utf-8")
    assert want in log and "HELD EN-facebook" in log


def test_research_process_reason_reaches_items(tmp_path):
    result = _run(
        tmp_path,
        media_port_free=lambda _p: True,
        media_processes=[
            {"pid": 4242, "name": "python.exe", "command": "python research.py --token zzz ComfyUI"}
        ],
    )
    for item in _media_items(result):
        assert item["hold_reason"].startswith("GPU_PREFLIGHT:RESEARCH_PROCESS_RUNNING:pid=4242:")
        assert "zzz" not in item["hold_reason"]


def test_comfy_not_ready_reason_reaches_items(tmp_path):
    result = _run(
        tmp_path,
        media_port_free=lambda _p: True,
        media_processes=[],
        ensure_comfy=lambda: SimpleNamespace(ok=False, reason="COMFY_START_FAILED:rc=1"),
    )
    for item in _media_items(result):
        assert item["hold_reason"] == "GPU_PREFLIGHT:COMFY_NOT_READY:COMFY_START_FAILED:rc=1"


def test_no_media_item_is_left_with_a_bare_generic_hold(tmp_path):
    # Generation silently yields nothing for TikTok and no block was recorded.
    def generate(novel, chapter, size=(1024, 1024)):
        if tuple(size) == (1024, 1024):
            path = tmp_path / f"{novel}.png"
            path.write_bytes(b"png")
            return path
        return None

    result = run_cadence(
        target=date(2026, 11, 23),
        stage="pack",
        dry_run=False,
        config=CFG,
        out_root=tmp_path / "out2",
        records=RECORDS,
        now=datetime(2026, 11, 22, 16, 0, tzinfo=TZ),
        copy_bank=parse_copy_bank(BANK_SNIPPET),
        with_media=True,
        gpu_lease=FakeLease(),
        bible_preflight=lambda: None,
        generate_still=generate,
        produce_clip=lambda *a, **k: None,
        media_port_free=lambda _p: True,
        media_processes=[],
    )
    for item in _media_items(result):
        if item["status"] == "held":
            assert item["hold_reason"] not in (
                "MEDIA_REQUIRED_MISSING",
                "VIDEO_REQUIRED_MISSING:SOURCE_STILL_MISSING",
            ), item
            assert item["hold_reason"].strip()
    tiktok = [i for i in _media_items(result) if i["platform"] == "tiktok"]
    assert tiktok and all("TIKTOK_STILL_NOT_PRODUCED" in i["hold_reason"] for i in tiktok)


def test_gray_hold_is_not_overwritten_by_preflight_reason(tmp_path):
    # Intentional: legacy Gray-hold mode (switch off) so the hold reason is still asserted.
    cfg = WeekdayCadenceConfig(
        chapter_pick="bank_day", novels=("SF",), bank_day_start=date(2026, 11, 23), social_approves_identity=False
    )
    bank_path = Path("daily-social/copy-bank/weekday-bank-v1.md")
    from tools.weekday_cadence_captions import load_copy_bank

    result = run_cadence(
        target=date(2026, 11, 24),
        stage="pack",
        dry_run=False,
        config=cfg,
        out_root=tmp_path / "out3",
        records=_records(("SF", 117, {"patreonExists": True}), ("SF", 124, {"patreonExists": True})),
        now=datetime(2026, 11, 23, 16, 0, tzinfo=TZ),
        copy_bank=load_copy_bank(bank_path),
        with_media=True,
        gpu_lease=FakeLease(),
        bible_preflight=lambda: None,
        generate_still=lambda *a, **k: None,
        produce_clip=lambda *a, **k: None,
        media_port_free=lambda _p: False,
        media_processes=[],
        media_port_owner=lambda _p: {"pid": 1, "name": "x.exe"},
    )
    gray = [i for i in result["items"] if i.get("hold_reason") == HOLD_GRAY_LOOK_UNDECIDED]
    assert gray, "Gray-hand items must keep GRAY_LOOK_UNDECIDED"
