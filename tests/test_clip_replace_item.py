"""Clip --replace-item on an approved pack, item-level rejected/NEEDS_REVIEW in validate_pack, review + re-seal (no GPU, no ffprobe)."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_daily_pack_build import Clock, Runner, fake_git, write_pack
from tools import daily_pack_build as dpb
from tools import rejected_clip_shas as rcs

DATE = "2026-12-08"
OLD_CLIP = b"mp4-5.0"


@pytest.fixture
def env(tmp_path):
    (tmp_path / "grok-jobs").mkdir()
    (tmp_path / "daily-social").mkdir()
    clock = Clock()
    sizes: dict[str, tuple[int, int]] = {}

    def make(runner=None):
        return dpb.PackBuilder(tmp_path, now=clock.now, sleep=clock.sleep, run_runner=runner or Runner(),
                               probe_duration=lambda p: float(p.read_bytes().split(b"-")[1]),
                               probe_size=lambda p: sizes.get(p.name, (1080, 1920)),
                               git=fake_git(), alive=lambda pid: False)

    return tmp_path, make, sizes


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_pack(root: Path, b, *, approve: bool = True) -> Path:
    live = root / "daily-social" / DATE
    write_pack(live, DATE)
    manifest = json.loads((live / "manifest.json").read_text())
    manifest["items"][0]["depiction"] = "not_governed"  # structured intent: preserve_frame
    (live / "manifest.json").write_text(json.dumps(manifest))
    if approve:
        assert b.approve(DATE, "Social") == 0
    return live


def make_clip(root: Path, name="new.mp4", seconds=6.0, *, sidecar=True, **override) -> Path:
    folder = root / "incoming"
    folder.mkdir(exist_ok=True)
    clip = folder / name
    clip.write_bytes(b"mp4-" + str(seconds).encode() + b"-" + name.encode())
    if sidecar:
        data = {"schema": 1, "date": DATE, "item_id": "a", "source_character_intent": "not_governed",
                "CHARACTER_ID": "n/a", "character_id": "n/a", "asset_role": "", "depicted_characters": [],
                "prompt_profile": "preserve_frame", "asset_sha256": sha(clip.read_bytes()), "backend": "wan_22",
                "outcome": "SOCIAL_READY", "workflow_id": f"rerender-{DATE}-A"}
        data.update(override)
        (folder / (name + ".clip.json")).write_text(json.dumps(data))
    return clip


def last(root: Path) -> dict:
    return json.loads((root / "grok-jobs" / "daily_pack_build_log.json").read_text())["entries"][-1]


def manifest_of(live: Path) -> dict:
    return json.loads((live / "manifest.json").read_text())


def item(live: Path, item_id="a") -> dict:
    return next(i for i in manifest_of(live)["items"] if i["id"] == item_id)


def approval_of(live: Path) -> dict:
    return json.loads((live / "APPROVED.json").read_text())


def reject(monkeypatch, *shas: str) -> None:
    monkeypatch.setattr(rcs, "REJECTED_CLIP_SHAS", frozenset(shas))


# ---------------------------------------------------------------- validate_pack: rejected SHA is item-level
def test_rejected_sha_is_item_level_and_does_not_flip_pack_status(env, monkeypatch):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    reject(monkeypatch, sha(OLD_CLIP))
    check = dpb.validate_pack(live, b.probe)
    assert check["ok"] is True and check["reasons"] == []
    assert [r["id"] for r in check["rejectedItems"]] == ["a"]
    assert check["blockedItems"] == ["a"]
    assert check["itemStatus"]["a"]["ok"] is False and check["itemStatus"]["b"]["ok"] is True
    assert check["itemStatus"]["a"]["reasons"] == ["REJECTED_CLIP_SHA:a:media/clip.mp4"]
    # what the 9:00 run / status reads is unchanged: approved pack still matches its marker, nothing to rebuild
    assert dpb.approval_problems(live, dpb.read_approval(live), b.probe) == []
    assert b.classify_pack(DATE) == ("passing", [])
    status = b.refresh_status()
    assert DATE not in status["missingDates"] and status["approvedFailedValidation"] == []
    assert status["itemFlags"] == {DATE: {"rejected": ["a"], "needsReview": []}}
    assert b.run(dates=[DATE]) == 0
    assert last(root)["results"][0]["result"] == "skipped_approved"


def test_strict_rejected_fails_the_pack_for_builds_and_new_approvals(env, monkeypatch):
    root, make, _ = env
    b = make()
    live = make_pack(root, b, approve=False)
    reject(monkeypatch, sha(OLD_CLIP))
    assert dpb.validate_pack(live, b.probe, strict_rejected=True)["ok"] is False
    assert "REJECTED_CLIP_SHA:a:media/clip.mp4" in dpb.validate_pack(live, b.probe, strict_rejected=True)["reasons"]
    assert b.approve(DATE, "Social") == 1
    assert "REJECTED_CLIP_SHA:a:media/clip.mp4" in " ".join(last(root)["reasons"])
    assert not (live / "APPROVED.json").exists()


def test_a_build_that_produces_a_rejected_clip_is_not_swapped_in(env, monkeypatch):
    root, make, _ = env
    reject(monkeypatch, sha(OLD_CLIP))
    b = make()
    assert b.run(dates=["2026-12-09"]) == 1
    result = last(root)["results"][0]
    assert result["result"] == "partial" and any(r.startswith("REJECTED_CLIP_SHA") for r in result["reasons"])
    assert not (root / "daily-social" / "2026-12-09").exists()


# ---------------------------------------------------------------- clip replace on an approved pack
def test_replace_clip_on_approved_pack_marks_only_that_item_and_reseals(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    before_manifest = (live / "manifest.json").read_bytes()
    before_approved = (live / "APPROVED.json").read_bytes()
    other = item(live, "b")
    clip = make_clip(root)
    assert b.replace_item(DATE, "a", clip, "Research") == 0
    rec = last(root)
    assert rec["result"] == "replaced_clip" and rec["approvalResealed"] is True and rec["needsReview"] == "a"
    assert (live / "media" / "clip.mp4").read_bytes() == clip.read_bytes()
    assert (live / "media" / "clip.mp4.clip.json").is_file()
    new_item = item(live, "a")
    assert new_item["review_state"] == "NEEDS_REVIEW"
    assert new_item["clip_replaced"]["previous_sha256"] == sha(OLD_CLIP)
    assert new_item["clip_replaced"]["new_sha256"] == sha(clip.read_bytes())
    assert "review_state" not in item(live, "b") and item(live, "b") == other  # only that item changed
    # the pack stays approved: marker re-sealed to the new manifest, old marker values kept in history
    approval = approval_of(live)
    assert approval["manifestSha256"] == sha((live / "manifest.json").read_bytes()) != sha(before_manifest)
    assert approval["resealed"][-1]["previousManifestSha256"] == sha(before_manifest)
    assert dpb.approval_problems(live, dpb.read_approval(live), b.probe) == []
    check = dpb.validate_pack(live, b.probe)
    assert check["ok"] is True
    assert [r["id"] for r in check["needsReviewItems"]] == ["a"] and check["blockedItems"] == ["a"]
    assert check["itemStatus"]["b"]["ok"] is True
    assert b.refresh_status()["itemFlags"] == {DATE: {"rejected": [], "needsReview": ["a"]}}
    # a backup of the old item + a restore script exist
    backup = Path(rec["backupDir"])
    assert (backup / "pack" / "media" / "clip.mp4").read_bytes() == OLD_CLIP
    assert (backup / "pack" / "manifest.json").read_bytes() == before_manifest
    assert (backup / "pack" / "APPROVED.json").read_bytes() == before_approved
    assert (backup / "RESTORE.ps1").is_file() and Path(rec["restoreScript"]) == backup / "RESTORE.ps1"


def test_needs_review_blocks_approve_until_a_sha_bound_review(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    assert b.replace_item(DATE, "a", make_clip(root), "Research") == 0
    assert b.approve(DATE, "Social") == 1
    assert "IDENTITY_REVIEW_REQUIRED" in last(root)["reasons"]
    assert any(r.startswith("IDENTITY_NEEDS_REVIEW:a:") for r in last(root)["reasons"])
    # a sidecar or note can never clear it
    assert dpb.identity_issues(live)[0]


def test_review_clears_item_and_reseals_with_backup(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    clip = make_clip(root)
    assert b.replace_item(DATE, "a", clip, "Research") == 0
    sealed_after_replace = approval_of(live)["manifestSha256"]
    # a failing review leaves it blocked
    assert b.review_item(DATE, "a", "Social", verdict="fail") == 0
    assert dpb.validate_pack(live, b.probe)["blockedItems"] == ["a"]
    assert item(live)["review_state"] == "NEEDS_REVIEW"
    assert b.review_item(DATE, "a", "Social") == 0
    assert last(root)["review"]["clipReview"]["approvalResealed"] is True
    reviewed = item(live)
    assert reviewed["review_state"] == "REVIEWED" and reviewed["reviewed_by"] == "Social"
    assert reviewed["reviewed_sha256"] == sha(clip.read_bytes())
    approval = approval_of(live)
    assert approval["manifestSha256"] == sha((live / "manifest.json").read_bytes()) != sealed_after_replace
    assert len(approval["resealed"]) == 2
    assert dpb.approval_problems(live, dpb.read_approval(live), b.probe) == []
    check = dpb.validate_pack(live, b.probe)
    assert check["ok"] and check["blockedItems"] == [] and check["needsReviewItems"] == []
    backups = sorted(p.name for p in (root / "backups" / "pack-clip-replace").iterdir())
    assert any(n.endswith("clipreplace") for n in backups) and any(n.endswith("clipreview") for n in backups)
    review_backup = next(p for p in (root / "backups" / "pack-clip-replace").iterdir() if p.name.endswith("clipreview"))
    assert json.loads((review_backup / "pack" / "APPROVED.json").read_text())["manifestSha256"] == sealed_after_replace
    # the review is bound to that sha: swap in another clip by hand and the item is blocked again
    (live / "media" / "clip.mp4").write_bytes(b"mp4-7.0-hand-swapped")
    assert dpb.validate_pack(live, b.probe)["blockedItems"] == ["a"]


def test_approve_with_reviewed_items_clears_and_reseals(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    assert b.replace_item(DATE, "a", make_clip(root), "Research") == 0
    assert b.approve(DATE, "Social", reviewed_items=["a"]) == 0
    assert item(live)["review_state"] == "REVIEWED"
    assert approval_of(live)["manifestSha256"] == sha((live / "manifest.json").read_bytes())
    assert dpb.validate_pack(live, b.probe)["blockedItems"] == []


def test_a_second_replacement_needs_a_fresh_review(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    assert b.replace_item(DATE, "a", make_clip(root, "one.mp4"), "Research") == 0
    assert b.review_item(DATE, "a", "Social") == 0
    assert b.replace_item(DATE, "a", make_clip(root, "two.mp4", seconds=7.0), "Research") == 0
    check = dpb.validate_pack(live, b.probe)
    assert check["blockedItems"] == ["a"] and item(live)["review_state"] == "NEEDS_REVIEW"
    assert "reviewed_sha256" not in item(live)  # the earlier review was bound to the first clip


def test_replace_clip_on_unapproved_pack_flags_item_without_a_marker(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b, approve=False)
    assert b.replace_item(DATE, "a", make_clip(root), "Research") == 0
    assert last(root)["approvalResealed"] is False and not (live / "APPROVED.json").exists()
    assert dpb.validate_pack(live, b.probe)["blockedItems"] == ["a"]


@pytest.mark.parametrize("label,kwargs,expect", [
    ("too_short", {"seconds": 1.0}, "CLIP_TOO_SHORT"),
    ("no_sidecar", {"sidecar": False}, "CLIP_SIDECAR_MISSING"),
    ("character_profile", {"character_id": "EN-1", "CHARACTER_ID": "EN-1", "prompt_profile": "static_subject"},
     "CLIP_PROFILE_MISMATCH:sidecar=static_subject:item=preserve_frame"),
    ("declared_profile_wrong", {"prompt_profile": "static_subject"}, "CLIP_SIDECAR_PROFILE_FIELD_MISMATCH"),
    ("no_declared_profile", {"prompt_profile": ""}, "CLIP_SIDECAR_PROFILE_MISSING"),
    ("no_intent", {"source_character_intent": "", "CHARACTER_ID": "", "character_id": ""}, "CLIP_SIDECAR_INTENT_MISSING"),
    ("sidecar_sha", {"asset_sha256": "ab" * 32}, "CLIP_SIDECAR_SHA_MISMATCH"),
    ("wrong_item", {"item_id": "b"}, "CLIP_SIDECAR_WRONG_ITEM_ID"),
    ("wrong_date", {"date": "2026-12-09"}, "CLIP_SIDECAR_WRONG_DATE"),
])
def test_replace_clip_refusals_leave_the_pack_untouched(env, label, kwargs, expect):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    digest = dpb.pack_files_digest(live)
    assert b.replace_item(DATE, "a", make_clip(root, **kwargs), "Research") == 1
    assert expect in " ".join(last(root)["reasons"]), last(root)["reasons"]
    assert dpb.pack_files_digest(live) == digest
    assert not (root / "backups").exists()


def test_replace_clip_refuses_wrong_size_rejected_sha_and_unchanged(env, monkeypatch):
    root, make, sizes = env
    b = make()
    live = make_pack(root, b)
    digest = dpb.pack_files_digest(live)
    sizes["wide.mp4"] = (1920, 1080)
    assert b.replace_item(DATE, "a", make_clip(root, "wide.mp4"), "Research") == 1
    assert "CLIP_SIZE_MISMATCH:got=1920x1080:want=1080x1920" in last(root)["reasons"]
    sizes["none.mp4"] = None
    assert b.replace_item(DATE, "a", make_clip(root, "none.mp4"), "Research") == 1
    assert "CLIP_SIZE_PROBE_FAILED" in last(root)["reasons"]
    bad = make_clip(root, "bad.mp4")
    reject(monkeypatch, sha(bad.read_bytes()))
    assert b.replace_item(DATE, "a", bad, "Research") == 1
    assert any(r.startswith("REJECTED_CLIP_SHA:" + sha(bad.read_bytes())) for r in last(root)["reasons"])
    same = make_clip(root, "same.mp4", sidecar=False)
    same.write_bytes(OLD_CLIP)
    (same.parent / "same.mp4.clip.json").write_text(json.dumps({
        "source_character_intent": "not_governed", "CHARACTER_ID": "n/a", "prompt_profile": "preserve_frame",
        "asset_sha256": sha(OLD_CLIP)}))
    reject(monkeypatch)  # nothing rejected
    assert b.replace_item(DATE, "a", same, "Research") == 1
    assert "CLIP_UNCHANGED_SAME_SHA" in last(root)["reasons"]
    assert dpb.pack_files_digest(live) == digest


def test_pack_clip_spec_comes_from_the_manifest(env):
    root, make, sizes = env
    b = make()
    live = make_pack(root, b, approve=False)
    manifest = manifest_of(live)
    manifest["config"] = {"clip_width": 720, "clip_height": 1280}
    (live / "manifest.json").write_text(json.dumps(manifest))
    sizes["new.mp4"] = (720, 1280)
    assert b.replace_item(DATE, "a", make_clip(root), "Research") == 0
    assert dpb.pack_clip_spec({"clipSpec": {"width": 540, "height": 960}}) == (540, 960)
    assert dpb.pack_clip_spec({}) == (1080, 1920)


def test_replace_clip_refuses_wrong_items_missing_sources_and_drifted_approval(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    clip = make_clip(root)
    assert b.replace_item(DATE, "b", clip, "Research") == 1  # b has only a still
    assert "ITEM_HAS_NO_CLIP:b" in last(root)["reasons"]
    assert b.replace_item(DATE, "zzz", clip, "Research") == 1
    assert "ITEM_NOT_FOUND:zzz" in last(root)["reasons"]
    assert b.replace_item(DATE, "a", root / "incoming" / "missing.mp4", "Research") == 1
    assert any(r.startswith("SOURCE_MISSING") for r in last(root)["reasons"])
    assert b.replace_item("2026-12-30", "a", clip, "Research") == 1
    assert "PACK_MISSING" in last(root)["reasons"]
    # manifest edited after approval: approval no longer matches, so a replace is refused (nothing is silently re-sealed)
    manifest = manifest_of(live)
    manifest["summary"]["awaiting_approval"] = 3
    (live / "manifest.json").write_text(json.dumps(manifest))
    digest = dpb.pack_files_digest(live)
    assert b.replace_item(DATE, "a", clip, "Research") == 1
    assert any(r.startswith("APPROVED_MANIFEST_SHA_MISMATCH") for r in last(root)["reasons"])
    assert dpb.pack_files_digest(live) == digest


def test_failed_reseal_rolls_everything_back(env, monkeypatch):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    digest = dpb.pack_files_digest(live)

    def boom(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(dpb.PackBuilder, "_reseal", boom)
    assert b.replace_item(DATE, "a", make_clip(root), "Research") == 1
    assert "SWAP_FAILED_ROLLED_BACK:disk full" in last(root)["reasons"]
    assert dpb.pack_files_digest(live) == digest
    assert not (live / "media" / "clip.mp4.clip.json").exists()
    assert not list((live / "media").glob("*.new-*"))


@pytest.mark.skipif(not shutil.which("powershell"), reason="needs Windows PowerShell")
def test_restore_script_puts_the_old_item_back(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    digest = dpb.pack_files_digest(live)
    assert b.replace_item(DATE, "a", make_clip(root), "Research") == 0
    assert dpb.pack_files_digest(live) != digest
    done = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", last(root)["restoreScript"]],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert dpb.pack_files_digest(live) == digest
    assert not (live / "media" / "clip.mp4.clip.json").exists()


def test_still_replace_is_still_refused_on_an_approved_pack(env):
    root, make, _ = env
    b = make()
    make_pack(root, b)
    still = root / "incoming" / "x.png"
    still.parent.mkdir(exist_ok=True)
    still.write_bytes(b"png")
    assert b.replace_item(DATE, "a", still, "Research") == 1
    assert "PACK_IS_APPROVED" in " ".join(last(root)["reasons"])

def test_rerender_output_is_accepted_by_replace_item_end_to_end(env):
    """tools/rerender_pack_clip writes <mp4> + <mp4>.clip.json that --replace-item accepts (produce_chapter_clip is faked)."""
    from types import SimpleNamespace

    from tools import rerender_pack_clip as rr

    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    manifest = manifest_of(live)
    manifest["items"][0]["id"] = "EN-tiktok"
    (live / "manifest.json").write_text(json.dumps(manifest))
    shutil.copy(live / "media" / "EN-still.png", live / "media" / "EN-tiktok.png")
    approval = approval_of(live)
    approval["manifestSha256"] = sha((live / "manifest.json").read_bytes())
    (live / "APPROVED.json").write_text(json.dumps(approval))
    out_root = root / "rerender"

    def fake_produce(still, **kwargs):
        assert kwargs["force"] is True
        clip = Path(still).parent / "raw.mp4"
        clip.write_bytes(b"mp4-6.0-rerendered")
        return SimpleNamespace(outcome="SOCIAL_READY", hold_reason=None, asset_path=str(clip), asset_sha256=sha(clip.read_bytes()),
                               backend_used="wan_22", workflow_id=kwargs["workflow_id"], source_image_sha256="ab" * 32,
                               reused_existing=False)

    result = rr.run_rerender(DATE, "EN", social_root=root / "daily-social", output_root=out_root, produce=fake_produce)
    assert result["created"] is True and result["clip"].endswith(f"{DATE}-EN-tiktok.mp4")
    assert "--replace-item" in result["replace_item_command"] and result["clip"] in result["replace_item_command"]
    assert "--review" in result["review_command"]
    side = json.loads(Path(result["clip"] + ".clip.json").read_text())
    assert side["prompt_profile"] == "preserve_frame" and side["asset_sha256"] == sha(Path(result["clip"]).read_bytes())
    assert b.replace_item(DATE, "EN-tiktok", Path(result["clip"]), "Research") == 0, last(root)["reasons"]
    assert item(live, "EN-tiktok")["review_state"] == "NEEDS_REVIEW"


def test_postable_is_item_level_and_stills_stay_postable(env, monkeypatch):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    reject(monkeypatch, sha(OLD_CLIP))
    check = dpb.validate_pack(live, b.probe)
    assert check["ok"] is True
    assert check["itemStatus"]["a"]["postable"] is False
    assert check["itemStatus"]["b"]["postable"] is True
    assert check["postableItems"] == ["b"]
    assert dpb.postable_items(live, b.probe) == ["b"]
    status = b.refresh_status()
    assert status["postableItems"][DATE] == ["b"]
    # missing file is not postable, and does not get invented as postable
    (live / "media" / "EN-still-src.png").unlink()  # item b
    check = dpb.validate_pack(live, b.probe)
    assert check["itemStatus"]["b"]["postable"] is False
    assert "MEDIA_MISSING:b:media/EN-still-src.png" in check["itemStatus"]["b"]["reasons"]
    assert "b" not in dpb.postable_items(live, b.probe)
    assert dpb.postable_items(root / "no-such-pack") == []


def test_reviewed_with_empty_or_missing_sha_is_not_postable(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    manifest = manifest_of(live)
    item(live)  # ensure helper imported path works
    for it in manifest["items"]:
        if it["id"] == "a":
            it["review_state"] = "REVIEWED"
            it.pop("reviewed_sha256", None)
    (live / "manifest.json").write_text(json.dumps(manifest))
    approval = approval_of(live)
    approval["manifestSha256"] = sha((live / "manifest.json").read_bytes())
    (live / "APPROVED.json").write_text(json.dumps(approval))
    check = dpb.validate_pack(live, b.probe)
    assert check["ok"] is True  # pack ok unchanged
    assert check["itemStatus"]["a"]["postable"] is False
    assert "a" in check["blockedItems"] and "a" not in check["postableItems"]
    assert any(r.startswith("NEEDS_REVIEW:a:") for r in check["itemStatus"]["a"]["reasons"])
    # empty string is the same fail-closed case
    manifest = manifest_of(live)
    next(i for i in manifest["items"] if i["id"] == "a")["reviewed_sha256"] = ""
    (live / "manifest.json").write_text(json.dumps(manifest))
    approval["manifestSha256"] = sha((live / "manifest.json").read_bytes())
    (live / "APPROVED.json").write_text(json.dumps(approval))
    assert "a" not in dpb.postable_items(live, b.probe)


def test_review_record_includes_os_user_and_host_as_audit_only(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    assert b.replace_item(DATE, "a", make_clip(root), "Research") == 0
    assert b.review_item(DATE, "a", "Social") == 0
    rec = last(root)["review"]
    assert rec["by"] == "Social"
    assert rec["by_os_user"] and rec["by_host"]
    assert rec["by_authenticated"] is False  # known limitation: --by is an audit trail, not auth
    fields = dpb.review_audit_fields("Social")
    assert fields["by_os_user"] == rec["by_os_user"] and fields["by_host"] == rec["by_host"]
    stored = json.loads((live / "REVIEWS.json").read_text())["items"]["a"]
    assert stored["by_authenticated"] is False and stored["by_os_user"] == rec["by_os_user"]


def test_replace_item_clears_clip_reused_existing(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    manifest = json.loads((live / "manifest.json").read_text())
    manifest["items"][0]["clip_reused_existing"] = True
    (live / "manifest.json").write_text(json.dumps(manifest))
    approval = json.loads((live / "APPROVED.json").read_text())
    approval["manifestSha256"] = sha((live / "manifest.json").read_bytes())
    (live / "APPROVED.json").write_text(json.dumps(approval))
    assert b.replace_item(DATE, "a", make_clip(root, "fresh.mp4"), "Research") == 0
    assert item(live)["clip_reused_existing"] is False
    assert item(live)["review_state"] == "NEEDS_REVIEW"


def test_postable_items_empty_without_approval_or_when_hash_changes(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b, approve=False)
    assert dpb.postable_items(live, b.probe) == []
    live = make_pack(root, b, approve=True)
    listed = dpb.postable_items(live, b.probe)
    assert listed  # approved pack still lists ready items
    manifest = json.loads((live / "manifest.json").read_text())
    manifest["items"][0]["caption"] = "edited after approval"
    (live / "manifest.json").write_text(json.dumps(manifest))
    assert dpb.postable_items(live, b.probe) == []


def test_reviewed_without_review_record_is_not_postable(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    clip = live / "media" / "EN-tiktok.mp4" if (live / "media" / "EN-tiktok.mp4").is_file() else None
    # Item a is the first item in write_pack; give it REVIEWED without a REVIEWS.json record.
    manifest = json.loads((live / "manifest.json").read_text())
    media = manifest["items"][0]["media"]
    rel = next((m for m in media if str(m).endswith(".mp4")), media[0] if media else "")
    path = live / rel
    digest = sha(path.read_bytes()) if path.is_file() else "ab" * 32
    manifest["items"][0]["review_state"] = "REVIEWED"
    manifest["items"][0]["reviewed_sha256"] = digest
    manifest["items"][0]["reviewed_by"] = "Social"
    (live / "manifest.json").write_text(json.dumps(manifest))
    approval = json.loads((live / "APPROVED.json").read_text())
    approval["manifestSha256"] = sha((live / "manifest.json").read_bytes())
    (live / "APPROVED.json").write_text(json.dumps(approval))
    assert "a" not in dpb.postable_items(live, b.probe)
    recs = dpb.validate_pack(live, b.probe)
    assert any("REVIEW_RECORD_MISSING:a" in r for r in recs["itemStatus"]["a"]["reasons"])


def test_postable_items_excludes_posted_for_platform(env):
    root, make, _ = env
    b = make()
    live = make_pack(root, b)
    manifest = json.loads((live / "manifest.json").read_text())
    manifest["items"][0]["platform"] = "tiktok"
    (live / "manifest.json").write_text(json.dumps(manifest))
    approval = json.loads((live / "APPROVED.json").read_text())
    approval["manifestSha256"] = sha((live / "manifest.json").read_bytes())
    (live / "APPROVED.json").write_text(json.dumps(approval))
    from tools import pack_posted as pp
    pp.record_pack_post(live, "a", "tiktok", "https://t.example/1", "2026-12-08T09:00:00-07:00")
    all_ids = dpb.postable_items(live, b.probe)
    tiktok_ids = dpb.postable_items(live, b.probe, platform="tiktok")
    assert "a" in all_ids
    assert "a" not in tiktok_ids

