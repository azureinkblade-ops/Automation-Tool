"""Tests for tools/build_rotating_reel.py (CPU/ffmpeg only; no GPU, no ComfyUI)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from tools import build_rotating_reel as reel
from tools.daily_pack_build import APPROVED_NAME

KOHYA = "D5D22D74E4D1669198C148BA36AA69D98BD231E36D6414578DF9310969FE85FF"
NOVELS = ("EN", "HP", "HA", "SF")
SKIP_NOTE = "IDENTITY_CHECK_SKIPPED:NOT_GOVERNED_DEPICTION"


def ffmpeg_bins():
    ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ff or not fp:
        pytest.skip("ffmpeg/ffprobe not on PATH")
    return ff, fp


def write_still(path: Path, color=(40, 80, 120), size=(256, 256)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    pix = img.load()
    w, h = size
    for y in range(h):
        for x in range(w):
            pix[x, y] = (
                (color[0] + x * 3) % 256,
                (color[1] + y * 2) % 256,
                (color[2] + (x + y)) % 256,
            )
    img.save(path)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    (path.parent / (path.name + ".v2provenance.json")).write_text(json.dumps({
        "lora_sha256": KOHYA, "output_sha256": sha, "execution_status": "success",
    }), encoding="utf-8")
    return path


def write_clip(path: Path, seconds: float = 3.1, size=(320, 240)) -> Path:
    ff, _ = ffmpeg_bins()
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = size
    subprocess.run([
        ff, "-y", "-f", "lavfi", "-i", f"testsrc=size={w}x{h}:rate=24:duration={seconds}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(path),
    ], check=True, capture_output=True)
    return path


def write_reel_pack(pack: Path, date="2026-12-07", *, held=False, drop_clip=None,
                    short_clip=None, svd_novel=None, identity_note=SKIP_NOTE,
                    approve=False, chapters=None) -> Path:
    pack = Path(pack)
    media = pack / "media"
    media.mkdir(parents=True, exist_ok=True)
    chapters = chapters or {"EN": 127, "HP": 139, "HA": 84, "SF": 117}
    items = []
    colors = {"EN": (180, 40, 40), "HP": (40, 180, 40), "HA": (40, 40, 180), "SF": (180, 180, 40)}
    for novel in NOVELS:
        ch = chapters[novel]
        write_still(media / f"{novel}-still.png", colors[novel])
        write_still(media / f"{novel}-{ch}-tiktok.png", tuple(min(255, c + 30) for c in colors[novel]), (180, 320))
        seconds = 1.0 if short_clip == novel else 3.1
        if drop_clip != novel:
            write_clip(media / f"{novel}-tiktok.mp4", seconds)
        if svd_novel == novel:
            (media / f"{novel}-tiktok.mp4.provider.json").write_text(json.dumps({
                "backend_used": "svd_xt_1_1", "outcome": "MEDIA_HOLD",
            }), encoding="utf-8")
        status = "held" if held else "ready"
        items.append({
            "id": f"{novel}-facebook", "novel": novel, "platform": "facebook", "status": "ready",
            "source_chapter": ch, "hold_reason": "",
            "media": [f"media/{novel}-still.png"], "identity_review_note": identity_note,
        })
        items.append({
            "id": f"{novel}-tiktok", "novel": novel, "platform": "tiktok", "status": status,
            "source_chapter": ch, "hold_reason": "GPU_X" if held else "",
            "media": [f"media/{novel}-tiktok.mp4"], "identity_review_note": identity_note,
        })
    held_n = 4 if held else 0
    manifest = {
        "status": "ready" if not held else "partial",
        "targetDate": date,
        "sourceCommit": "c0ffee",
        "summary": {"expected": 8, "ready": 8 - held_n, "held": held_n,
                    "awaiting_approval": 0, "awaiting_david_post": 0},
        "items": items,
        "mediaPreflight": {"ok": True},
    }
    (pack / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if approve:
        rec = {"date": date, "by": "Social", "when": "2026-12-03T23:14:39-07:00",
               "manifestSha256": hashlib.sha256((pack / "manifest.json").read_bytes()).hexdigest()}
        (pack / APPROVED_NAME).write_text(json.dumps(rec), encoding="utf-8")
    return pack


def test_rotate_novels_starts_at_en_on_monday():
    assert reel.rotate_novels(dt.date(2026, 12, 7)) == ["EN", "HP", "HA", "SF"]
    assert reel.rotate_novels(dt.date(2026, 12, 8)) == ["HP", "HA", "SF", "EN"]
    assert reel.rotate_novels(dt.date(2026, 12, 10)) == ["SF", "EN", "HP", "HA"]
    # Four novels and five weekdays: Friday wraps to the Monday order.
    assert reel.rotate_novels(dt.date(2026, 12, 11)) == ["EN", "HP", "HA", "SF"]


def test_refuse_write_inside_pack(tmp_path):
    pack = tmp_path / "2026-12-07"
    pack.mkdir()
    with pytest.raises(reel.ReelError, match="refusing to write inside the pack"):
        reel.refuse_write_inside_pack(pack, pack / "reel.mp4", tmp_path / "work")
    with pytest.raises(reel.ReelError, match="refusing to write inside the pack"):
        reel.refuse_write_inside_pack(pack, tmp_path / "out.mp4", pack / "work")
    reel.refuse_write_inside_pack(pack, tmp_path / "out.mp4", tmp_path / "work")


def test_collect_refuses_unvalidated_and_unapproved_pack(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", held=True)
    with pytest.raises(reel.ReelError, match="PACK_NOT_APPROVED_OR_VALIDATED"):
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)


def test_collect_accepts_validated_unapproved_pack(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07")
    inputs = reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert [it["novel"] for it in inputs["items"]] == list(NOVELS)
    assert inputs["approval"] is None


def test_collect_accepts_approved_pack(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", approve=True)
    inputs = reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert inputs["approval"]["by"] == "Social"


def test_collect_refuses_missing_clip(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", drop_clip="HA", approve=True)
    with pytest.raises(reel.ReelError, match="MEDIA_MISSING:HA:tiktok.mp4"):
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)


def test_collect_refuses_short_clip(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", short_clip="SF", approve=True)
    ff, fp = ffmpeg_bins()
    with pytest.raises(reel.ReelError, match="CLIP_TOO_SHORT:SF"):
        reel.collect_reel_inputs(pack, NOVELS, ffprobe=fp)


def test_collect_refuses_held_tiktok(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", held=True, approve=True)
    with pytest.raises(reel.ReelError, match="TIKTOK_NOT_READY"):
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)


def test_collect_refuses_svd_clip(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", svd_novel="EN")
    with pytest.raises(reel.ReelError, match="SVD_CLIP_REFUSED:EN"):
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)


def test_cli_refuses_out_inside_pack(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07")
    code = reel.main(["--pack", str(pack), "--out", str(pack / "out.mp4"), "--work", str(tmp_path / "work")])
    assert code == reel.EXIT_FAILED


def test_check_reel_missing(tmp_path):
    report = reel.check_reel(tmp_path / "missing.mp4", check_freeze=False, count_frames=False)
    assert not report["ok"] and "REEL_MISSING" in report["reasons"]


def test_build_short_reel_and_length_check(tmp_path):
    ff, fp = ffmpeg_bins()
    pack = write_reel_pack(tmp_path / "2026-12-07")
    out = tmp_path / "scratch" / "reel.mp4"
    work = tmp_path / "scratch" / "work"
    result = reel.build_reel(
        pack, out, work,
        novels=NOVELS, card=0.4, kb=0.4, end_card=0.4, xfade=0.1,
        min_seconds=2.0, max_seconds=90.0, boomerang=False,
        ffmpeg=ff, ffprobe=fp, check_freeze=True,
    )
    assert result["ok"] and out.is_file()
    check = result["check"]
    assert check["ok"]
    assert check["width"] == 1080 and check["height"] == 1920
    assert check["r_frame_rate"] in {"30/1", "30"}
    assert check["video_codec"] == "h264"
    assert check["audio_codec"] == "aac"
    assert check["audio_rate"] == 48000
    assert check["audio_channels"] == 2
    assert 2.0 <= check["duration"] <= 90.0
    assert not check["freezes"]
    # default 60-90 window would reject this short fixture reel
    strict = reel.check_reel(out, ffmpeg=ff, ffprobe=fp, min_seconds=60, max_seconds=90, check_freeze=False)
    assert not strict["ok"] and any(r.startswith("TOO_SHORT") for r in strict["reasons"])


def test_main_check_on_short_reel(tmp_path):
    ff, fp = ffmpeg_bins()
    pack = write_reel_pack(tmp_path / "2026-12-08")  # Tuesday -> default rotate starts at HP if built via CLI without --novels
    out = tmp_path / "scratch" / "reel.mp4"
    work = tmp_path / "scratch" / "work"
    code = reel.main([
        "--pack", str(pack), "--out", str(out), "--work", str(work),
        "--card", "0.4", "--kb", "0.4", "--end-card", "0.4", "--xfade", "0.1",
        "--min-seconds", "2", "--max-seconds", "90", "--no-boomerang",
        "--ffmpeg", ff, "--ffprobe", fp, "--novels", "EN,HP,HA,SF",
    ])
    assert code == 0 and out.is_file()
    assert reel.main(["--check", str(out), "--min-seconds", "2", "--max-seconds", "90",
                      "--ffmpeg", ff, "--ffprobe", fp]) == 0