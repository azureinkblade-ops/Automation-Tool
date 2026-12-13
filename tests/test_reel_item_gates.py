"""Reel builder item gates: rejected clip SHA and NEEDS_REVIEW / unreviewed items give REEL_INCOMPLETE with a reason."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.test_build_rotating_reel import NOVELS, write_reel_pack
from tools import build_rotating_reel as reel
from tools import daily_pack_build as dpb
from tools import rejected_clip_shas as rcs


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def edit_manifest(pack: Path, fn, *, reseal: bool = True) -> None:
    manifest = json.loads((pack / "manifest.json").read_text())
    fn(manifest)
    (pack / "manifest.json").write_text(json.dumps(manifest))
    if reseal and (pack / "APPROVED.json").is_file():
        approval = json.loads((pack / "APPROVED.json").read_text())
        approval["manifestSha256"] = sha(pack / "manifest.json")
        (pack / "APPROVED.json").write_text(json.dumps(approval))


def tiktok(manifest: dict, novel: str) -> dict:
    return next(i for i in manifest["items"] if i["id"] == f"{novel}-tiktok")


def collect(pack):
    return reel.collect_reel_inputs(pack, NOVELS, probe=lambda p: 3.1)


def test_rejected_clip_sha_gives_reel_incomplete(tmp_path, monkeypatch):
    pack = write_reel_pack(tmp_path / "2026-12-09", approve=True)
    monkeypatch.setattr(rcs, "REJECTED_CLIP_SHAS", frozenset({sha(pack / "media" / "HP-tiktok.mp4")}))
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert list(info.value.problems) == ["HP"]
    reasons = info.value.problems["HP"]
    assert "REJECTED_CLIP_SHA:HP-tiktok:media/HP-tiktok.mp4" in reasons
    assert any(r.startswith("REJECTED_CLIP_SHA:HP-tiktok.mp4") for r in reasons)
    # the pack itself is still ok at the pack level (item-level only)
    assert dpb.validate_pack(pack, lambda p: 3.1)["ok"] is True


def test_rejected_clip_on_another_novel_names_only_that_novel(tmp_path, monkeypatch, capsys):
    pack = write_reel_pack(tmp_path / "2026-12-09", approve=True)
    monkeypatch.setattr(rcs, "REJECTED_CLIP_SHAS", frozenset({sha(pack / "media" / "SF-tiktok.mp4")}))
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert info.value.problems.keys() == {"SF"}
    assert reel.REEL_INCOMPLETE == "REEL_INCOMPLETE" and reel.EXIT_INCOMPLETE == 3


def test_needs_review_item_is_refused_until_a_sha_bound_review(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-09", approve=True)
    edit_manifest(pack, lambda m: tiktok(m, "HP").update(review_state="NEEDS_REVIEW"))
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert list(info.value.problems) == ["HP"]
    assert "NEEDS_REVIEW:HP-tiktok:media/HP-tiktok.mp4" in info.value.problems["HP"]
    clip_sha = sha(pack / "media" / "HP-tiktok.mp4")
    dpb.write_item_review(pack, {"id": "HP-tiktok", "by": "Social", "when": "2026-12-06T10:00:00-07:00", "verdict": "fail",
                                 "sha256": clip_sha, "media": "media/HP-tiktok.mp4",
                                 "files": [{"media": "media/HP-tiktok.mp4", "sha256": clip_sha}]})
    with pytest.raises(reel.ReelIncomplete):
        collect(pack)  # a failing review does not clear it
    dpb.write_item_review(pack, {"id": "HP-tiktok", "by": "Social", "when": "2026-12-06T10:05:00-07:00", "verdict": "pass",
                                 "sha256": clip_sha, "media": "media/HP-tiktok.mp4",
                                 "files": [{"media": "media/HP-tiktok.mp4", "sha256": clip_sha}]})
    assert [i["novel"] for i in collect(pack)["items"]] == list(NOVELS)


def test_reviewed_item_whose_clip_changed_is_refused(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-09", approve=True)
    edit_manifest(pack, lambda m: tiktok(m, "EN").update(review_state="REVIEWED", reviewed_sha256="0" * 64))
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert any(r.startswith("NEEDS_REVIEW:EN-tiktok") for r in info.value.problems["EN"])
    clip_sha = sha(pack / "media" / "EN-tiktok.mp4")
    edit_manifest(pack, lambda m: tiktok(m, "EN").update(reviewed_sha256=clip_sha))
    assert len(collect(pack)["items"]) == 4


def test_approved_pack_whose_manifest_drifted_is_not_approved(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-09", approve=True)
    edit_manifest(pack, lambda m: m["summary"].update(awaiting_approval=2), reseal=False)
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert set(info.value.problems) == set(NOVELS)
    assert all("ITEM_NOT_APPROVED:APPROVED_MANIFEST_SHA_MISMATCH" in v for v in info.value.problems.values())


def clip_sidecar(pack: Path, novel: str, **over) -> None:
    clip = pack / "media" / f"{novel}-tiktok.mp4"
    data = {"asset_sha256": sha(clip), "backend": "wan_22", "outcome": "SOCIAL_READY",
            "workflow_id": f"rerender-2026-12-09-{novel}"}
    data.update(over)
    (pack / "media" / f"{novel}-tiktok.mp4.clip.json").write_text(json.dumps(data))


def test_replaced_clip_provenance_comes_from_its_sha_bound_sidecar(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-09", approve=True, no_wan_record="HP")
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert "WAN_PROVENANCE_MISSING" in info.value.problems["HP"]
    for bad in ({"asset_sha256": "0" * 64}, {"backend": "svd_xt_1_1"}, {"outcome": "MEDIA_HOLD"},
                {"workflow_id": "rerender-2026-12-09-EN"}):
        clip_sidecar(pack, "HP", **bad)
        with pytest.raises(reel.ReelIncomplete):
            collect(pack)
    clip_sidecar(pack, "HP")
    # a well-formed sidecar alone is never enough (this is also the forged-.clip.json case)
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert "REPLACED_CLIP_NOT_REVIEWED" in info.value.problems["HP"]
    clip_sha = sha(pack / "media" / "HP-tiktok.mp4")
    edit_manifest(pack, lambda m: tiktok(m, "HP").update(review_state="REVIEWED", reviewed_sha256=clip_sha))
    assert len(collect(pack)["items"]) == 4


def test_forged_clip_json_is_rejected_even_when_fields_look_valid(tmp_path):
    """A crafted .clip.json must not satisfy wan provenance without a SHA-bound REVIEWED item."""
    pack = write_reel_pack(tmp_path / "2026-12-09", approve=True, no_wan_record="EN")
    clip = pack / "media" / "EN-tiktok.mp4"
    clip_sidecar(pack, "EN", asset_sha256=sha(clip), backend="wan_22", outcome="SOCIAL_READY",
                 workflow_id="rerender-2026-12-09-EN")
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert "REPLACED_CLIP_NOT_REVIEWED" in info.value.problems["EN"]
    edit_manifest(pack, lambda m: tiktok(m, "EN").update(review_state="REVIEWED", reviewed_sha256=""))
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert "REPLACED_CLIP_NOT_REVIEWED" in info.value.problems["EN"]
    edit_manifest(pack, lambda m: tiktok(m, "EN").update(review_state="REVIEWED", reviewed_sha256="ab" * 32))
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert "REPLACED_CLIP_NOT_REVIEWED" in info.value.problems["EN"]
    edit_manifest(pack, lambda m: tiktok(m, "EN").update(review_state="NEEDS_REVIEW", reviewed_sha256=sha(clip)))
    with pytest.raises(reel.ReelIncomplete) as info:
        collect(pack)
    assert "REPLACED_CLIP_NOT_REVIEWED" in info.value.problems["EN"]
    assert any(r.startswith("NEEDS_REVIEW:EN-tiktok") for r in info.value.problems["EN"])


def test_check_reel_postable_fails_closed_without_sources(tmp_path):
    work = tmp_path / "reel" / "work"
    work.mkdir(parents=True)
    (work / "reel-result.json").write_text(json.dumps({
        "ok": True, "date": "2026-12-07", "pack": str(tmp_path / "2026-12-07"), "novels": ["EN", "HP", "HA", "SF"],
    }))
    report = reel.check_reel_postable(tmp_path / "reel")
    assert report["postable"] is False
    assert reel.REEL_PROVENANCE_MISSING in report["reasons"]
    assert reel.check_reel_postable(tmp_path / "missing")["reasons"] == [reel.REEL_PROVENANCE_MISSING]


def test_check_reel_postable_rechecks_rejected_sha_and_review_state(tmp_path, monkeypatch):
    pack = write_reel_pack(tmp_path / "2026-12-07", approve=True)
    inputs = collect(pack)
    sources = [{"item_id": it["item_id"], "date": "2026-12-07", "sha256": it["clip_sha256"],
                "novel": it["novel"], "clip": str(it["clip"]), "pack": str(pack)} for it in inputs["items"]]
    work = tmp_path / "scratch" / "work"
    work.mkdir(parents=True)
    mp4 = tmp_path / "scratch" / "reel-2026-12-07.mp4"
    mp4.write_bytes(b"reel-bytes")
    reel_sha = sha(mp4)
    (work / "reel-result.json").write_text(json.dumps({
        "ok": True, "date": "2026-12-07", "pack": str(pack), "out": str(mp4),
        "reel_sha256": reel_sha, "sources": sources,
    }))
    ok = reel.check_reel_postable(tmp_path / "scratch")
    assert ok["postable"] is True and ok["reasons"] == []
    mp4.write_bytes(b"reel-bytes-changed")
    sha_bad = reel.check_reel_postable(tmp_path / "scratch")
    assert sha_bad["postable"] is False
    assert any(r.startswith(reel.REEL_SHA_MISMATCH) for r in sha_bad["reasons"])
    mp4.write_bytes(b"reel-bytes")
    slim = [s for s in sources if s["novel"] != "SF"]
    (work / "reel-result.json").write_text(json.dumps({
        "ok": True, "date": "2026-12-07", "pack": str(pack), "out": str(mp4),
        "reel_sha256": reel_sha, "sources": slim,
    }))
    incomplete = reel.check_reel_postable(tmp_path / "scratch")
    assert incomplete["postable"] is False
    assert any(r.startswith(reel.REEL_SOURCES_INCOMPLETE) and "SF" in r for r in incomplete["reasons"])
    (work / "reel-result.json").write_text(json.dumps({
        "ok": True, "date": "2026-12-07", "pack": str(pack), "out": str(mp4),
        "reel_sha256": reel_sha, "sources": sources,
    }))
    monkeypatch.setattr(rcs, "REJECTED_CLIP_SHAS", frozenset({sources[1]["sha256"]}))
    bad = reel.check_reel_postable(tmp_path / "scratch")
    assert bad["postable"] is False
    assert any(r.startswith("REJECTED_CLIP_SHA:HP-tiktok") for r in bad["reasons"])
    monkeypatch.undo()
    edit_manifest(pack, lambda m: tiktok(m, "HA").update(review_state="NEEDS_REVIEW"))
    pending = reel.check_reel_postable(tmp_path / "scratch")
    assert pending["postable"] is False
    assert any(r.startswith("NEEDS_REVIEW:HA-tiktok") for r in pending["reasons"])
    edit_manifest(pack, lambda m: tiktok(m, "HA").pop("review_state", None))
    (pack / "media" / "HA-tiktok.mp4").write_bytes(b"not-the-original-clip-bytes")
    swapped = reel.check_reel_postable(tmp_path / "scratch")
    assert swapped["postable"] is False
    assert any(r.startswith("REEL_SOURCE_SHA_MISMATCH:HA-tiktok") for r in swapped["reasons"])


def test_collect_records_clip_sha_for_reel_result(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07")
    inputs = collect(pack)
    assert [it["item_id"] for it in inputs["items"]] == ["EN-tiktok", "HP-tiktok", "HA-tiktok", "SF-tiktok"]
    for it in inputs["items"]:
        assert it["clip_sha256"] == sha(it["clip"]) and len(it["clip_sha256"]) == 64



def _write_reel_result(tmp_path, pack, sources):
    work = tmp_path / "scratch" / "work"
    work.mkdir(parents=True, exist_ok=True)
    mp4 = tmp_path / "scratch" / "reel-2026-12-07.mp4"
    mp4.write_bytes(b"reel-bytes")
    (work / "reel-result.json").write_text(json.dumps({
        "ok": True, "date": "2026-12-07", "pack": str(pack), "out": str(mp4),
        "reel_sha256": sha(mp4), "sources": sources,
    }))
    return tmp_path / "scratch"


def _sources(pack):
    inputs = collect(pack)
    return [{"item_id": it["item_id"], "date": "2026-12-07", "sha256": it["clip_sha256"],
             "novel": it["novel"], "clip": str(it["clip"]), "pack": str(pack)} for it in inputs["items"]]


def test_check_reel_postable_requires_approval_gate_not_validate_pack(tmp_path, monkeypatch):
    pack = write_reel_pack(tmp_path / "2026-12-07", approve=True)
    scratch = _write_reel_result(tmp_path, pack, _sources(pack))
    assert reel.check_reel_postable(scratch)["postable"] is True
    # validate_pack still reports every item postable, but the approval gate says none are.
    monkeypatch.setattr(reel, "postable_items", lambda _pack: [])
    gated = reel.check_reel_postable(scratch)
    assert gated["postable"] is False
    assert all(any(r for r in s["reasons"]) for s in gated["sources"])


def test_check_reel_postable_ignores_validate_pack_postable_items(tmp_path, monkeypatch):
    pack = write_reel_pack(tmp_path / "2026-12-07", approve=True)
    scratch = _write_reel_result(tmp_path, pack, _sources(pack))
    real_validate = reel.validate_pack
    def validate_says_all_ok(p):
        out = dict(real_validate(p))
        out["postableItems"] = [f"{n}-tiktok" for n in ("EN", "HP", "HA", "SF")]
        return out
    monkeypatch.setattr(reel, "validate_pack", validate_says_all_ok)
    monkeypatch.setattr(reel, "postable_items", lambda _pack: ["EN-tiktok", "HP-tiktok", "HA-tiktok"])
    report = reel.check_reel_postable(scratch)
    assert report["postable"] is False
    sf = next(s for s in report["sources"] if s["item_id"] == "SF-tiktok")
    assert sf["reasons"]


def test_check_reel_postable_novel_comes_from_item_id_not_label(tmp_path):
    pack = write_reel_pack(tmp_path / "2026-12-07", approve=True)
    sources = _sources(pack)
    # Every label claims EN; item ids still cover all four novels -> complete.
    relabelled = [dict(s, novel="EN") for s in sources]
    scratch = _write_reel_result(tmp_path, pack, relabelled)
    assert not any(r.startswith(reel.REEL_SOURCES_INCOMPLETE) for r in reel.check_reel_postable(scratch)["reasons"])
    # Drop SF by item id but keep an "SF" label on another source -> still incomplete.
    no_sf = [s for s in sources if not s["item_id"].startswith("SF-")]
    no_sf[0] = dict(no_sf[0], novel="SF")
    scratch2 = _write_reel_result(tmp_path / "b", pack, no_sf)
    report = reel.check_reel_postable(scratch2)
    assert any(r.startswith(reel.REEL_SOURCES_INCOMPLETE) and "SF" in r for r in report["reasons"])


def test_reel_source_novel_helper():
    assert reel.reel_source_novel({"item_id": "hp-tiktok", "novel": "EN"}) == "HP"
    assert reel.reel_source_novel({"item": "SF-reel"}) == "SF"
    assert reel.reel_source_novel({"item_id": "XX-tiktok", "novel": "EN"}) == ""
    assert reel.reel_source_novel({"novel": "EN"}) == ""
