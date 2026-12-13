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
REJECT_NOTE = ("IDENTITY_REVIEW_NOTE:V2:main_posts:generate_promo_image_v2:decision=REJECT_REVIEW:"
               "reasons=liang:HUMAN_REVIEW_OBSERVATIONS_ABSENT")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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


def write_clip(path: Path, seconds: float = 3.1, size=(320, 240), tag: str | None = None) -> Path:
    ff, _ = ffmpeg_bins()
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = size
    subprocess.run([
        ff, "-y", "-f", "lavfi", "-i", f"testsrc=size={w}x{h}:rate=24:duration={seconds}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
        "-metadata", f"title={tag or path.name}", str(path),
    ], check=True, capture_output=True)
    return path


def write_wan_records(media: Path, novel: str, clip: Path, chapter, *, backend="wan_22") -> None:
    sha = hashlib.sha256(clip.read_bytes()).hexdigest()
    raw = hashlib.sha256(b"raw-" + novel.encode()).hexdigest()
    job_id = f"job-{novel}"
    store = media / "wan_22"
    (store / "media_records").mkdir(parents=True, exist_ok=True)
    (store / "i2v_jobs").mkdir(parents=True, exist_ok=True)
    (store / "media_records" / f"{novel}.json").write_text(json.dumps({
        "asset_kind": "presented_mp4", "asset_sha256": sha, "presented_video_sha256": sha,
        "outcome": "SOCIAL_READY", "state": "READY", "i2v_job_id": job_id, "raw_video_sha256": raw,
        "workflow_id": f"cadence-{novel}-{chapter}|{backend}|73x24|min3",
    }), encoding="utf-8")
    (store / "i2v_jobs" / f"{novel}.json").write_text(json.dumps({
        "backend_id": backend, "state": "READY", "video_job_id": job_id, "result_video_sha256": raw,
        "result": {"backend_id": backend, "video_job_id": job_id, "video_sha256": raw, "frame_count": 73, "fps": 24},
    }), encoding="utf-8")


def write_reel_pack(pack: Path, date="2026-12-07", *, held=False, drop_clip=None,
                    short_clip=None, svd_novel=None, identity_note=SKIP_NOTE,
                    approve=False, chapters=None, no_wan_record=None, svd_backend=None,
                    drop_item=None, drop_still_prov=None, reject_tiktok=None) -> Path:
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
            clip = write_clip(media / f"{novel}-tiktok.mp4", seconds)
            if no_wan_record != novel:
                write_wan_records(media, novel, clip, ch,
                                  backend="svd_xt_1_1" if svd_backend == novel else "wan_22")
        if drop_still_prov == novel:
            (media / f"{novel}-still.png.v2provenance.json").unlink()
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
        if drop_item != novel:
            items.append({
                "id": f"{novel}-tiktok", "novel": novel, "platform": "tiktok", "status": status,
                "source_chapter": ch, "hold_reason": "GPU_X" if held else "",
                "media": [f"media/{novel}-tiktok.mp4"],
                "identity_review_note": REJECT_NOTE if reject_tiktok == novel else identity_note,
            })
    held_n = 4 if held else 0
    manifest = {
        "status": "ready" if not held else "partial",
        "targetDate": date,
        "sourceCommit": "c0ffee",
        "summary": {"expected": len(items), "ready": len(items) - held_n, "held": held_n,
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
    # TikTok items are complete, but a facebook still fails validation and nobody approved the pack.
    pack = write_reel_pack(tmp_path / "2026-12-07", drop_still_prov="EN")
    with pytest.raises(reel.ReelError, match="PACK_NOT_APPROVED_OR_VALIDATED") as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert not isinstance(info.value, reel.ReelIncomplete)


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
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert info.value.missing_novels == ["HA"]
    assert "CLIP_MISSING" in info.value.problems["HA"]
    assert str(info.value).startswith("REEL_INCOMPLETE:missing=HA")


def test_collect_refuses_short_clip(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", short_clip="SF", approve=True)
    ff, fp = ffmpeg_bins()
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, ffprobe=fp)
    assert info.value.missing_novels == ["SF"]
    assert any(r.startswith("CLIP_TOO_SHORT:") for r in info.value.problems["SF"])


def test_collect_refuses_held_tiktok(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", held=True, approve=True)
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert info.value.missing_novels == list(NOVELS)
    assert all("TIKTOK_NOT_READY:held" in r for r in info.value.problems.values())


def test_collect_refuses_svd_clip(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", svd_novel="EN")
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert info.value.missing_novels == ["EN"]
    assert "NOT_WAN:SVD_SIDECAR" in info.value.problems["EN"]


def test_collect_refuses_clip_without_wan_provenance(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", no_wan_record="HP", approve=True)
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert info.value.missing_novels == ["HP"]
    assert info.value.problems["HP"] == ["WAN_PROVENANCE_MISSING"]


def test_collect_refuses_svd_backend_in_provenance(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", svd_backend="SF")
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert info.value.missing_novels == ["SF"]
    problems = info.value.problems["SF"]
    assert any(r.startswith("NOT_WAN:workflow=") for r in problems)
    assert "NOT_WAN:backend=svd_xt_1_1" in problems


def test_collect_refuses_swapped_clip_whose_sha_has_no_record(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", approve=True)
    write_clip(pack / "media" / "HA-tiktok.mp4", 3.3, tag="swapped")  # bytes differ from the recorded presented clip
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.3)
    assert info.value.problems == {"HA": ["WAN_PROVENANCE_MISSING"]}


def test_collect_refuses_missing_tiktok_item(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", drop_item="HA")
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert info.value.problems == {"HA": ["TIKTOK_ITEM_MISSING"]}


def test_collect_refuses_record_that_belongs_to_another_novel(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", approve=True)
    media = pack / "media"
    shutil.copy(media / "EN-tiktok.mp4", media / "HA-tiktok.mp4")  # EN's Wan clip placed under HA
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert list(info.value.problems) == ["HA"]
    assert info.value.problems["HA"][0].startswith("WAN_RECORD_OTHER_NOVEL:")


def test_collect_refuses_order_that_omits_a_novel(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07")
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, ["EN", "HP"], probe=lambda p: 3.1)
    assert info.value.missing_novels == ["HA", "SF"]
    assert all(r == ["NOT_IN_REEL_ORDER"] for r in info.value.problems.values())


def test_incomplete_names_every_failing_novel(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", drop_clip="HP", no_wan_record="SF", approve=True)
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert info.value.missing_novels == ["HP", "SF"]
    assert str(info.value).startswith("REEL_INCOMPLETE:missing=HP,SF:")


def test_cli_incomplete_exits_nonzero_and_writes_nothing(tmp_path, capsys):
    pack = write_reel_pack(tmp_path / "2026-12-07", drop_clip="HP", no_wan_record="SF", approve=True)
    out = tmp_path / "scratch" / "reel.mp4"
    work = tmp_path / "scratch" / "work"
    before = sorted(str(p.relative_to(pack)) for p in pack.rglob("*"))
    code = reel.main(["--pack", str(pack), "--out", str(out), "--work", str(work), "--novels", "EN,HP,HA,SF"])
    assert code == reel.EXIT_INCOMPLETE and code != 0
    assert not out.exists() and not work.exists() and not (tmp_path / "scratch").exists()
    assert sorted(str(p.relative_to(pack)) for p in pack.rglob("*")) == before
    captured = capsys.readouterr()
    assert "REEL_INCOMPLETE: missing novels HP,SF" in captured.err
    report = json.loads(captured.out)
    assert report["flag"] == "REEL_INCOMPLETE" and report["missing_novels"] == ["HP", "SF"]
    assert report["output_written"] is False


def test_build_reel_incomplete_writes_nothing(tmp_path):
    ff, fp = ffmpeg_bins()
    pack = write_reel_pack(tmp_path / "2026-12-07", held=True, approve=True)
    out = tmp_path / "scratch" / "reel.mp4"
    work = tmp_path / "scratch" / "work"
    with pytest.raises(reel.ReelIncomplete):
        reel.build_reel(pack, out, work, novels=NOVELS, ffmpeg=ff, ffprobe=fp)
    assert not (tmp_path / "scratch").exists()


def test_label_y_is_1500_on_1920_and_proportional():
    assert reel.label_y(1920) == 1500
    assert reel.label_y(1280) == 1000
    assert reel.label_y(960) == 750
    assert reel.label_y(3840) == 3000


@pytest.mark.parametrize("width,height", [(1080, 1920), (720, 1280)])
def test_label_png_text_sits_at_label_y_and_bottom_is_clear(tmp_path, width, height):
    out = reel.write_label_png(tmp_path / "label.png", "Eternal Nexus  ·  Ch. 127", width=width, height=height)
    img = Image.open(out).convert("RGBA")
    assert img.size == (width, height)
    px = img.load()
    gold = [y for y in range(height) for x in range(0, width, 3)
            if px[x, y][3] == 255 and px[x, y][0] > 200 and px[x, y][1] > 180]
    assert gold, "label text not drawn"
    y0 = reel.label_y(height)
    scale = height / 1920
    assert y0 - 6 * scale <= min(gold) <= y0 + 30 * scale
    assert max(gold) <= y0 + 90 * scale
    # Bottom overlay zone (captions / buttons) is fully transparent.
    assert all(px[x, height - 1][3] == 0 for x in range(0, width, 7))
    assert all(px[x, int(height * 0.95)][3] == 0 for x in range(0, width, 7))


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
    # source items and SHAs are recorded so a later check_reel_postable can re-verify them
    sources = result["sources"]
    assert [s["item_id"] for s in sources] == ["EN-tiktok", "HP-tiktok", "HA-tiktok", "SF-tiktok"]
    assert all(s["date"] == "2026-12-07" and len(s["sha256"]) == 64 and s["pack"] == str(pack) for s in sources)
    stored = json.loads((work / "reel-result.json").read_text())
    assert stored["sources"] == sources
    assert stored["reel_sha256"] == sha(out)
    # This fixture pack has no APPROVED.json: the approval gate (postable_items) must keep the
    # reel unpostable even though validate_pack passes. The approved path is covered in
    # tests/test_reel_item_gates.py.
    assert reel.check_reel_postable(tmp_path / "scratch")["postable"] is False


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

def test_approved_pack_with_unreviewed_tiktok_clip_is_incomplete(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-09", reject_tiktok="HP", approve=True)
    with pytest.raises(reel.ReelIncomplete) as info:
        reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)
    assert list(info.value.problems) == ["HP"]
    assert any(r.startswith("VALIDATION:IDENTITY_") and "HP-tiktok" in r for r in info.value.problems["HP"])

def test_reel_length_floor_is_sixty_seconds():
    assert reel.MIN_SECONDS == 60.0
    assert reel.MAX_SECONDS == 90.0
    from tools.media_validity import MIN_SOCIAL_VIDEO_SECONDS
    assert reel.CLIP_MIN_SECONDS == MIN_SOCIAL_VIDEO_SECONDS
    assert reel.MIN_SECONDS != reel.CLIP_MIN_SECONDS
