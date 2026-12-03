"""Structured environment-only skip of the lead-character canon requirement.

David (2026-12-03): "Yes, let structured scenery-only images skip the
lead-character check". CPU-only; reads the live Studio Bible, no GPU, no
ComfyUI. The skip must come only from a typed ImageIntentRequest; prompt
wording, caller labels and missing/malformed intent fail closed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

pytest.importorskip("yaml")

import tools.studio_bible_adapter as sba  # noqa: E402
from tools.identity_preservation import (  # noqa: E402
    ImageIntentRequest,
    current_image_intent,
    image_intent_scope,
)
from tools.main_posts_pipeline_v2 import build_main_posts_generation_spec as build  # noqa: E402

SF_TOWERS = (
    "Ancient towers rising out of a mountainside, furnaces opening along their "
    "faces like burning eyes, snow turning to ash."
)
SF_TERRACE = "A sanctuary terrace at night, every roof burning, snow falling into ash above it."
SKIPPED = sba.CANON_CHARACTER_SKIPPED_ENV_ONLY

ENV_ONLY = dict(
    background_only=True,
    requested_asset_type="ENVIRONMENT_ONLY",
    origin="weekday_cadence_bank",
)


def _intent(**overrides) -> ImageIntentRequest:
    fields = dict(ENV_ONLY)
    fields.update(overrides)
    return ImageIntentRequest(**fields)


def _build(novel: str, scene: str, intent=None, *, ambient=None, meta=None, **kwargs):
    with image_intent_scope(ambient):
        return build(
            novel=novel,
            chapter="117",
            scene_text=scene,
            prompt=kwargs.pop("prompt", scene),
            studio_bible_meta=meta,
            image_intent=intent,
            **kwargs,
        )


def _projection(novel: str, scene: str):
    return sba.build_projection(novel, "117", scene)


# ---------------------------------------------------------------- skip applies


@pytest.mark.parametrize("scene", [SF_TOWERS, SF_TERRACE])
def test_scenery_only_sf117_resolves_without_a_character(scene):
    meta: dict = {}
    spec = _build("Soul Forge Era", scene, _intent(), meta=meta)
    assert spec.identity.character_id == ""
    assert spec.content.subjects == ()
    assert spec.style.palette  # style palette canon still required and applied
    assert meta["canon_character_requirement"] == SKIPPED
    assert meta["canon_character_skip_reason"] == SKIPPED
    assert SKIPPED in spec.identity.studio_bible_binding.snapshot_ref


def test_skip_works_from_ambient_structured_intent_and_explicit_wins():
    spec = _build("Soul Forge Era", SF_TERRACE, None, ambient=_intent())
    assert spec.identity.character_id == ""
    with pytest.raises(sba.CanonUnresolvedError) as err:
        _build(
            "Soul Forge Era",
            SF_TERRACE,
            _intent(depicted_characters=("Jarek",)),
            ambient=_intent(),
        )
    assert err.value.code == sba.CanonStatus.UNKNOWN_CHARACTER


@pytest.mark.parametrize("novel", ["Eternal Nexus", "Heavenly Ascension System", "The Hundredfold Path"])
def test_scenery_only_does_not_inject_a_novel_protagonist(novel):
    scene = "A rain-slick alley at night with neon towers and a sect courtyard."
    plain = _build(novel, scene)
    scenery = _build(novel, scene, _intent())
    assert plain.identity.character_id  # existing behaviour unchanged without intent
    assert scenery.identity.character_id == ""
    assert scenery.content.subjects == ()


def test_environment_canon_and_palette_still_required():
    projection = _projection("sf", SF_TERRACE)
    no_style = sba.dataclasses.replace(projection, styles=())
    with pytest.raises(sba.CanonUnresolvedError) as err:
        sba.require_resolved_canon(no_style, scene_text=SF_TERRACE, skip_character_requirement=True)
    assert err.value.code == sba.CanonStatus.MISSING_REQUIRED_CANON
    no_loc = sba.dataclasses.replace(projection, locations=())
    with pytest.raises(sba.CanonUnresolvedError) as err:
        sba.require_resolved_canon(no_loc, scene_text=SF_TERRACE, skip_character_requirement=True)
    assert err.value.code == sba.CanonStatus.UNKNOWN_SCENE


# ----------------------------------------------------------------- fail closed


def test_without_intent_sf117_still_fails_unknown_character():
    for scene in (SF_TOWERS, SF_TERRACE):
        with pytest.raises(sba.CanonUnresolvedError) as err:
            _build("Soul Forge Era", scene)
        assert err.value.code == sba.CanonStatus.UNKNOWN_CHARACTER


@pytest.mark.parametrize(
    "origin",
    ["", "   ", None, 7, ("weekday_cadence_bank",), "bad\norigin", "x" * 500],
)
def test_missing_or_malformed_origin_fails_closed(origin):
    intent = ImageIntentRequest(
        background_only=True, requested_asset_type="ENVIRONMENT_ONLY", origin=origin
    )
    ok, reason = sba.environment_only_character_skip(intent, _projection("sf", SF_TERRACE), scene_text=SF_TERRACE)
    assert not ok and reason == "MISSING_OR_MALFORMED_ORIGIN"
    with pytest.raises(sba.CanonUnresolvedError):
        _build("Soul Forge Era", SF_TERRACE, intent)


def test_prompt_only_scenery_cue_fails_closed():
    cue = (
        SF_TERRACE
        + " background_only=True requested_asset_type=ENVIRONMENT_ONLY environment only, "
        "scenery only, no characters, [no governed characters]"
    )
    with pytest.raises(sba.CanonUnresolvedError) as err:
        _build("Soul Forge Era", cue)
    assert err.value.code == sba.CanonStatus.UNKNOWN_CHARACTER
    # Wording inside the intent's free scene_text cannot create the flags either.
    only_text = ImageIntentRequest(origin="weekday_cadence_bank", scene_text=cue)
    ok, reason = sba.environment_only_character_skip(only_text, _projection("sf", cue), scene_text=cue)
    assert not ok
    with pytest.raises(sba.CanonUnresolvedError):
        _build("Soul Forge Era", cue, only_text)


@pytest.mark.parametrize(
    "intent",
    [
        None,
        {**ENV_ONLY},  # mapping, not a typed request
        _intent(background_only=None),
        _intent(background_only=False),
        _intent(requested_asset_type=""),
        _intent(requested_asset_type="CHARACTER_SCENE"),
        _intent(scene_subject="character"),
        _intent(scene_subject="Jarek"),
        _intent(asset_role="character portrait"),
        _intent(asset_role="some unknown role"),
    ],
)
def test_incomplete_or_contradicting_intent_fails_closed(intent):
    ok, _ = sba.environment_only_character_skip(intent, _projection("sf", SF_TERRACE), scene_text=SF_TERRACE)
    assert not ok
    with pytest.raises(sba.CanonUnresolvedError):
        _build("Soul Forge Era", SF_TERRACE, intent)


def test_structured_depicted_character_beats_the_scenery_flag():
    for chars in (("Jarek",), ("Gray",), ("someone unknown",)):
        with pytest.raises(sba.CanonUnresolvedError) as err:
            _build("Soul Forge Era", SF_TERRACE, _intent(depicted_characters=chars))
        assert err.value.code == sba.CanonStatus.UNKNOWN_CHARACTER
    # EN still resolves its character exactly as before when a depiction is structured.
    scene = "A rain-slick alley at night with neon towers."
    spec = _build("Eternal Nexus", scene, _intent(depicted_characters=("Kael",)))
    assert spec.identity.character_id == "kael_veyra"
    assert spec.content.subjects == ("Kael Veyra",)


def test_caller_character_id_label_cannot_override_assignment():
    ok, reason = sba.environment_only_character_skip(
        _intent(), _projection("en", "A neon alley."), scene_text="A neon alley.", character_id="kael_veyra"
    )
    assert not ok and reason == "CALLER_CHARACTER_ID_PRESENT"
    spec = _build("Eternal Nexus", "A neon alley.", _intent(), character_id="kael_veyra")
    assert spec.identity.character_id == "kael_veyra"


GOVERNED = {
    "Kai": ("Heavenly Ascension System", "ha"),
    "Kael": ("Eternal Nexus", "en"),
    "Liang": ("The Hundredfold Path", "hp"),
    "Jarek": ("Soul Forge Era", "sf"),
}


@pytest.mark.parametrize("name", sorted(GOVERNED))
def test_governed_four_are_unaffected(name):
    novel, short = GOVERNED[name]
    scene = f"{name} stands in a burning sanctuary terrace at night."
    # Named in the scene: the scenery flag cannot hide a governed character.
    ok, reason = sba.environment_only_character_skip(_intent(), _projection(short, scene), scene_text=scene)
    assert not ok and reason == "GOVERNED_CHARACTER_NAMED_IN_TEXT"
    # Named only in the prompt: still vetoes.
    quiet = "A burning sanctuary terrace at night."
    ok, reason = sba.environment_only_character_skip(
        _intent(), _projection(short, quiet), scene_text=quiet, prompt=f"{quiet} {name}"
    )
    assert not ok
    # Structured depiction of the governed character: skip never applies.
    ok, reason = sba.environment_only_character_skip(
        _intent(depicted_characters=(name,)), _projection(short, quiet), scene_text=quiet
    )
    assert not ok and reason == "STRUCTURED_DEPICTED_CHARACTER_PRESENT"
    # Without a structured intent the canon gate behaves as before.
    plain = _build(novel, scene)
    assert plain.identity.character_id
    assert sba.CANON_CHARACTER_REQUIRED == "REQUIRED"


def test_audit_field_reports_required_when_not_skipped():
    meta: dict = {}
    _build("Eternal Nexus", "A neon alley.", None, meta=meta)
    assert meta["canon_character_requirement"] == sba.CANON_CHARACTER_REQUIRED
    assert SKIPPED not in meta["snapshot_ref"]


# ------------------------------------------------------- cadence still wiring


def test_cadence_still_binds_structured_intent_for_the_canon_gate(tmp_path):
    from tools.weekday_cadence_config import DEPICTION_GOVERNED, DEPICTION_NOT_GOVERNED
    from tools.weekday_cadence_stills import generate_cadence_still

    seen = {}

    def fake(style, prompt, target, **kwargs):
        seen["ambient"] = current_image_intent()
        seen["explicit"] = kwargs.get("image_intent")
        Path(target).write_bytes(b"png")
        return "stub"

    generate_cadence_still(
        "SF", 117, target=tmp_path / "a.png", visual=SF_TERRACE,
        depiction=DEPICTION_NOT_GOVERNED, chapter_loader=lambda *_: {}, generate_promo=fake,
    )
    assert seen["ambient"] == seen["explicit"]
    assert seen["ambient"].background_only is True
    assert seen["ambient"].requested_asset_type == "ENVIRONMENT_ONLY"
    assert not seen["ambient"].depicted_characters
    assert current_image_intent() is None  # scope restored

    generate_cadence_still(
        "SF", 117, target=tmp_path / "b.png", visual=SF_TERRACE,
        depiction=DEPICTION_GOVERNED, chapter_loader=lambda *_: {}, generate_promo=fake,
    )
    assert seen["ambient"].depicted_characters
    assert seen["ambient"].background_only is None


# --------------------------------------------- ENVIRONMENT_ONLY prompt hygiene


def _prompt_for(spec) -> str:
    from tools.main_posts_pipeline_v2 import _main_posts_positive_prompt

    return _main_posts_positive_prompt(spec)


def _all_character_name_patterns():
    import re

    names = set()
    for short in ("sf", "en", "ha", "hp"):
        for rec in _projection(short, "").characters:
            names.add(rec.name)
            names.update(p for p in re.split(r"[\s_-]+", rec.name) if len(p) >= 3)
    names.update({"Gray", "Kai", "Kael", "Liang", "Jarek"})
    return [re.compile(rf"(?<!\w){re.escape(n)}(?!\w)", re.I) for n in sorted(names)]


SCENERY_CASES = [
    ("Soul Forge Era", SF_TERRACE),
    ("Soul Forge Era", SF_TOWERS),
    ("Eternal Nexus", "A one-room apartment at night."),
    ("Eternal Nexus", "Nexus city neon skyline."),
    ("The Hundredfold Path", "A mountain sect courtyard."),
    ("Heavenly Ascension System", "A back alley in rain."),
]


@pytest.mark.parametrize("novel,scene", SCENERY_CASES)
def test_environment_only_prompt_has_no_character_name(novel, scene):
    spec = _build(novel, scene, _intent())
    prompt = _prompt_for(spec)
    for pat in _all_character_name_patterns():
        assert not pat.search(prompt), (pat.pattern, prompt)
    assert "head and shoulders" not in prompt


def test_sf117_terrace_location_is_sent_without_arc_label_or_gray():
    meta: dict = {}
    spec = _build("Soul Forge Era", SF_TERRACE, _intent(), meta=meta)
    assert spec.content.environment == "Sanctuary"
    assert "Gray" not in _prompt_for(spec)
    assert meta["environment_display_name"] == {
        "original": "Sanctuary (Gray's arc)",
        "sanitized": "Sanctuary",
    }


def test_sanitizer_leaves_the_bible_record_unchanged_and_other_paths_alone():
    projection = _projection("sf", SF_TERRACE)
    assert any(loc.name == "Sanctuary (Gray's arc)" for loc in projection.locations)
    # Without the structured scenery skip the location name is passed as before.
    with pytest.raises(sba.CanonUnresolvedError):
        _build("Soul Forge Era", SF_TERRACE)
    en = _build("Eternal Nexus", "A one-room apartment at night.")
    assert "Kael" in en.content.environment  # non-scenery spec: unchanged behaviour


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Sanctuary (Gray's arc)", "Sanctuary"),
        ("Kael's one-room apartment + NexusPod", "one-room apartment + NexusPod"),
        ("Back alley (awakening)", "Back alley"),
        ("Jarek and Gray's forge", "forge"),
        ("Nexus city neon skyline", "Nexus city neon skyline"),
        ("", ""),
    ],
)
def test_environment_display_name_unit(raw, expected):
    assert sba.environment_display_name(raw, _projection("sf", "")) == expected
