"""Re-render a locked weekday pack TikTok clip into a work folder (never the pack).

Reads the pack still and the pack manifest's structured depiction / intent.
Writes the new clip under output/chapter-video/rerender-social-review-2026-12-06/.
Does not touch daily-social media or APPROVED.json. A successful run also writes
<out>/<date>-<novel>/<date>-<novel>-tiktok.mp4 with a <mp4>.clip.json sidecar
(structured intent, prompt_profile, asset_sha256, backend, workflow_id). Research then
attaches it with daily_pack_build --replace-item (works on an approved pack, marks only
that item NEEDS_REVIEW), and Social gives it a fresh SHA-bound review before posting.

--dry-run never starts ComfyUI. --run may start it through produce_chapter_clip.
Always pass --force (or rely on the new idempotency key) so a rejected SHA is
not reused from cache.
"""
from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path
from typing import Any

from tools.backfill_pack_clip_intent import (
    DEFAULT_SOCIAL,
    _read_json,
    structured_intent_from_pack_item,
)
from tools.rejected_clip_shas import is_rejected_clip_sha, rejected_clip_reason

DEFAULT_ROOT = Path(r"C:\Users\David\Documents\Automation tool")
DEFAULT_OUT = DEFAULT_ROOT / "output" / "chapter-video" / "rerender-social-review-2026-12-06"


def _tiktok_still(pack: Path, novel: str) -> Path | None:
    media = pack / "media"
    if not media.is_dir():
        return None
    for cand in (
        media / f"{novel}-tiktok.png",
        *sorted(media.glob(f"{novel}-*-tiktok.png")),
    ):
        if cand.is_file():
            return cand
    return None


def inspect_rerender(date: str, novel: str, *, social_root: Path, still: Path | None = None) -> dict[str, Any]:
    pack = Path(social_root) / date
    man = _read_json(pack / "manifest.json")
    novel = str(novel).upper()
    item = next((it for it in (man.get("items") or []) if str(it.get("id")) == f"{novel}-tiktok"), None)
    if item is None:
        return {"ready": False, "reason": f"ITEM_NOT_FOUND:{novel}-tiktok", "date": date, "novel": novel}
    intent = structured_intent_from_pack_item(item)
    source = Path(still) if still else _tiktok_still(pack, novel)
    report = {
        "ready": bool(source and source.is_file() and intent["rerender_eligible"]),
        "date": date,
        "novel": novel,
        "item_id": f"{novel}-tiktok",
        "pack": str(pack),
        "still": str(source) if source else "",
        "source_character_intent": intent["source_character_intent"],
        "canonical_intent": intent["canonical_intent"],
        "character_id": intent["character_id"],
        "asset_role": intent["asset_role"],
        "depicted_characters": intent["depicted_characters"],
        "prompt_profile": intent["prompt_profile"],
        "static_scene_rerender_eligible": intent["static_scene_rerender_eligible"],
        "rerender_eligible": intent["rerender_eligible"],
        "evidence": intent["evidence"],
        "writes_into_pack": False,
        "replace_item_required": True,
        "fresh_sha_bound_review_required": True,
    }
    if not source or not source.is_file():
        report["reason"] = "STILL_MISSING"
        report["ready"] = False
    elif not intent["rerender_eligible"]:
        report["reason"] = f"NOT_RERENDER_ELIGIBLE:{intent['prompt_profile']}"
    return report


def run_rerender(
    date: str,
    novel: str,
    *,
    social_root: Path,
    output_root: Path,
    still: Path | None = None,
    force: bool = True,
    produce=None,
) -> dict[str, Any]:
    pre = inspect_rerender(date, novel, social_root=social_root, still=still)
    if not pre.get("ready"):
        pre["created"] = False
        return pre
    dest_dir = Path(output_root) / f"{date}-{novel}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    source = Path(pre["still"])
    work_still = dest_dir / source.name
    if work_still.resolve() != source.resolve():
        shutil.copy2(source, work_still)
        for side in source.parent.glob(source.name + ".*"):
            shutil.copy2(side, dest_dir / side.name)
    from tools.chapter_video_wiring import produce_chapter_clip
    from tools.chapter_video_wiring import ChapterVideoConfig
    produce = produce or produce_chapter_clip
    cfg = ChapterVideoConfig.from_env()
    result = produce(
        work_still,
        workflow_id=f"rerender-{date}-{novel}",
        store_root=Path(output_root) / "store",
        still_approved=True,
        source_character_intent=pre["canonical_intent"],
        source_character_id_or_na=pre["character_id"],
        asset_role=pre["asset_role"],
        cfg=cfg,
        force=bool(force),
    )
    asset = getattr(result, "asset_path", None)
    sha = getattr(result, "asset_sha256", None) or ""
    if asset and is_rejected_clip_sha(sha):
        return {
            **pre,
            "created": False,
            "reason": "REJECTED_CLIP_SHA",
            "rejected_reason": rejected_clip_reason(sha),
            "asset_sha256": sha,
        }
    created = str(getattr(result, "outcome", "")) == "SOCIAL_READY" and bool(asset)
    clip_path = ""
    if created and Path(str(asset)).is_file():
        final = dest_dir / f"{date}-{novel}-tiktok.mp4"
        shutil.copy2(str(asset), final)
        sidecar = {
            "schema": 1,
            "date": date,
            "item_id": pre["item_id"],
            "source_character_intent": pre["source_character_intent"],
            "CHARACTER_ID": pre["character_id"],
            "character_id": pre["character_id"],
            "asset_role": pre["asset_role"],
            "depicted_characters": list(pre["depicted_characters"]),
            "canonical_intent": pre["canonical_intent"],
            "prompt_profile": pre["prompt_profile"],
            "asset_sha256": sha,
            "source_image_sha256": getattr(result, "source_image_sha256", None),
            "backend": getattr(result, "backend_used", None),
            "outcome": getattr(result, "outcome", None),
            "workflow_id": getattr(result, "workflow_id", None) or f"rerender-{date}-{novel}",
            "reused_existing": bool(getattr(result, "reused_existing", False)),
            "force": bool(force),
        }
        (dest_dir / (final.name + ".clip.json")).write_text(json.dumps(sidecar, indent=1), encoding="utf-8")
        clip_path = str(final)
    out = {
        **pre,
        "created": created,
        "clip": clip_path,
        "outcome": getattr(result, "outcome", None),
        "hold_reason": getattr(result, "hold_reason", None),
        "asset_path": str(asset) if asset else "",
        "asset_sha256": sha,
        "reused_existing": bool(getattr(result, "reused_existing", False)),
        "force": bool(force),
        "output_dir": str(dest_dir),
        "replace_item_command": (
            f'.\\.venv-gpu\\Scripts\\python.exe -m tools.daily_pack_build --replace-item {date} '
            f'--item {novel}-tiktok --from "{clip_path or "<NEW_CLIP_MP4>"}" --by Research'
        ),
        "review_command": (
            f'.\\.venv-gpu\\Scripts\\python.exe -m tools.daily_pack_build --review {date} '
            f'--item {novel}-tiktok --by Social'
        ),
    }
    (dest_dir / "rerender-result.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-render a locked pack TikTok clip into a work folder.")
    parser.add_argument("--date", required=True)
    parser.add_argument("--novel", required=True)
    parser.add_argument("--still", default="")
    parser.add_argument("--social-root", default=str(DEFAULT_SOCIAL))
    parser.add_argument("--output-root", default=str(DEFAULT_OUT))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--run", action="store_true")
    parser.add_argument("--force", action="store_true", default=True)
    parser.add_argument("--no-force", action="store_true")
    args = parser.parse_args(argv)
    still = Path(args.still) if str(args.still).strip() else None
    if args.dry_run:
        report = inspect_rerender(args.date, args.novel, social_root=Path(args.social_root), still=still)
        print(json.dumps(report, indent=1))
        return 0 if report.get("ready") else 2
    force = not bool(args.no_force)
    result = run_rerender(
        args.date,
        args.novel,
        social_root=Path(args.social_root),
        output_root=Path(args.output_root),
        still=still,
        force=force,
    )
    print(json.dumps(result, indent=1))
    return 0 if result.get("created") else 2


if __name__ == "__main__":
    raise SystemExit(main())
