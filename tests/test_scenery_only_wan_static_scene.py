
"""Manifest depiction scenery_only -> structured still intent -> .v2provenance.json -> Wan static_scene.

Regression for the 2026-12-14 build: EN-tiktok / HA-tiktok were depiction
scenery_only, but structured_image_intent gave them the same ENVIRONMENT_ONLY
request as not_governed, so the provenance sidecar recorded
source_character_intent=not_governed and the clip used preserve_frame.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.i2v_production_adapter import SourceImageRef, resolve_wan22_motion_prompts
from tools.image_pipeline_v2_provenance import structured_intent_fields_from_image_intent
from tools.wan_clip_profile import (
    INTENT_UNGOVERNED_PRESENT_OR_SCENE,
    PROFILE_INTENT_MISSING,
    PROFILE_PRESERVE_FRAME,
    PROFILE_STATIC_SCENE,
    PROFILE_STATIC_SUBJECT,
    classify_wan_profile,
)
from tools.weekday_cadence_stills import cadence_clip_structured_intent, structured_image_intent

LIVE_APP = Path(r"C:\Users\David\Documents\Automation tool\app.py")


def _write_sidecar_as_app_does(still: Path, image_intent) -> dict:
    """Same call app.generate_promo_image_v2 makes before persist_v2_provenance."""
    fields = structured_intent_fields_from_image_intent(image_intent)
    record = {"schema_version": "image_pipeline_v2_provenance_v1", "execution_status": "success", **fields}
    still.with_name(still.name + ".v2provenance.json").write_text(json.dumps(record), encoding="utf-8")
    return record


def _adapter_profile(intent: str, character_id: str, asset_role: str) -> str:
    src = SourceImageRef(
        source_image_sha256="a", image_generation_complete=True, image_validation_complete=True,
        image_source_approved=True, source_width=720, source_height=1280,
        source_character_intent=intent, source_character_id_or_na=character_id, asset_role=asset_role,
    )
    return resolve_wan22_motion_prompts(None, src)[2]


def _manifest(pack: Path, items: list[dict]) -> None:
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "manifest.json").write_text(json.dumps({"items": items}), encoding="utf-8")


@pytest.mark.parametrize("novel,chapter", [("EN", 131), ("HA", 89)])
def test_manifest_scenery_only_end_to_end_routes_static_scene(tmp_path: Path, novel: str, chapter: int):
    pack = tmp_path / "daily-social" / "2026-12-21"
    media = pack / "media"
    media.mkdir(parents=True)
    _manifest(pack, [{"id": f"{novel}-tiktok", "platform": "tiktok", "novel": novel,
                      "source_chapter": chapter, "depiction": "scenery_only"}])
    still = media / f"{novel}-{chapter}-tiktok.png"
    still.write_bytes(b"png")

    image_intent = structured_image_intent(depiction="scenery_only", novel=novel, visual="A dark vault.")
    # Still generation request is unchanged: environment-only, no depicted characters.
    assert image_intent.background_only is True
    assert image_intent.requested_asset_type == "ENVIRONMENT_ONLY"
    assert tuple(image_intent.depicted_characters) == ()

    record = _write_sidecar_as_app_does(still, image_intent)
    assert record["source_character_intent"] == "scenery_only"

    intent, character_id, asset_role = cadence_clip_structured_intent(still)
    assert intent == "scenery_only"
    assert classify_wan_profile(intent=intent, character_id=character_id, asset_role=asset_role) == PROFILE_STATIC_SCENE
    assert _adapter_profile(intent, character_id, asset_role) == PROFILE_STATIC_SCENE


def test_scenery_only_intent_is_accepted_by_app_identity_coercion():
    app = pytest.importorskip("app") if LIVE_APP.is_file() or True else None
    image_intent = structured_image_intent(depiction="scenery_only", novel="EN")
    coerced = app._v2_identity_intent(image_intent, None)
    assert coerced.background_only is image_intent.background_only
    assert getattr(coerced, "source_character_intent", None) == "scenery_only"
    assert coerced.background_only is True and coerced.requested_asset_type == "ENVIRONMENT_ONLY"


def test_not_governed_end_to_end_stays_preserve_frame(tmp_path: Path):
    still = tmp_path / "SF-121-tiktok.png"
    still.write_bytes(b"png")
    image_intent = structured_image_intent(depiction="not_governed", novel="SF", visual="Iron teeth.")
    record = _write_sidecar_as_app_does(still, image_intent)
    assert record["source_character_intent"] == "not_governed"
    intent, character_id, asset_role = cadence_clip_structured_intent(still)
    assert intent == INTENT_UNGOVERNED_PRESENT_OR_SCENE
    assert _adapter_profile(intent, character_id, asset_role) == PROFILE_PRESERVE_FRAME


def test_governed_end_to_end_stays_static_subject(tmp_path: Path):
    still = tmp_path / "EN-130-tiktok.png"
    still.write_bytes(b"png")
    image_intent = structured_image_intent(depiction="governed", novel="EN", visual="Kael in the rain.")
    record = _write_sidecar_as_app_does(still, image_intent)
    assert record["source_character_intent"] == "governed_depiction"
    intent, character_id, asset_role = cadence_clip_structured_intent(still)
    assert intent == "CHARACTER"
    assert _adapter_profile(intent, character_id, asset_role) == PROFILE_STATIC_SUBJECT


def test_missing_intent_still_fails_closed(tmp_path: Path):
    assert structured_image_intent(depiction="unknown", novel="EN") is None
    assert structured_intent_fields_from_image_intent(None) == {}
    still = tmp_path / "HA-90-tiktok.png"
    still.write_bytes(b"png")
    _manifest(tmp_path, [{"id": "HA-tiktok", "platform": "tiktok", "novel": "HA",
                          "source_chapter": 90, "depiction": "scenery_only"}])
    # No sidecar at all, even though the manifest says scenery_only.
    assert cadence_clip_structured_intent(still)[0] == "INTENT_MISSING"
    still.with_name(still.name + ".v2provenance.json").write_text("{not json", encoding="utf-8")
    assert cadence_clip_structured_intent(still)[0] == "INTENT_MISSING"
    assert classify_wan_profile(intent="INTENT_MISSING") == PROFILE_INTENT_MISSING
    from tools.wan_clip_profile import IntentMissingError
    with pytest.raises(IntentMissingError):
        _adapter_profile("INTENT_MISSING", "n/a", "")


def _legacy_still(tmp_path: Path, name: str, sidecar: dict) -> Path:
    media = tmp_path / "2026-12-21" / "media"
    media.mkdir(parents=True, exist_ok=True)
    still = media / name
    still.write_bytes(b"png")
    still.with_name(still.name + ".v2provenance.json").write_text(json.dumps(sidecar), encoding="utf-8")
    return still


LEGACY = {"source_character_intent": "not_governed", "asset_role": "ENVIRONMENT_ONLY", "depicted_characters": []}


def test_legacy_not_governed_sidecar_with_manifest_scenery_only_routes_static_scene(tmp_path: Path):
    still = _legacy_still(tmp_path, "EN-131-tiktok.png", LEGACY)
    _manifest(tmp_path / "2026-12-21", [{"id": "EN-tiktok", "platform": "tiktok", "novel": "EN",
                                         "source_chapter": 131, "depiction": "scenery_only"}])
    intent, cid, role = cadence_clip_structured_intent(still)
    assert intent == "scenery_only"
    assert _adapter_profile(intent, cid, role) == PROFILE_STATIC_SCENE


def test_legacy_not_governed_sidecar_with_manifest_not_governed_stays_preserve_frame(tmp_path: Path):
    still = _legacy_still(tmp_path, "HP-143-tiktok.png", LEGACY)
    _manifest(tmp_path / "2026-12-21", [{"id": "HP-tiktok", "platform": "tiktok", "novel": "HP",
                                         "source_chapter": 143, "depiction": "not_governed"}])
    intent, cid, role = cadence_clip_structured_intent(still)
    assert intent == INTENT_UNGOVERNED_PRESENT_OR_SCENE
    assert _adapter_profile(intent, cid, role) == PROFILE_PRESERVE_FRAME


def test_manifest_scenery_only_never_overrides_governed_sidecar(tmp_path: Path):
    still = _legacy_still(tmp_path, "EN-131-tiktok.png", {
        "source_character_intent": "governed_depiction", "character_id": "kael_veyra",
        "depicted_characters": ["kael_veyra"],
    })
    _manifest(tmp_path / "2026-12-21", [{"id": "EN-tiktok", "platform": "tiktok", "novel": "EN",
                                         "source_chapter": 131, "depiction": "scenery_only"}])
    intent, cid, role = cadence_clip_structured_intent(still)
    assert intent == "CHARACTER"
    assert _adapter_profile(intent, cid, role) == PROFILE_STATIC_SUBJECT

    # not_governed sidecar that still names a character is not upgraded either.
    still2 = _legacy_still(tmp_path, "HA-89-tiktok.png", {**LEGACY, "depicted_characters": ["kai"]})
    _manifest(tmp_path / "2026-12-21", [
        {"id": "EN-tiktok", "platform": "tiktok", "novel": "EN", "source_chapter": 131, "depiction": "scenery_only"},
        {"id": "HA-tiktok", "platform": "tiktok", "novel": "HA", "source_chapter": 89, "depiction": "scenery_only"},
    ])
    assert cadence_clip_structured_intent(still2)[0] == "CHARACTER"


def test_staging_build_reads_sibling_staging_manifest(tmp_path: Path):
    root = tmp_path / "daily-social"
    media = root / "2026-12-22.staging-20261220-010000" / "daily-social" / "2026-12-22" / "media"
    media.mkdir(parents=True)
    still = media / "HA-89-tiktok.png"
    still.write_bytes(b"png")
    still.with_name(still.name + ".v2provenance.json").write_text(json.dumps(LEGACY), encoding="utf-8")
    _manifest(media.parent, [{"id": "HA-tiktok", "platform": "tiktok", "novel": "HA",
                              "source_chapter": 89, "depiction": "scenery_only"}])
    assert cadence_clip_structured_intent(still)[0] == "scenery_only"


def test_landscape_intent_no_canonical_unchanged(tmp_path: Path):
    still = tmp_path / "SF-tiktok.png"
    still.write_bytes(b"png")
    still.with_name(still.name + ".v2provenance.json").write_text(json.dumps({
        "source_character_intent": "INTENT_NO", "CHARACTER_ID": "n/a", "asset_role": "landscape"}), encoding="utf-8")
    intent, cid, role = cadence_clip_structured_intent(still)
    assert intent == "INTENT_NO"
    assert _adapter_profile(intent, cid, role) == PROFILE_STATIC_SCENE
