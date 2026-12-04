"""Static-subject Wan prompts and the shared 2.9 s social clip-duration floor."""
from __future__ import annotations

import json
from pathlib import Path

from tools.media_validity import MIN_SOCIAL_VIDEO_SECONDS
from tools.wan_clip_profile import (
    HOLD_INTENT_MISSING,
    PROFILE_DEFAULT,
    PROFILE_INTENT_MISSING,
    PROFILE_STATIC_SUBJECT,
    WAN22_STATIC_SUBJECT_NEGATIVE,
    WAN22_STATIC_SUBJECT_POSITIVE,
    IntentMissingError,
    classify_wan_profile,
    resolve_wan_prompts,
    static_subject_kind,
    uses_static_subject_profile,
)


# Exact text from ComfyUI-Launch/video-rnd-20261203/framebatch.ps1
RESEARCH_POS = (
    "locked camera, static subject, same person in the same pose, only a faint cloth ripple, "
    "no morphing, no new people, no extra limbs, identity held, cinematic lighting held constant"
)
RESEARCH_NEG = (
    "morphing, melting cloth, warping armor, extra people entering the frame, identity change, "
    "extra limbs, deformed hands, duplicate body, camera move, jump cut"
)
DEFAULT_NEG = (
    "overexposed, static, blurry details, subtitles, worst quality, low quality, "
    "jpeg artifacts, ugly, deformed, extra fingers, bad hands, bad face, "
    "mutated limbs, fused fingers, still frame, cluttered background"
)
PLAN_POS = "a person walking through a static landscape, still frame of a forest"


def _resolve(**kwargs):
    return resolve_wan_prompts(
        positive=kwargs.pop("positive", PLAN_POS),
        negative=kwargs.pop("negative", ""),
        default_negative=DEFAULT_NEG,
        **kwargs,
    )


def test_research_prompts_are_copied_exactly():
    assert WAN22_STATIC_SUBJECT_POSITIVE == RESEARCH_POS
    assert WAN22_STATIC_SUBJECT_NEGATIVE == RESEARCH_NEG
    assert "static" not in RESEARCH_NEG.lower()
    assert "still frame" not in RESEARCH_NEG.lower()
    assert "static" in DEFAULT_NEG and "still frame" in DEFAULT_NEG


def test_depicted_character_uses_static_subject_prompts():
    pos, neg, profile = _resolve(character_id="kai")
    assert (pos, neg, profile) == (RESEARCH_POS, RESEARCH_NEG, PROFILE_STATIC_SUBJECT)
    pos, neg, profile = _resolve(depicted_characters=["Liang"])
    assert profile == PROFILE_STATIC_SUBJECT and pos == RESEARCH_POS
    pos, neg, profile = _resolve(intent="CHARACTER")
    assert profile == PROFILE_STATIC_SUBJECT
    pos, neg, profile = _resolve(intent="INTENT_YES")
    assert profile == PROFILE_STATIC_SUBJECT


def test_release_role_uses_static_subject_prompts():
    pos, neg, profile = _resolve(asset_role="release still", intent="INTENT_NO")
    assert (pos, neg, profile) == (RESEARCH_POS, RESEARCH_NEG, PROFILE_STATIC_SUBJECT)
    assert static_subject_kind(asset_role="chapter release") == "release"
    assert static_subject_kind(intent="RELEASE") == "release"
    assert static_subject_kind(character_id="jarek") == "character"
    assert uses_static_subject_profile(intent="release_promo")


def test_scenery_keeps_default_prompts():
    pos, neg, profile = _resolve(asset_role="landscape", intent="INTENT_NO")
    assert (pos, neg, profile) == (PLAN_POS, DEFAULT_NEG, PROFILE_DEFAULT)
    pos, neg, profile = _resolve(asset_role="environment background", intent="INTENT_NO")
    assert profile == PROFILE_DEFAULT and "static" in neg and "still frame" in neg
    assert static_subject_kind(asset_role="scenery", intent="INTENT_NO") == ""


def test_character_on_scenery_role_still_uses_static_subject():
    pos, neg, profile = _resolve(asset_role="landscape", character_id="Kael")
    assert profile == PROFILE_STATIC_SUBJECT and pos == RESEARCH_POS


def test_profile_ignores_prompt_wording():
    # Prompt talks about a person and a static camera; structured fields say scenery.
    pos, neg, profile = _resolve(
        positive=PLAN_POS,
        asset_role="landscape",
        intent="INTENT_NO",
        character_id="n/a",
    )
    assert profile == PROFILE_DEFAULT and pos == PLAN_POS
    # Prompt is a landscape description; structured fields say this is a character clip.
    pos, neg, profile = _resolve(
        positive="wide establishing shot of a mountain valley at dusk",
        intent="CHARACTER",
        character_id="n/a",
        asset_role="",
    )
    assert profile == PROFILE_STATIC_SUBJECT and pos == RESEARCH_POS


def test_blank_ids_do_not_trigger_static_subject():
    assert not uses_static_subject_profile(character_id="N/A", intent="INTENT_NO")
    assert not uses_static_subject_profile(character_id="none", depicted_characters=["unknown"])
    pos, neg, profile = _resolve(intent="INTENT_NO", character_id="n/a")
    assert profile == PROFILE_DEFAULT


def test_shared_duration_floor_is_2_9_and_aliased():
    from tools import daily_pack_build, weekday_cadence_config
    from tools.build_rotating_reel import CLIP_MIN_SECONDS
    from tools.chapter_video_wiring import ChapterVideoConfig, DEFAULT_FRAMES
    from tools.i2v_production_adapter import SourceImageRef, resolve_wan22_motion_prompts, WAN22_DEFAULT_NEGATIVE
    from tools.weekday_cadence_config import EXPECTED_FRAMES

    assert MIN_SOCIAL_VIDEO_SECONDS == 2.9
    assert daily_pack_build.MIN_CLIP_SECONDS == MIN_SOCIAL_VIDEO_SECONDS
    assert CLIP_MIN_SECONDS == MIN_SOCIAL_VIDEO_SECONDS
    assert weekday_cadence_config.MIN_SECONDS == MIN_SOCIAL_VIDEO_SECONDS
    assert ChapterVideoConfig.from_env({}).min_seconds == MIN_SOCIAL_VIDEO_SECONDS
    assert DEFAULT_FRAMES == 73 and EXPECTED_FRAMES == 73
    assert 73 / 24 >= MIN_SOCIAL_VIDEO_SECONDS

    def _src(**kw):
        base = dict(
            source_image_sha256="abc",
            image_generation_complete=True,
            image_validation_complete=True,
            image_source_approved=True,
            source_width=720,
            source_height=1280,
        )
        base.update(kw)
        return SourceImageRef(**base)

    src = _src(source_character_intent="CHARACTER", source_character_id_or_na="kai")
    pos, neg, profile = resolve_wan22_motion_prompts({"positive_prompt": PLAN_POS}, src)
    assert profile == PROFILE_STATIC_SUBJECT and pos == RESEARCH_POS and neg == RESEARCH_NEG

    src = _src(source_character_intent="INTENT_NO", source_character_id_or_na="n/a", asset_role="landscape")
    pos, neg, profile = resolve_wan22_motion_prompts({"positive_prompt": PLAN_POS}, src)
    assert profile == PROFILE_DEFAULT and pos == PLAN_POS and neg == WAN22_DEFAULT_NEGATIVE


def test_cadence_adapter_reads_structured_sidecar_not_prompt(tmp_path: Path):
    from tools.weekday_cadence_stills import cadence_clip_structured_intent

    still = tmp_path / "EN-tiktok.png"
    still.write_bytes(b"png")
    (tmp_path / "EN-tiktok.png.provider.json").write_text(json.dumps({
        "positive_prompt": PLAN_POS,
        "prompt": "same person in the same pose",
        "CHARACTER_ID": "Kael",
        "asset_role": "character portrait",
    }), encoding="utf-8")
    intent, character_id, asset_role = cadence_clip_structured_intent(still)
    assert intent == "CHARACTER" and character_id == "Kael"
    assert asset_role == "character portrait"

    scene = tmp_path / "SF-tiktok.png"
    scene.write_bytes(b"png")
    (tmp_path / "SF-tiktok.png.provider.json").write_text(json.dumps({
        "positive_prompt": RESEARCH_POS,
        "CHARACTER_ID": "n/a",
        "asset_role": "landscape",
        "source_character_intent": "INTENT_NO",
    }), encoding="utf-8")
    intent, character_id, asset_role = cadence_clip_structured_intent(scene)
    assert intent == "INTENT_NO" and asset_role == "landscape"

    release = tmp_path / "SF-release.png"
    release.write_bytes(b"png")
    (tmp_path / "SF-release.png.v2provenance.json").write_text(json.dumps({
        "prompt": "a person standing still",
        "asset_role": "release still",
    }), encoding="utf-8")
    intent, character_id, asset_role = cadence_clip_structured_intent(release)
    assert intent == "RELEASE" and asset_role == "release still"

def test_missing_or_corrupt_intent_fails_closed():
    assert classify_wan_profile() == PROFILE_INTENT_MISSING
    assert classify_wan_profile(intent="UNKNOWN") == PROFILE_INTENT_MISSING
    assert classify_wan_profile(intent="garbage_token") == PROFILE_INTENT_MISSING
    pos, neg, profile = _resolve(intent="", character_id="n/a", asset_role="")
    assert (pos, neg, profile) == ("", "", PROFILE_INTENT_MISSING)
    # A character or release role with no usable intent still uses static-subject.
    pos, neg, profile = _resolve(asset_role="character portrait", intent="")
    assert profile == PROFILE_STATIC_SUBJECT and pos == RESEARCH_POS
    pos, neg, profile = _resolve(character_id="kai", intent="")
    assert profile == PROFILE_STATIC_SUBJECT
    # Scenery with a valid no-character intent keeps the default; scenery without one does not.
    pos, neg, profile = _resolve(asset_role="landscape", intent="not_governed")
    assert profile == PROFILE_DEFAULT
    pos, neg, profile = _resolve(asset_role="landscape")
    assert profile == PROFILE_INTENT_MISSING


def test_cadence_corrupt_sidecar_is_intent_missing(tmp_path: Path):
    from tools.weekday_cadence_stills import cadence_clip_structured_intent
    from tools.weekday_cadence_stills import CadenceClipAdapter
    from tools.weekday_cadence_posts import ClipResult

    still = tmp_path / "EN-tiktok.png"
    still.write_bytes(b"png")
    (tmp_path / "EN-tiktok.png.provider.json").write_text("{not json", encoding="utf-8")
    intent, character_id, asset_role = cadence_clip_structured_intent(still)
    assert intent == HOLD_INTENT_MISSING

    called = {"n": 0}

    def produce(*_a, **_k):
        called["n"] += 1
        raise AssertionError("produce must not run when intent is missing")

    adapter = CadenceClipAdapter(store_root=tmp_path, produce=produce, wait_ready=lambda: False)
    result = adapter(still, novel="EN", chapter=1)
    assert isinstance(result, ClipResult)
    assert result.outcome == "MEDIA_HOLD" and result.hold_reason == "INTENT_MISSING"
    assert result.path is None and called["n"] == 0


def test_wan22_resolver_raises_on_missing_intent():
    from tools.i2v_production_adapter import SourceImageRef, resolve_wan22_motion_prompts

    src = SourceImageRef(
        source_image_sha256="abc",
        image_generation_complete=True,
        image_validation_complete=True,
        image_source_approved=True,
        source_width=720,
        source_height=1280,
        source_character_intent="UNKNOWN",
        source_character_id_or_na="n/a",
    )
    try:
        resolve_wan22_motion_prompts({"positive_prompt": PLAN_POS}, src)
    except IntentMissingError as exc:
        assert exc.hold_reason == "INTENT_MISSING"
    else:
        raise AssertionError("expected IntentMissingError")


def test_produce_chapter_clip_holds_intent_missing_without_pipeline(tmp_path: Path):
    from PIL import Image
    from tools.chapter_video_wiring import ChapterVideoConfig, MEDIA_HOLD, produce_chapter_clip

    still = tmp_path / "x.png"
    Image.new("RGB", (8, 8), "red").save(still)

    def boom(_backend):
        raise AssertionError("pipeline must not run for INTENT_MISSING")

    res = produce_chapter_clip(
        still,
        workflow_id="w",
        store_root=tmp_path,
        still_approved=True,
        source_character_intent="UNKNOWN",
        source_character_id_or_na="n/a",
        asset_role="",
        cfg=ChapterVideoConfig.from_env({}),
        pipeline_builder=boom,
        skip_comfy_guard=True,
    )
    assert res.outcome == MEDIA_HOLD and res.hold_reason == "INTENT_MISSING"
    assert res.asset_path is None
