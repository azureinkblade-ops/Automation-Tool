"""Idempotency key includes profile + prompt hash; rejected SHAs and --force skip reuse."""
from __future__ import annotations

from pathlib import Path

import pytest

from tools.i2v_production_adapter import (
    BACKEND_ID_WAN_22,
    BACKEND_SETTINGS_VERSION,
    ImageToVideoAdapter,
    SourceImageRef,
    VideoJobStore,
    cached_prompt_fingerprint_matches,
    compute_video_idempotency_key,
    compute_video_idempotency_key_for_job,
    prompt_pair_sha256,
)
from tools.rejected_clip_shas import (
    REASON_SOCIAL_REVIEW_2026_12_06,
    REJECTED_CLIP_SHA_PRESENTED,
    SOCIAL_REVIEW_REJECTED_CLIPS,
    is_rejected_clip_sha,
    rejected_clip_reason,
)
from tools.wan_clip_profile import (
    PROFILE_PRESERVE_FRAME,
    PROFILE_STATIC_SCENE,
    PROFILE_STATIC_SUBJECT,
    WAN22_PRESERVE_FRAME_NEGATIVE,
    WAN22_PRESERVE_FRAME_POSITIVE,
    WAN22_STATIC_SCENE_NEGATIVE,
    WAN22_STATIC_SUBJECT_NEGATIVE,
)


def _approved(**kwargs) -> SourceImageRef:
    base = dict(
        source_image_sha256="ab" * 32,
        image_generation_complete=True,
        image_validation_complete=True,
        image_source_approved=True,
        source_width=768,
        source_height=1344,
        source_character_intent="CHARACTER",
        source_character_id_or_na="kai",
    )
    base.update(kwargs)
    return SourceImageRef(**base)


def _job_key(*, intent: str, character_id: str, asset_role: str = "", seed: int = 42):
    src = _approved(
        source_character_intent=intent,
        source_character_id_or_na=character_id,
    )
    plan = {
        "source_character_intent": intent,
        "character_id": character_id,
        "asset_role": asset_role,
    }
    return compute_video_idempotency_key_for_job(
        workflow_id="wf-same",
        source_image=src,
        backend_id=BACKEND_ID_WAN_22,
        seed=seed,
        motion_plan=plan,
    )


def test_static_subject_and_static_scene_keys_differ_same_still_seed_settings():
    subject = _job_key(intent="CHARACTER", character_id="kai")
    ungoverned = _job_key(intent="not_governed", character_id="n/a")
    scenery = _job_key(intent="scenery_only", character_id="n/a")
    assert subject[3] == PROFILE_STATIC_SUBJECT
    assert ungoverned[3] == PROFILE_PRESERVE_FRAME
    assert scenery[3] == PROFILE_STATIC_SCENE
    assert subject[0] != ungoverned[0] != scenery[0]
    assert subject[0] != scenery[0]
    assert subject[4] != ungoverned[4] != scenery[4]


def test_flipping_one_word_in_negative_prompt_changes_key():
    common = dict(
        workflow_id="wf-same",
        source_image_sha256="ab" * 32,
        backend_id=BACKEND_ID_WAN_22,
        backend_settings_version=BACKEND_SETTINGS_VERSION,
        seed=42,
        motion_plan={"source_character_intent": "not_governed"},
        profile=PROFILE_STATIC_SCENE,
        positive_prompt="static scene, no people, no figures, subtle ambient motion, camera nearly still",
        frame_count=73,
        fps=24,
        width=720,
        height=1280,
        model_files="same-models",
        sampler="uni_pc",
        steps=8,
        cfg=1.0,
    )
    k1 = compute_video_idempotency_key(**common, negative_prompt=WAN22_STATIC_SCENE_NEGATIVE)
    flipped = WAN22_STATIC_SCENE_NEGATIVE.replace("people", "persons", 1)
    assert flipped != WAN22_STATIC_SCENE_NEGATIVE
    k2 = compute_video_idempotency_key(**common, negative_prompt=flipped)
    assert k1 != k2
    assert prompt_pair_sha256(common["positive_prompt"], WAN22_STATIC_SCENE_NEGATIVE) != prompt_pair_sha256(
        common["positive_prompt"], flipped
    )


def test_same_inputs_keep_the_same_key():
    a = _job_key(intent="not_governed", character_id="n/a")
    b = _job_key(intent="not_governed", character_id="n/a")
    assert a[0] == b[0] and a[3] == PROFILE_PRESERVE_FRAME and a[4] == b[4]


def test_force_skips_reuse(tmp_path: Path):
    store = VideoJobStore(tmp_path / "i2v_jobs")
    adapter = ImageToVideoAdapter(store=store, gpu_metrics=None)
    # FakeGpu is required? existing test uses FakeGpu. Use a simple stand-in.
    class FakeGpu:
        def free_vram_mib(self) -> int:
            return 14000
        def total_vram_mib(self) -> int:
            return 16376
    adapter = ImageToVideoAdapter(store=store, gpu_metrics=FakeGpu())
    first = adapter.generate_video(_approved(), seed=3, workflow_id="wf-force")
    reused = adapter.generate_video(_approved(), seed=3, workflow_id="wf-force")
    assert reused.reused_existing is True
    forced = adapter.generate_video(_approved(), seed=3, workflow_id="wf-force", force=True)
    assert forced.reused_existing is False


def test_rejected_sha_is_never_reused(tmp_path: Path):
    class FakeGpu:
        def free_vram_mib(self) -> int:
            return 14000
        def total_vram_mib(self) -> int:
            return 16376
    store = VideoJobStore(tmp_path / "i2v_jobs")
    adapter = ImageToVideoAdapter(store=store, gpu_metrics=FakeGpu())
    first = adapter.generate_video(_approved(), seed=5, workflow_id="wf-rej")
    rec = store.get_by_idempotency(first.video_idempotency_key)
    assert rec is not None
    rec.result_video_sha256 = REJECTED_CLIP_SHA_PRESENTED
    if rec.result is not None:
        rec.result = dict(rec.result)
        rec.result["video_sha256"] = REJECTED_CLIP_SHA_PRESENTED
    store.save(rec)
    assert is_rejected_clip_sha(REJECTED_CLIP_SHA_PRESENTED)
    second = adapter.generate_video(_approved(), seed=5, workflow_id="wf-rej")
    assert second.reused_existing is False


def test_legacy_entry_without_prompt_hash_is_not_reused():
    class Rec:
        prompt_profile = None
        prompt_hash = None
        result = {"video_sha256": "aa" * 32}
    assert cached_prompt_fingerprint_matches(Rec(), profile="static_scene", prompt_hash="abc") is False


def test_social_review_seven_shas_are_rejected():
    assert len(SOCIAL_REVIEW_REJECTED_CLIPS) == 7
    for row in SOCIAL_REVIEW_REJECTED_CLIPS:
        assert is_rejected_clip_sha(row["sha256"])
        assert rejected_clip_reason(row["sha256"]) == REASON_SOCIAL_REVIEW_2026_12_06
        assert row["reason"] == REASON_SOCIAL_REVIEW_2026_12_06


def test_preserve_frame_key_differs_from_static_scene_same_still():
    common = dict(
        workflow_id="wf-same",
        source_image_sha256="ab" * 32,
        backend_id=BACKEND_ID_WAN_22,
        backend_settings_version=BACKEND_SETTINGS_VERSION,
        seed=42,
        motion_plan={},
        frame_count=73,
        fps=24,
        width=720,
        height=1280,
        model_files="same-models",
        sampler="uni_pc",
        steps=8,
        cfg=1.0,
    )
    scene = compute_video_idempotency_key(
        **common,
        profile=PROFILE_STATIC_SCENE,
        positive_prompt="static scene, no people, no figures, subtle ambient motion, camera nearly still",
        negative_prompt=WAN22_STATIC_SCENE_NEGATIVE,
    )
    preserve = compute_video_idempotency_key(
        **common,
        profile=PROFILE_PRESERVE_FRAME,
        positive_prompt=WAN22_PRESERVE_FRAME_POSITIVE,
        negative_prompt=WAN22_PRESERVE_FRAME_NEGATIVE,
    )
    assert scene != preserve
