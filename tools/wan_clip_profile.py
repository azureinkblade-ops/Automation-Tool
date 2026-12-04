"""Wan TikTok clip motion profile and the shared social clip-duration floor.

Character and release clips use Research's static-subject prompts (copied exactly
from ComfyUI-Launch/video-rnd-20261203/framebatch.ps1). Landscape / scenery clips
keep the default Wan negative. The profile is chosen from structured intent
(depicted character or asset role), never from prompt wording.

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
    "extra limbs, deformed hands, duplicate body, camera move, jump cut"
)

PROFILE_STATIC_SUBJECT = "static_subject"
PROFILE_DEFAULT = "default"

# Structured intent tokens (not prompt text) that select the static-subject profile.
_CHARACTER_INTENTS = frozenset({
    "character", "intent_yes", "intent_governed", "governed", "governed_character",
    "governed_depiction", "yes",
})
_RELEASE_INTENTS = frozenset({
    "release", "release_clip", "release_still", "release_promo", "chapter_release",
})
_BLANK_IDS = frozenset({"", "n/a", "na", "none", "unknown", "null"})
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
    """True for a character or release clip, from structured intent only."""
    if _has_character_id(character_id, depicted_characters):
        return True
    role = _role_key(asset_role)
    if role in _RELEASE_ROLES or role in _CHARACTER_ROLES:
        return True
    token = _norm_token(intent)
    return token in _CHARACTER_INTENTS or token in _RELEASE_INTENTS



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
    """Return (positive, negative, profile). Never inspects prompt wording to choose the profile."""
    if is_scenery_role(asset_role) and not _has_character_id(character_id, depicted_characters):
        return str(positive or ""), str(negative or default_negative), PROFILE_DEFAULT
    if uses_static_subject_profile(
        intent=intent, character_id=character_id, asset_role=asset_role,
        depicted_characters=depicted_characters,
    ):
        return WAN22_STATIC_SUBJECT_POSITIVE, WAN22_STATIC_SUBJECT_NEGATIVE, PROFILE_STATIC_SUBJECT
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