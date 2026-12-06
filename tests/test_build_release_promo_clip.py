from __future__ import annotations

import json
from pathlib import Path

from tools.build_release_promo_clip import (
    OUTPUT_NAME,
    build_release_promo_clip,
    inspect_folder,
    pick_source_still,
    source_still_kohya_ok,
)
from tools.daily_pack_build import KOHYA_LORA_SHAS
from tools.media_validity import MIN_SOCIAL_VIDEO_SECONDS
from tools.wan_clip_profile import HOLD_INTENT_MISSING
from tools.chapter_video_wiring import ChapterClipResult, ChapterVideoConfig, MEDIA_HOLD, SOCIAL_READY

KOHYA = next(iter(KOHYA_LORA_SHAS))


def _png(path: Path) -> Path:
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 8), "purple").save(path)
    return path


def _sha(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _kohya_sidecar(still: Path, *, intent: str = "RELEASE", role: str = "release still", character_id: str = "n/a") -> None:
    sha = _sha(still)
    payload = {
        "lora_sha256": KOHYA,
        "output_sha256": sha,
        "execution_status": "success",
        "source_character_intent": intent,
        "CHARACTER_ID": character_id,
        "asset_role": role,
    }
    (still.with_name(still.name + ".v2provenance.json")).write_text(json.dumps(payload), encoding="utf-8")


def _clip(path: Path, **kw) -> ChapterClipResult:
    path.write_bytes(b"fake-wan-clip" + b"\x00" * 64)
    sha = _sha(path)
    base = dict(
        outcome=SOCIAL_READY,
        asset_path=str(path),
        asset_sha256=sha,
        backend_used="wan_22",
        fallback_used=False,
        duration_seconds=73 / 24,
        width=720,
        height=1280,
        frame_count=73,
        source_image_path=kw.pop("source_image_path", ""),
        source_image_sha256=kw.pop("source_image_sha256", sha),
        workflow_id=kw.pop("workflow_id", "w"),
        wiring_version="test",
    )
    base.update(kw)
    return ChapterClipResult(**base)


def test_shared_floor_and_default_config_are_73_at_24_and_2_9():
    cfg = ChapterVideoConfig.from_env({})
    assert cfg.frames == 73 and cfg.fps == 24
    assert cfg.min_seconds == MIN_SOCIAL_VIDEO_SECONDS == 2.9
    assert 73 / 24 >= MIN_SOCIAL_VIDEO_SECONDS


def test_missing_still_fails_closed_and_retires_slideshow(tmp_path: Path):
    folder = tmp_path / "release-sf-127"
    folder.mkdir()
    leftover = folder / OUTPUT_NAME
    leftover.write_bytes(b"old slideshow")
    result = build_release_promo_clip(folder, produce_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no produce")))
    assert result["media_hold"] is True and result["created"] is False
    assert "SOURCE_STILL_MISSING" in result["message"]
    assert not leftover.exists()
    assert (folder / "promo-video.slideshow-legacy.mp4").is_file()
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    assert meta["mediaHold"]["reason"].endswith("SOURCE_STILL_MISSING")


def test_kohya_sidecar_required_and_sha_must_match(tmp_path: Path):
    folder = tmp_path / "pack"
    still = _png(folder / "SF_127_release.png")
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("must not produce without kohya pin")

    result = build_release_promo_clip(folder, produce_fn=boom, skip_comfy_guard=True)
    assert result["media_hold"] and "KOHYA_SIDECAR_MISSING" in result["message"] and called["n"] == 0

    _kohya_sidecar(still)
    (still.with_name(still.name + ".v2provenance.json")).write_text(json.dumps({
        "lora_sha256": KOHYA,
        "output_sha256": "0" * 64,
        "execution_status": "success",
        "asset_role": "release still",
        "source_character_intent": "RELEASE",
    }), encoding="utf-8")
    result = build_release_promo_clip(folder, produce_fn=boom, skip_comfy_guard=True)
    assert "KOHYA_OUTPUT_SHA_MISMATCH" in result["message"] and called["n"] == 0

    ok, why = source_still_kohya_ok(still)
    assert ok is False and "MISMATCH" in why


def test_intent_missing_holds_before_produce(tmp_path: Path):
    folder = tmp_path / "pack"
    still = _png(folder / "SF_127_release.png")
    sha = _sha(still)
    (still.with_name(still.name + ".v2provenance.json")).write_text(json.dumps({
        "lora_sha256": KOHYA,
        "output_sha256": sha,
        "execution_status": "success",
    }), encoding="utf-8")
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("must not produce on INTENT_MISSING")

    result = build_release_promo_clip(folder, produce_fn=boom, skip_comfy_guard=True)
    assert result["media_hold"] is True and result["message"] == HOLD_INTENT_MISSING
    assert called["n"] == 0
    assert not (folder / OUTPUT_NAME).exists()


def test_release_intent_produces_wan_clip_and_writes_metadata(tmp_path: Path):
    folder = tmp_path / "release-sf-127"
    still = _png(folder / "SF_127_release.png")
    _kohya_sidecar(still, intent="RELEASE", role="release still")
    captured = {}

    def produce(source, **kw):
        captured["source"] = Path(source)
        captured["kw"] = kw
        out = tmp_path / "produced.mp4"
        return _clip(out, source_image_path=str(source), source_image_sha256=_sha(source))

    result = build_release_promo_clip(folder, produce_fn=produce, skip_comfy_guard=True, store_root=tmp_path / "store")
    assert result["created"] is True and result["media_hold"] is False
    assert result["backend"] == "wan_22" and result["frame_count"] == 73
    assert (folder / OUTPUT_NAME).is_file()
    assert captured["source"] == still.resolve()
    assert captured["kw"]["source_character_intent"] == "RELEASE"
    assert captured["kw"]["asset_role"] == "release still"
    assert captured["kw"]["skip_comfy_guard"] is True
    assert captured["kw"]["cfg"].frames == 73
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    assert meta["motion_clip"]["kind"] == "release_promo"
    assert meta["motion_clip"]["backend"] == "wan_22"
    assert "mediaHold" not in meta


def test_banked_still_outside_folder_is_not_used(tmp_path: Path):
    folder = tmp_path / "pack"
    folder.mkdir()
    bank = _png(tmp_path / "bank" / "SF_127_release.png")
    _kohya_sidecar(bank, intent="RELEASE")
    (folder / "metadata.json").write_text(json.dumps({"image": str(bank), "abbr": "SF", "chapter": 127}), encoding="utf-8")
    assert pick_source_still(folder) is None
    result = build_release_promo_clip(folder, produce_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no")))
    assert "SOURCE_STILL_MISSING" in result["message"]


def test_inspect_dry_run_does_not_need_comfy(tmp_path: Path):
    folder = tmp_path / "release-sf-127"
    still = _png(folder / "SF_127_release.png")
    _kohya_sidecar(still, intent="RELEASE", role="chapter release")
    report = inspect_folder(folder)
    assert report["ready"] is True
    assert report["frames"] == 73 and report["min_seconds"] == 2.9
    assert report["intent"] == "RELEASE"


def test_explicit_still_outside_pack_holds(tmp_path: Path):
    folder = tmp_path / "pack"
    folder.mkdir()
    inside = _png(folder / "SF_127_release.png")
    _kohya_sidecar(inside, intent="RELEASE", role="release still")
    outside = _png(tmp_path / "bank" / "other.png")
    _kohya_sidecar(outside, intent="RELEASE", role="release still")
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("must not produce an outside still")

    result = build_release_promo_clip(folder, still=outside, produce_fn=boom, skip_comfy_guard=True)
    assert result["media_hold"] is True and called["n"] == 0
    assert "SOURCE_STILL_OUTSIDE_PACK" in result["message"]
    assert not (folder / OUTPUT_NAME).exists()
    report = inspect_folder(folder, still=outside)
    assert report["ready"] is False and report["reason"] == "SOURCE_STILL_OUTSIDE_PACK"


def test_empty_asset_path_fails_closed_to_hold(tmp_path: Path):
    folder = tmp_path / "pack"
    still = _png(folder / "SF_127_release.png")
    _kohya_sidecar(still, intent="RELEASE", role="release still")

    def produce(source, **kw):
        clip = _clip(tmp_path / "produced.mp4", source_image_path=str(source), source_image_sha256=_sha(source))
        clip.asset_path = ""
        return clip

    leftover = folder / OUTPUT_NAME
    leftover.write_bytes(b"old slideshow")
    result = build_release_promo_clip(folder, produce_fn=produce, skip_comfy_guard=True, store_root=tmp_path / "store")
    assert result["media_hold"] is True and result["created"] is False
    assert "CLIP_ASSET_PATH_MISSING" in result["message"]
    assert not leftover.exists()
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    assert meta["mediaHold"]["reason"].endswith("CLIP_ASSET_PATH_MISSING")
