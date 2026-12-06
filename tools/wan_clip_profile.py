"""Wan TikTok clip motion profile and the shared social clip-duration floor.

Character clips with a depicted character use Research's static-subject prompts
(copied exactly from ComfyUI-Launch/video-rnd-20261203/framebatch.ps1, plus a
shared people-negative). A RELEASE intent or explicit scenery evidence uses the
static-scene profile. A not_governed depiction (secondary or ungoverned people
allowed; no governed identity) uses preserve_frame, which keeps existing
subjects in place instead of prompting "no people". The profile is chosen from
structured intent only (sidecar or pack metadata), never from prompt wording.

Missing or corrupt structured intent fails closed (INTENT_MISSING). A depicted
character always means static-subject. RELEASE with no depicted character means
static-scene. static_scene is only for explicit scenery evidence.

The minimum presented-clip duration is tools.media_validity.MIN_SOCIAL_VIDEO_SECONDS
(2.9 s) so a 73-frame 24 fps Wan clip still passes if muxing lands slightly under 3.0 s.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

# Exact text from video-rnd-20261203/framebatch.ps1 ($pos / $neg).
WAN22_STATIC_SUBJECT_POSITIVE = (
    "locked camera, static subject, same person in the same pose, only a faint cloth ripple, "
    "no morphing, no new people, no extra limbs, identity held, cinematic lighting held constant"
)
WAN22_STATIC_SUBJECT_NEGATIVE = (
    "morphing, melting cloth, warping armor, extra people entering the frame, identity change, "
    "extra limbs, deformed hands, duplicate body, camera move, jump cut, "
    "people, person, figure walking in, extra person, new character"
)
WAN22_STATIC_SCENE_POSITIVE = (
    "static scene, no people, no figures, subtle ambient motion, camera nearly still"
)
WAN22_STATIC_SCENE_NEGATIVE = (
    "people, person, figure walking in, extra person, new character, "
    "morphing, camera move, jump cut, identity change"
)
# Shared people-entering negatives used by preserve_frame (and already present on
# static_subject / static_scene). Do not change the Research-copied strings above.
WAN22_PEOPLE_ENTERING_NEGATIVE = (
    "people, person, figure walking in, extra person, new character"
)
WAN22_PRESERVE_FRAME_POSITIVE = (
    "keep the image exactly as composed, existing subjects stay in place with only "
    "subtle natural motion (breathing, cloth, hair, ambient light), camera nearly still, "
    "nothing new enters the frame"
)
WAN22_PRESERVE_FRAME_NEGATIVE = (
    WAN22_PEOPLE_ENTERING_NEGATIVE + ", morphing, face change, new objects"
)

PROFILE_STATIC_SUBJECT = "static_subject"
PROFILE_STATIC_SCENE = "static_scene"
PROFILE_PRESERVE_FRAME = "preserve_frame"
PROFILE_DEFAULT = "default"
PROFILE_INTENT_MISSING = "INTENT_MISSING"
HOLD_INTENT_MISSING = "INTENT_MISSING"
INTENT_UNGOVERNED_PRESENT_OR_SCENE = "INTENT_UNGOVERNED_PRESENT_OR_SCENE"

# Structured intent tokens (not prompt text) that select the static-subject profile.
_CHARACTER_INTENTS = frozenset({
    "character", "intent_yes", "intent_governed", "governed", "governed_character",
    "governed_depiction", "yes",
})
_RELEASE_INTENTS = frozenset({
    "release", "release_clip", "release_still", "release_promo", "chapter_release",
})
# not_governed: secondary / ungoverned people may be in frame (preserve_frame).
_UNGOVERNED_INTENTS = frozenset({
    "not_governed", "not_governed_depiction", "depiction_not_governed",
    "intent_ungoverned_present_or_scene",
    "intent_no",  # historical canonical for not_governed; scenery role still selects static_scene
})
# Explicit scenery evidence only (static_scene). not_governed is not in this set.
_SCENERY_INTENTS = frozenset({
    "scenery", "landscape", "environment", "environment_only",
    "skipped_structured_environment_only", "scenery_only", "depiction_scenery_only",
    "intent_scenery_only",
})
_BLANK_IDS = frozenset({"", "n/a", "na", "none", "unknown", "null"})
# Empty / placeholder intent tokens are treated as missing, not as scenery.
_MISSING_INTENT_TOKENS = frozenset({"", "unknown", "null", "none", "n/a", "na"})
_RELEASE_ROLES = frozenset({
    "release", "release still", "release promo", "chapter release", "patreon release",
    "release card", "release clip",
})
_CHARACTER_ROLES = frozenset({
    "character portrait", "character scene", "character thumbnail", "character cover",
    "character", "portrait", "protagonist",
})
_SCENERY_ROLES = frozenset({
    "environment background", "background plate", "environment plate", "location plate",
    "establishing shot", "landscape", "scenery",
})


class IntentMissingError(Exception):
    """Structured intent is missing or corrupt; do not fall back to default prompts."""

    hold_reason = HOLD_INTENT_MISSING

    def __init__(self, message: str = HOLD_INTENT_MISSING) -> None:
        super().__init__(message)


def _norm(value: Any) -> str:
    return str(value or "").strip()


def _norm_token(value: Any) -> str:
    return _norm(value).lower().replace("-", "_").replace(" ", "_")


def _has_character_id(character_id: Any, depicted: Sequence[Any] = ()) -> bool:
    ids = [_norm(character_id), *(_norm(c) for c in depicted)]
    return any(item and item.lower() not in _BLANK_IDS for item in ids)


def _role_key(asset_role: Any) -> str:
    return " ".join(_norm(asset_role).lower().split())


def uses_static_subject_profile(
    *,
    intent: Any = "",
    character_id: Any = "",
    asset_role: Any = "",
    depicted_characters: Sequence[Any] = (),
) -> bool:
    """True only when a depicted character requires the static-subject profile."""
    return classify_wan_profile(
        intent=intent, character_id=character_id, asset_role=asset_role,
        depicted_characters=depicted_characters,
    ) == PROFILE_STATIC_SUBJECT


def static_subject_kind(
    *,
    intent: Any = "",
    character_id: Any = "",
    asset_role: Any = "",
    depicted_characters: Sequence[Any] = (),
) -> str:
    """'release', 'character', or '' (default / scenery). Structured fields only."""
    if is_scenery_role(asset_role) and not _has_character_id(character_id, depicted_characters):
        return ""
    if not uses_static_subject_profile(
        intent=intent, character_id=character_id, asset_role=asset_role,
        depicted_characters=depicted_characters,
    ):
        return ""
    role = _role_key(asset_role)
    token = _norm_token(intent)
    if role in _RELEASE_ROLES or token in _RELEASE_INTENTS:
        return "release"
    return "character"


def is_scenery_role(asset_role: Any) -> bool:
    return _role_key(asset_role) in _SCENERY_ROLES


def classify_wan_profile(
    *,
    intent: Any = "",
    character_id: Any = "",
    asset_role: Any = "",
    depicted_characters: Sequence[Any] = (),
) -> str:
    """Return static_subject, static_scene, preserve_frame, or INTENT_MISSING from structured fields only."""
    has_id = _has_character_id(character_id, depicted_characters)
    role = _role_key(asset_role)
    token = _norm_token(intent)
    known_character = token in _CHARACTER_INTENTS
    known_release = token in _RELEASE_INTENTS
    known_ungoverned = token in _UNGOVERNED_INTENTS
    known_scenery = token in _SCENERY_INTENTS
    scenery_role = is_scenery_role(asset_role) and not has_id
    release_without_character = (known_release or role in _RELEASE_ROLES) and not has_id

    # A depicted character always uses static-subject, even on a scenery or release role.
    if has_id:
        return PROFILE_STATIC_SUBJECT
    if role in _CHARACTER_ROLES and not scenery_role:
        return PROFILE_STATIC_SUBJECT
    if known_character:
        return PROFILE_STATIC_SUBJECT
    # RELEASE with no depicted character means scene.
    if release_without_character:
        return PROFILE_STATIC_SCENE
    # Explicit scenery tokens (scenery_only, environment_only, ...).
    if known_scenery:
        return PROFILE_STATIC_SCENE
    # Historical INTENT_NO plus an existing scenery role is structured scenery evidence.
    if token == "intent_no" and scenery_role:
        return PROFILE_STATIC_SCENE
    # not_governed (and bare INTENT_NO) keeps existing subjects; do not prompt "no people".
    if known_ungoverned:
        return PROFILE_PRESERVE_FRAME
    # A scenery role with no classifiable intent stays held.
    if scenery_role:
        return PROFILE_INTENT_MISSING
    return PROFILE_INTENT_MISSING


def canonical_clip_intent(
    *,
    intent: Any = "",
    character_id: Any = "",
    asset_role: Any = "",
    depicted_characters: Sequence[Any] = (),
) -> str:
    """Normalize structured intent for produce_chapter_clip. Never from prompt wording.

    RELEASE (including a release role with no depicted character) stays RELEASE so
    the static-scene profile can be chosen later. A depicted character is CHARACTER
    unless the structured intent/role is a release. Missing intent stays INTENT_MISSING.
    """
    profile = classify_wan_profile(
        intent=intent,
        character_id=character_id,
        asset_role=asset_role,
        depicted_characters=depicted_characters,
    )
    if profile == PROFILE_INTENT_MISSING:
        return HOLD_INTENT_MISSING
    kind = static_subject_kind(
        intent=intent,
        character_id=character_id,
        asset_role=asset_role,
        depicted_characters=depicted_characters,
    )
    token = _norm_token(intent)
    if kind == "release" or token in _RELEASE_INTENTS or (
        profile == PROFILE_STATIC_SCENE and _role_key(asset_role) in _RELEASE_ROLES
    ):
        return "RELEASE"
    if kind == "character" or token in _CHARACTER_INTENTS:
        return "CHARACTER"
    if profile == PROFILE_PRESERVE_FRAME:
        return INTENT_UNGOVERNED_PRESENT_OR_SCENE
    return "INTENT_NO"


def resolve_wan_prompts(
    *,
    positive: str = "",
    negative: str = "",
    default_negative: str,
    intent: Any = "",
    character_id: Any = "",
    asset_role: Any = "",
    depicted_characters: Sequence[Any] = (),
) -> tuple[str, str, str]:
    """Return (positive, negative, profile). Never inspects prompt wording to choose the profile.

    INTENT_MISSING is returned (empty prompts) when the structured fields are empty,
    unrecognized, or otherwise unclassifiable. Callers that must fail closed should
    raise IntentMissingError when the profile is PROFILE_INTENT_MISSING.
    """
    profile = classify_wan_profile(
        intent=intent, character_id=character_id, asset_role=asset_role,
        depicted_characters=depicted_characters,
    )
    if profile == PROFILE_INTENT_MISSING:
        return "", "", PROFILE_INTENT_MISSING
    if profile == PROFILE_STATIC_SUBJECT:
        return WAN22_STATIC_SUBJECT_POSITIVE, WAN22_STATIC_SUBJECT_NEGATIVE, PROFILE_STATIC_SUBJECT
    if profile == PROFILE_STATIC_SCENE:
        return WAN22_STATIC_SCENE_POSITIVE, WAN22_STATIC_SCENE_NEGATIVE, PROFILE_STATIC_SCENE
    if profile == PROFILE_PRESERVE_FRAME:
        return WAN22_PRESERVE_FRAME_POSITIVE, WAN22_PRESERVE_FRAME_NEGATIVE, PROFILE_PRESERVE_FRAME
    return str(positive or ""), str(negative or default_negative), PROFILE_DEFAULT


def structured_fields_from_mapping(data: Mapping[str, Any] | None) -> dict[str, Any]:
    """Pull intent fields from a sidecar or motion plan. Ignores prompt / negative keys."""
    data = data or {}
    depicted = data.get("depicted_characters") or data.get("character_ids") or data.get("characters") or ()
    if isinstance(depicted, (str, bytes)):
        depicted = [depicted]
    return {
        "intent": data.get("source_character_intent") or data.get("intent") or data.get("CANON_DEPICTION_STATUS") or "",
        "character_id": data.get("source_character_id_or_na") or data.get("CHARACTER_ID")
                        or data.get("character_id") or "",
        "asset_role": data.get("asset_role") or data.get("campaign_asset_role")
                      or data.get("requested_asset_type") or data.get("ASSET_ROLE") or "",
        "depicted_characters": tuple(depicted),
    }
