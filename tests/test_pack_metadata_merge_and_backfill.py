"""Hook metadata merge, chrome-adjacent helpers, and sidecar intent backfill dry-run."""
from __future__ import annotations

import json
from pathlib import Path

from tools.backfill_pack_clip_intent import (
    collect_locked_pack_clips,
    structured_intent_from_pack_item,
)
from tools.build_release_promo_clip import merge_pack_metadata_after_child
from tools.daily_pack_build import KOHYA_LORA_SHAS, sha256_file, validate_pack
from tools.rejected_clip_shas import SOCIAL_REVIEW_REJECTED_CLIPS
from tools.wan_clip_profile import INTENT_UNGOVERNED_PRESENT_OR_SCENE, PROFILE_PRESERVE_FRAME, PROFILE_STATIC_SCENE


def test_merge_keeps_child_motion_clip_video_and_duration():
    payload = {
        "abbr": "SF",
        "chapter": 127,
        "caption": "kept",
        "promo_clip": {"created": True},
    }
    disk = {
        "abbr": "SF",
        "chapter": 127,
        "caption": "kept",
        "motion_clip": {"asset_sha256": "aa" * 32, "profile": "static_scene"},
        "video": "C:/pack/promo-video.mp4",
        "duration": 3.04,
        "videoNeedsRebuild": False,
        "extra_child_field": 1,
    }
    merged = merge_pack_metadata_after_child(payload, disk)
    assert merged["motion_clip"]["asset_sha256"] == "aa" * 32
    assert merged["video"].endswith("promo-video.mp4")
    assert merged["duration"] == 3.04
    assert merged["videoNeedsRebuild"] is False
    assert merged["caption"] == "kept"
    assert merged["promo_clip"] == {"created": True}
    assert merged["extra_child_field"] == 1


def test_merge_hook_hold_does_not_wipe_child_fields():
    payload = {
        "title": "pack",
        "promo_clip": {"created": False, "media_hold": True},
        "promoClipHold": {"status": "MEDIA_HOLD", "reason": "INTENT_MISSING"},
    }
    disk = {"title": "pack", "motion_clip": {"backend": "wan_22"}, "video": "v.mp4", "duration": 3.0}
    merged = merge_pack_metadata_after_child(payload, disk)
    assert merged["motion_clip"]["backend"] == "wan_22"
    assert merged["promoClipHold"]["reason"] == "INTENT_MISSING"


def test_structured_intent_from_depiction_not_from_visual():
    item = {
        "id": "SF-tiktok",
        "depiction": "not_governed",
        "visual": "a woman walks up the stairs toward the camera",
        "caption": "Meet the heroine",
    }
    intent = structured_intent_from_pack_item(item)
    assert intent["source_character_intent"] == "not_governed"
    assert intent["canonical_intent"] == INTENT_UNGOVERNED_PRESENT_OR_SCENE
    assert intent["prompt_profile"] == PROFILE_PRESERVE_FRAME
    assert intent["static_scene_rerender_eligible"] is False
    assert intent["rerender_eligible"] is True
    assert "woman" not in json.dumps(intent).lower() or intent["source_character_intent"] == "not_governed"


def test_missing_structured_evidence_stays_intent_missing():
    intent = structured_intent_from_pack_item({"id": "SF-tiktok", "visual": "empty stairs", "caption": "hi"})
    assert intent["canonical_intent"] == "INTENT_MISSING"
    assert intent["static_scene_rerender_eligible"] is False
    assert intent["status"] == "INTENT_MISSING"


def test_collect_lists_social_review_seven_first(tmp_path: Path):
    # Build five tiny manifests; only tiktok items are collected.
    wanted = [(row["date"], row["novel"]) for row in SOCIAL_REVIEW_REJECTED_CLIPS]
    dates = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
    novels = ["EN", "HP", "HA", "SF"]
    for date in dates:
        pack = tmp_path / date
        (pack / "media").mkdir(parents=True)
        items = []
        for novel in novels:
            clip = pack / "media" / f"{novel}-tiktok.mp4"
            clip.write_bytes(f"{date}-{novel}-clip".encode())
            items.append({
                "id": f"{novel}-tiktok",
                "novel": novel,
                "platform": "tiktok",
                "status": "ready",
                "depiction": "not_governed",
                "media": [f"media/{novel}-tiktok.mp4"],
            })
        (pack / "manifest.json").write_text(json.dumps({"status": "ready", "items": items}), encoding="utf-8")
    rows = collect_locked_pack_clips(tmp_path)
    assert len(rows) == 20
    first7 = rows[:7]
    assert [(r["date"], r["novel"]) for r in first7] == wanted
    assert all(r["social_review_rejected"] for r in first7)
    assert all(not r["social_review_rejected"] for r in rows[7:])
    for row in first7:
        assert row["intent"]["prompt_profile"] == PROFILE_PRESERVE_FRAME
        assert row["static_scene_rerender_eligible"] is False
        assert row["rerender_eligible"] is True


def test_validate_pack_does_not_consult_video_job_cache(tmp_path: Path, monkeypatch):
    from tools import i2v_production_adapter as i2v

    def boom(*_a, **_k):
        raise AssertionError("video job cache must not be consulted during validate_pack")

    monkeypatch.setattr(i2v.VideoJobStore, "get_by_idempotency", boom)
    pack = tmp_path / "2026-12-07"
    (pack / "media").mkdir(parents=True)
    still = pack / "media" / "SF-tiktok.png"
    still.write_bytes(b"fake-still-bytes")
    sha = sha256_file(still)
    lora = next(iter(KOHYA_LORA_SHAS))
    (pack / "media" / "SF-tiktok.png.v2provenance.json").write_text(
        json.dumps({"lora_sha256": lora, "output_sha256": sha, "execution_status": "success"}),
        encoding="utf-8",
    )
    clip = pack / "media" / "SF-tiktok.mp4"
    clip.write_bytes(b"fake-clip-bytes")
    manifest = {
        "status": "ready",
        "summary": {"expected": 1, "ready": 1, "held": 0},
        "items": [{
            "id": "SF-tiktok",
            "novel": "SF",
            "platform": "tiktok",
            "status": "ready",
            "depiction": "not_governed",
            "media": ["media/SF-tiktok.png", "media/SF-tiktok.mp4"],
        }],
    }
    (pack / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    check = validate_pack(pack, probe_duration=lambda _p: 3.2, check_identity=False)
    assert check["ok"] is True, check.get("reasons")
    assert check["clips"] == 1 and check["stills"] == 1
