"""Bank depiction tags classify to the matching Wan profile."""
from __future__ import annotations

from tools.backfill_pack_clip_intent import structured_intent_from_pack_item
from tools.wan_clip_profile import (
    INTENT_UNGOVERNED_PRESENT_OR_SCENE,
    PROFILE_INTENT_MISSING,
    PROFILE_PRESERVE_FRAME,
    PROFILE_STATIC_SCENE,
    PROFILE_STATIC_SUBJECT,
    classify_wan_profile,
    canonical_clip_intent,
)
from tools.weekday_cadence_captions import depiction_for_bank_block


def _intent_from_block(block: str, **kwargs):
    depiction, needs = depiction_for_bank_block(block, **kwargs)
    item = {"id": "HP-tiktok", "depiction": depiction}
    intent = structured_intent_from_pack_item(item)
    return depiction, needs, intent


def test_no_governed_characters_tag_is_preserve_frame():
    depiction, needs, intent = _intent_from_block(
        "**TikTok** [source HP-141] [no governed characters]\n- Visual: An older woman at the gate."
    )
    assert depiction == "not_governed"
    assert needs is False
    assert intent["prompt_profile"] == PROFILE_PRESERVE_FRAME
    assert intent["canonical_intent"] == INTENT_UNGOVERNED_PRESENT_OR_SCENE
    assert intent["rerender_eligible"] is True
    assert intent["static_scene_rerender_eligible"] is False
    assert classify_wan_profile(intent="not_governed") == PROFILE_PRESERVE_FRAME


def test_scenery_only_tag_is_static_scene():
    depiction, needs, intent = _intent_from_block(
        "**TikTok** [source SF-117] [scenery only]\n- Visual: Empty furnaces over a yard."
    )
    assert depiction == "scenery_only"
    assert needs is False
    assert intent["prompt_profile"] == PROFILE_STATIC_SCENE
    assert intent["canonical_intent"] == "INTENT_NO"
    assert intent["static_scene_rerender_eligible"] is True
    assert intent["rerender_eligible"] is True
    assert classify_wan_profile(intent="scenery_only") == PROFILE_STATIC_SCENE


def test_approval_tag_is_static_subject():
    depiction, needs, intent = _intent_from_block(
        "**TikTok** [source EN-127] [APPROVAL: needs David's approval for media]\n- Visual: Kael in the rain."
    )
    assert depiction == "governed"
    assert needs is True
    assert intent["prompt_profile"] == PROFILE_STATIC_SUBJECT
    assert intent["canonical_intent"] == "CHARACTER"
    assert intent["rerender_eligible"] is False
    assert classify_wan_profile(intent="governed") == PROFILE_STATIC_SUBJECT
    assert canonical_clip_intent(intent="governed") == "CHARACTER"


def test_untagged_block_is_intent_missing():
    depiction, needs, intent = _intent_from_block(
        "**TikTok** [source HA-84]\n- Caption: An untagged media item.",
        convention=True,
    )
    assert depiction == "unknown"
    assert needs is False
    assert intent["canonical_intent"] == "INTENT_MISSING"
    assert intent["prompt_profile"] == PROFILE_INTENT_MISSING
    assert intent["rerender_eligible"] is False
    assert classify_wan_profile(intent="unknown") == PROFILE_INTENT_MISSING
    assert classify_wan_profile() == PROFILE_INTENT_MISSING
