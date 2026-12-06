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
    assert len(collect(pack)["items"]) == 4