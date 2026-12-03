"""Social approves governed-character and Gray media itself (switch default ON).

Governed (Kai, Kael, Liang, Jarek) and Gray-hand items go to ready, not
IDENTITY_AWAITING_APPROVAL. Missing/broken media and unknown depiction evidence still hold.
The legacy hold-for-David mode (social_approves_identity=False) stays covered by
test_weekday_cadence_holds.py / _media.py / _preflight_reasons.py.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from tools.weekday_cadence import (
    CadenceItem,
    apply_depiction_gate,
    apply_gray_look_hold,
    approval_deadline_for,
    timezone_for,
)
from tools.weekday_cadence_captions import load_copy_bank, parse_copy_bank
from tools.weekday_cadence_config import (
    HOLD_GRAY_LOOK_UNDECIDED,
    SOCIAL_APPROVES_IDENTITY_ENV,
    WeekdayCadenceConfig,
)
from tools.weekday_cadence_posts import ClipResult
from tools.weekday_cadence_runner import run_cadence
from tests.test_weekday_cadence_media import BANK_SNIPPET, FakeLease, _records

TZ = timezone_for("America/Phoenix")


def _item(**kw) -> CadenceItem:
    data = dict(
        id="SF-facebook", platform="facebook", novel="SF", source_chapter=117, source_platform="patreon",
        caption="c", media=[], status="ready", hold_reason=None, posted_url="", posted_at="",
        visual="Gray's marked hand with the lock", depiction="governed",
    )
    data.update(kw)
    return CadenceItem(**data)


def test_switch_defaults_on_and_env_turns_it_off(monkeypatch):
    monkeypatch.delenv(SOCIAL_APPROVES_IDENTITY_ENV, raising=False)
    assert WeekdayCadenceConfig().social_approves_identity is True
    assert WeekdayCadenceConfig().to_dict()["social_approves_identity"] is True
    monkeypatch.setenv(SOCIAL_APPROVES_IDENTITY_ENV, "0")
    assert WeekdayCadenceConfig().social_approves_identity is False
    assert WeekdayCadenceConfig(social_approves_identity=True).social_approves_identity is True


def test_governed_item_is_ready_when_social_approves():
    deadline = approval_deadline_for("2026-11-23", WeekdayCadenceConfig())
    now = datetime(2026, 11, 22, 16, 0, tzinfo=TZ)
    item = apply_depiction_gate(_item(), approved=False, now=now, deadline=deadline, social_approves_identity=True)
    assert item.status == "ready" and not item.hold_reason
    held = apply_depiction_gate(_item(), approved=False, now=now, deadline=deadline, social_approves_identity=False)
    assert held.status == "awaiting_approval" and held.hold_reason == "IDENTITY_AWAITING_APPROVAL"


def test_unknown_depiction_and_held_media_still_hold():
    deadline = approval_deadline_for("2026-11-23", WeekdayCadenceConfig())
    now = datetime(2026, 11, 22, 16, 0, tzinfo=TZ)
    unknown = apply_depiction_gate(
        _item(depiction="unknown"), approved=False, now=now, deadline=deadline, social_approves_identity=True
    )
    assert unknown.status == "awaiting_approval" and unknown.hold_reason == "NO_STRUCTURED_DEPICTION_EVIDENCE"
    media_hold = apply_depiction_gate(
        _item(status="held", hold_reason="MEDIA_REQUIRED_MISSING"),
        approved=False, now=now, deadline=deadline, social_approves_identity=True,
    )
    assert media_hold.status == "held" and media_hold.hold_reason == "MEDIA_REQUIRED_MISSING"


def test_gray_hand_not_held_when_social_approves():
    assert apply_gray_look_hold(_item(), social_approves_identity=True).status == "ready"
    legacy = apply_gray_look_hold(_item(), social_approves_identity=False)
    assert legacy.status == "awaiting_approval" and legacy.hold_reason == HOLD_GRAY_LOOK_UNDECIDED


def _png_generate(tmp_path):
    from PIL import Image
    from tools.weekday_cadence_stills import STILL_SIZE_FB_IG, STILL_SIZE_TIKTOK

    made = []

    def generate(novel, chapter, size=STILL_SIZE_FB_IG):
        made.append((novel, chapter))
        path = tmp_path / f"{novel}-{chapter}-{size[0]}.png"
        Image.new("RGB", tuple(size), (16, 32, 48)).save(path)
        return path

    def produce(still, **kwargs):
        path = tmp_path / f"{Path(still).stem}.mp4"
        path.write_bytes(b"mp4")
        return ClipResult(outcome="SOCIAL_READY", backend="wan_22", path=path, frame_count=73,
                          duration_seconds=3.04, width=720, height=1280)

    return generate, produce, made


def test_run_cadence_default_governed_with_media_is_ready(tmp_path, monkeypatch):
    monkeypatch.delenv(SOCIAL_APPROVES_IDENTITY_ENV, raising=False)
    generate, produce, _made = _png_generate(tmp_path)
    cfg = WeekdayCadenceConfig(chapter_pick="newest_live", novels=("EN", "HP", "HA", "SF"))
    result = run_cadence(
        target=date(2026, 11, 23), stage="pack", dry_run=False, config=cfg, out_root=tmp_path / "out",
        records=_records(("EN", 140, {"patreonExists": True}), ("SF", 126, {"patreonExists": True}),
                         ("HA", 99, {"patreonExists": True}), ("HP", 148, {"patreonExists": True})),
        now=datetime(2026, 11, 22, 16, 0, tzinfo=TZ), copy_bank=parse_copy_bank(BANK_SNIPPET),
        with_media=True, generate_still=generate, produce_clip=produce, gpu_lease=FakeLease(),
        media_port_free=lambda _p: True, media_processes=[], bible_preflight=lambda: None,
    )
    by_id = {i["id"]: i for i in result["items"]}
    en_fb = by_id["EN-facebook"]
    assert en_fb["depiction"] == "governed"
    assert en_fb["status"] == "ready" and not en_fb["hold_reason"] and en_fb["media"]
    assert by_id["EN-x"]["status"] == "ready" and not by_id["EN-x"]["hold_reason"]
    assert by_id["HP-facebook"]["depiction"] == "unknown" and by_id["HP-facebook"]["status"] == "awaiting_approval"
    assert not [i for i in result["items"] if i.get("hold_reason") == "IDENTITY_AWAITING_APPROVAL"]


def test_run_cadence_default_gray_items_generate_and_are_not_held(tmp_path, monkeypatch):
    monkeypatch.delenv(SOCIAL_APPROVES_IDENTITY_ENV, raising=False)
    generate, produce, made = _png_generate(tmp_path)
    cfg = WeekdayCadenceConfig(chapter_pick="bank_day", novels=("SF",), bank_day_start=date(2026, 11, 23))
    result = run_cadence(
        target=date(2026, 11, 24), stage="pack", dry_run=False, config=cfg, out_root=tmp_path / "out",
        records=_records(("SF", 117, {"patreonExists": True}), ("SF", 124, {"patreonExists": True})),
        now=datetime(2026, 11, 23, 16, 0, tzinfo=TZ),
        copy_bank=load_copy_bank(Path("daily-social/copy-bank/weekday-bank-v1.md")),
        with_media=True, generate_still=generate, produce_clip=produce, gpu_lease=FakeLease(),
        media_port_free=lambda _p: True, media_processes=[], bible_preflight=lambda: None,
    )
    assert not [i for i in result["items"] if i.get("hold_reason") == HOLD_GRAY_LOOK_UNDECIDED]
    assert ("SF", 117) in made
    sf = {i["id"]: i for i in result["items"]}
    assert sf["SF-facebook"]["source_chapter"] == 117 and sf["SF-facebook"]["media"]
    assert sf["SF-x"]["status"] == "ready"