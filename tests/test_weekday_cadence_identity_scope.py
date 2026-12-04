"""Cadence-only identity acceptance scope (12/3 Research 12/7 run).

Research's 12/7 --with-media run held all 12 media items: generate_promo_image_v2's own identity check
(enforce_identity_acceptance) failed the scenery stills closed against each novel's lead, quarantining them
as *.identity-review.png, and the square block short-circuited the native TikTok still.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import identity_preservation as ip
from tools.weekday_cadence_stills import (
    IDENTITY_NOTE_REVIEW,
    IDENTITY_NOTE_NOT_GOVERNED_SKIPPED,
    IDENTITY_NOTE_SCENERY_SKIPPED,
    STILL_SIZE_FB_IG,
    STILL_SIZE_TIKTOK,
    StillGenerationBlocked,
    cadence_identity_acceptance_scope,
    generate_cadence_still,
)


class _Block(RuntimeError):
    pass


def _fake_gate_original(calls):
    def original(image_path, *, path_id, error_cls=None, **kwargs):
        calls.append({"image_path": str(image_path), "path_id": path_id, **kwargs})
        res = ip.IdentityGateResult("YES", "FAIL_CLOSED", False, True, "AUTOMATED_CHECK_FAILED:X", path_id, str(image_path))
        exc = (error_cls or _Block)("blocked")
        exc.identity_result = res
        raise exc
    return original


def test_scenery_only_skips_the_lead_identity_check_and_records_it(monkeypatch):
    calls = []
    monkeypatch.setattr(ip, "enforce_identity_acceptance", _fake_gate_original(calls))
    notes = []
    with cadence_identity_acceptance_scope(depiction="not_governed", notes=notes):
        res = ip.enforce_identity_acceptance("a.png", path_id="V2:main_posts:generate_promo_image_v2")
    assert res.auto_accept_allowed and res.decision == "BYPASS"
    assert calls == []  # the lead-character check never ran
    assert notes and notes[0].startswith(IDENTITY_NOTE_NOT_GOVERNED_SKIPPED)   # label only: not a governed character (may show a person)
    assert not notes[0].startswith(IDENTITY_NOTE_SCENERY_SKIPPED)


def test_true_scenery_evidence_keeps_the_scenery_label(monkeypatch):
    calls = []
    monkeypatch.setattr(ip, "enforce_identity_acceptance", _fake_gate_original(calls))
    notes = []
    with cadence_identity_acceptance_scope(depiction="not_governed", notes=notes, scenery=True):
        res = ip.enforce_identity_acceptance("a.png", path_id="V2:main_posts:generate_promo_image_v2")
    assert res.auto_accept_allowed and res.decision == "BYPASS" and calls == []     # same behavior as the not-governed case
    assert notes[0].startswith(IDENTITY_NOTE_SCENERY_SKIPPED)


def test_governed_depiction_keeps_the_image_and_records_a_review_note(monkeypatch):
    calls = []
    monkeypatch.setattr(ip, "enforce_identity_acceptance", _fake_gate_original(calls))
    notes = []
    with cadence_identity_acceptance_scope(depiction="governed", notes=notes):
        res = ip.enforce_identity_acceptance("a.png", path_id="V2:main_posts:generate_promo_image_v2", error_cls=_Block)
    assert res.decision == "FAIL_CLOSED" and res.human_review_required is True  # recorded, not raised
    assert calls and calls[0]["quarantine"] is False  # image stays in place, not moved to *.identity-review.png
    assert notes and notes[0].startswith(IDENTITY_NOTE_REVIEW) and "AUTOMATED_CHECK_FAILED:X" in notes[0]


def test_scope_restores_original_so_non_cadence_paths_stay_fail_closed(monkeypatch):
    calls = []
    original = _fake_gate_original(calls)
    monkeypatch.setattr(ip, "enforce_identity_acceptance", original)
    with cadence_identity_acceptance_scope(depiction="governed", notes=[]):
        assert ip.enforce_identity_acceptance is not original
    assert ip.enforce_identity_acceptance is original
    with pytest.raises(_Block):
        ip.enforce_identity_acceptance("a.png", path_id="V2:x", error_cls=_Block)
    # also restored when the body raises
    with pytest.raises(ValueError):
        with cadence_identity_acceptance_scope(depiction="not_governed", notes=[]):
            raise ValueError("boom")
    assert ip.enforce_identity_acceptance is original


def test_non_identity_errors_inside_scope_still_raise(monkeypatch):
    def original(image_path, *, path_id, error_cls=None, **kwargs):
        raise OSError("disk")
    monkeypatch.setattr(ip, "enforce_identity_acceptance", original)
    with cadence_identity_acceptance_scope(depiction="governed", notes=[]):
        with pytest.raises(OSError):
            ip.enforce_identity_acceptance("a.png", path_id="V2:x")


def _fake_promo(tmp_calls, gate_error_cls=_Block):
    from PIL import Image

    def generate(style, prompt, target, **kwargs):
        tmp_calls.append(kwargs)
        Image.new("RGB", (8, 8)).save(target)
        # what generate_promo_image_v2 does after materializing:
        ip.enforce_identity_acceptance(target, path_id="V2:main_posts:generate_promo_image_v2", error_cls=gate_error_cls)
        return "v2"
    return generate


@pytest.mark.parametrize("depiction,expect_note", [("not_governed", IDENTITY_NOTE_NOT_GOVERNED_SKIPPED), ("governed", IDENTITY_NOTE_REVIEW)])
def test_generate_cadence_still_keeps_image_when_social_approves(tmp_path, monkeypatch, depiction, expect_note):
    monkeypatch.setattr(ip, "enforce_identity_acceptance", _fake_gate_original([]))
    calls, notes = [], []
    out = generate_cadence_still(
        "SF", 117, target=tmp_path / "SF-117-still.png", visual="A sanctuary terrace at night",
        depiction=depiction, generate_promo=_fake_promo(calls), social_approves_identity=True, identity_notes=notes,
    )
    assert out.is_file() and not list(tmp_path.glob("*.identity-review.png"))
    assert notes and notes[0].startswith(expect_note)


def test_generate_cadence_still_fails_closed_when_switch_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ip, "enforce_identity_acceptance", _fake_gate_original([]))
    with pytest.raises(StillGenerationBlocked):
        generate_cadence_still(
            "SF", 117, target=tmp_path / "SF-117-still.png", visual="terrace", depiction="not_governed",
            generate_promo=_fake_promo([]), social_approves_identity=False,
        )


def test_generation_error_and_missing_media_still_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(ip, "enforce_identity_acceptance", _fake_gate_original([]))

    def broken(style, prompt, target, **kwargs):
        raise RuntimeError("V2 image generation failed")

    with pytest.raises(StillGenerationBlocked):
        generate_cadence_still("SF", 117, target=tmp_path / "a.png", visual="v", depiction="not_governed",
                               generate_promo=broken, social_approves_identity=True)

    def writes_nothing(style, prompt, target, **kwargs):
        return "v2"

    with pytest.raises(StillGenerationBlocked):
        generate_cadence_still("SF", 117, target=tmp_path / "b.png", visual="v", depiction="not_governed",
                               generate_promo=writes_nothing, social_approves_identity=True)


def test_native_tiktok_still_is_generated_after_scenery_square_succeeds(tmp_path, monkeypatch):
    """With the identity block gone the square no longer short-circuits the 720x1280 TikTok still."""
    from datetime import date, datetime
    from PIL import Image
    from tools.weekday_cadence import timezone_for
    from tools.weekday_cadence_captions import parse_copy_bank
    from tools.weekday_cadence_config import WeekdayCadenceConfig
    from tools.weekday_cadence_runner import run_cadence
    from tests.test_weekday_cadence_media import BANK_SNIPPET, FakeLease, _records

    monkeypatch.setattr(ip, "enforce_identity_acceptance", _fake_gate_original([]))
    sizes = []

    def promo(style, prompt, target, **kwargs):
        from tools import weekday_cadence_stills as st
        # honor the size override the same way the Main Posts spec does
        from tools import main_posts_pipeline_v2 as mp
        sizes.append(None)
        Image.new("RGB", STILL_SIZE_TIKTOK if getattr(promo, "tiktok", False) else STILL_SIZE_FB_IG).save(target)
        ip.enforce_identity_acceptance(target, path_id="V2:main_posts:generate_promo_image_v2", error_cls=_Block)
        return "v2"

    from tools import weekday_cadence_stills as st

    real = st.generate_cadence_still

    def gen(novel, chapter, size=STILL_SIZE_FB_IG, **kw):
        promo.tiktok = tuple(size) == tuple(STILL_SIZE_TIKTOK)
        return real(novel, chapter, size=size, generate_promo=promo, target=tmp_path / f"{novel}-{chapter}-{size[0]}.png",
                    depiction="not_governed", visual="A snowy hall", social_approves_identity=True, identity_notes=[])

    # tiktok override of the pipeline spec is irrelevant here: the fake promo writes the size itself
    monkeypatch.setattr(st, "override_main_posts_resolution", lambda size: __import__("contextlib").nullcontext())
    cfg = WeekdayCadenceConfig(chapter_pick="newest_live", novels=("EN",))
    from tools.weekday_cadence_posts import ClipResult

    def produce(still, **kwargs):
        path = tmp_path / f"{Path(still).stem}.mp4"
        path.write_bytes(b"mp4")
        return ClipResult(outcome="SOCIAL_READY", backend="wan_22", path=path, frame_count=73,
                          duration_seconds=3.04, width=720, height=1280)

    result = run_cadence(
        target=date(2026, 11, 23), stage="pack", dry_run=False, config=cfg, out_root=tmp_path / "out",
        records=_records(("EN", 140, {"patreonExists": True})),
        now=datetime(2026, 11, 22, 16, 0, tzinfo=timezone_for("America/Phoenix")),
        copy_bank=parse_copy_bank(BANK_SNIPPET), with_media=True, generate_still=gen, produce_clip=produce,
        gpu_lease=FakeLease(), media_port_free=lambda _p: True, media_processes=[], bible_preflight=lambda: None,
    )
    by_id = {i["id"]: i for i in result["items"]}
    assert by_id["EN-facebook"]["status"] == "ready" and by_id["EN-facebook"]["media"]
    assert by_id["EN-x"]["status"] == "ready"