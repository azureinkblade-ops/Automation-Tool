"""Build a Wan 73-frame 24 fps release/promo clip from a source still.

Promo-video items and chapter-release pack media currently either use the
legacy ffmpeg slideshow (make_video.py, 20 s stills) or have no motion clip
at all. This module wires them to the same Wan 2.2 path as weekday clips:
static-subject prompts from structured intent, INTENT_MISSING hold, the
shared 2.9 s floor, and a kohya LoRA SHA pin on the source still.

Fail closed: missing still, missing/corrupt intent, or a still whose sidecar
is not a kohya pin never falls back to a slideshow, SVD-only default, or an
old/banked file. An existing promo-video.mp4 is reused only when
verify_motion_clip passes and the recorded source still SHA still matches.

ComfyUI is started through start_comfyui_wan.bat only inside
produce_chapter_clip when a job actually runs. This module does not start
ComfyUI on import or on --dry-run.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from tools.media_validity import MIN_SOCIAL_VIDEO_SECONDS

OUTPUT_NAME = "promo-video.mp4"
LEGACY_NAME = "promo-video.slideshow-legacy.mp4"
DEFAULT_ROOT = Path(os.environ.get("RELEASE_PROMO_CLIP_ROOT") or r"C:\Users\David\Documents\Automation tool")


def _read_metadata(folder: Path) -> dict[str, Any]:
    path = Path(folder) / "metadata.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_metadata(folder: Path, metadata: Mapping[str, Any]) -> None:
    path = Path(folder) / "metadata.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(dict(metadata), indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _sha256_file(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def retire_promo_video(video: Path) -> None:
    """Move a leftover slideshow or stale promo-video.mp4 aside so it cannot be posted."""
    video = Path(video)
    if not video.exists():
        return
    legacy = video.with_name(LEGACY_NAME)
    try:
        if legacy.exists():
            legacy.unlink()
        os.replace(video, legacy)
    except OSError:
        video.unlink(missing_ok=True)


def source_still_kohya_ok(still: Path) -> tuple[bool, str]:
    """True only when the still bytes match a kohya-pinned provenance sidecar."""
    from tools.daily_pack_build import KOHYA_LORA_SHAS, load_kohya_sidecar, sha256_file

    still = Path(still)
    if not still.is_file():
        return False, "SOURCE_STILL_MISSING"
    sidecar = load_kohya_sidecar(still)
    if not sidecar:
        return False, "KOHYA_SIDECAR_MISSING"
    lora = str(sidecar.get("lora_sha256") or "").upper()
    if lora not in KOHYA_LORA_SHAS:
        return False, f"STILL_LORA_SHA_NOT_KOHYA:{lora or 'EMPTY'}"
    out_sha = str(sidecar.get("output_sha256") or "").strip().lower()
    still_sha = sha256_file(still).lower()
    if out_sha and out_sha != still_sha:
        return False, "KOHYA_OUTPUT_SHA_MISMATCH"
    if not out_sha:
        return False, "KOHYA_OUTPUT_SHA_MISSING"
    return True, ""



def still_is_inside_pack_folder(still: Path, folder: Path) -> bool:
    """True when ``still`` resolves to a file inside ``folder`` (not a bank or sibling path)."""
    try:
        resolved = Path(still).resolve()
        root = Path(folder).resolve()
        return resolved.is_file() and (root in resolved.parents or resolved.parent == root)
    except OSError:
        return False


def resolve_explicit_still(folder: Path, still: Path) -> tuple[Path | None, str]:
    """Validate an explicit --still path. Outside the pack folder is a hold, never a fallback."""
    path = Path(still)
    try:
        if not path.exists() or not path.is_file():
            return None, "VIDEO_REQUIRED_MISSING:SOURCE_STILL_MISSING"
        if not still_is_inside_pack_folder(path, folder):
            return None, "VIDEO_REQUIRED_MISSING:SOURCE_STILL_OUTSIDE_PACK"
        return path.resolve(), ""
    except OSError:
        return None, "VIDEO_REQUIRED_MISSING:SOURCE_STILL_MISSING"


def pick_source_still(folder: Path, metadata: Mapping[str, Any] | None = None) -> Path | None:
    """Choose the release/promo still in the pack. Never a bank path."""
    folder = Path(folder)
    metadata = metadata or _read_metadata(folder)
    candidates: list[Path] = []
    image = str(metadata.get("image") or "").strip()
    if image:
        candidates.append(Path(image))
    for item in metadata.get("images") or []:
        if str(item).strip():
            candidates.append(Path(str(item)))
    abbr = str(metadata.get("abbr") or "").strip()
    chapter = str(metadata.get("chapter") or "").strip()
    if abbr and chapter:
        candidates.append(folder / f"{abbr}_{chapter}_release.png")
        candidates.append(folder / f"{abbr.upper()}_{chapter}_release.png")
        candidates.append(folder / f"{abbr.lower()}_{chapter}_release.png")
    if folder.is_dir():
        candidates.extend(sorted(folder.glob("*_release.png")))
        candidates.extend(sorted(folder.glob("*-release.png")))
    seen: set[str] = set()
    for path in candidates:
        try:
            resolved = path if path.is_absolute() else (folder / path)
            if not resolved.is_file():
                continue
            resolved = resolved.resolve()
            folder_resolved = folder.resolve()
            # The still must live in this pack folder (no banked / daily reused pixels).
            if folder_resolved not in resolved.parents and resolved.parent != folder_resolved:
                continue
            if "identity-review" in resolved.name.lower():
                continue
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            return resolved
        except OSError:
            continue
    return None


def _structured_intent(still: Path) -> tuple[str, str, str]:
    from tools.weekday_cadence_stills import cadence_clip_structured_intent
    return cadence_clip_structured_intent(still)


def build_release_promo_clip(
    folder: Path,
    *,
    metadata: Mapping[str, Any] | None = None,
    still: Path | None = None,
    produce_fn: Callable[..., Any] | None = None,
    skip_comfy_guard: bool = False,
    store_root: Path | None = None,
    now_fn: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Build or verify promo-video.mp4 in ``folder``. Never starts ComfyUI unless produce runs."""
    from tools import chapter_video_wiring as cvw
    from tools.wan_clip_profile import HOLD_INTENT_MISSING

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    meta = dict(metadata) if metadata is not None else _read_metadata(folder)
    started = (now_fn or (lambda: time.strftime("%Y-%m-%d %H:%M:%S")))()
    video = folder / OUTPUT_NAME
    cfg = cvw.ChapterVideoConfig.from_env({})
    result_obj = None
    hold_reason = ""

    source = None
    if still is not None:
        source, still_why = resolve_explicit_still(folder, still)
        if source is None:
            hold_reason = still_why
    else:
        source = pick_source_still(folder, meta)
        if source is None or not Path(source).is_file():
            hold_reason = "VIDEO_REQUIRED_MISSING:SOURCE_STILL_MISSING"
    if not hold_reason and source is not None and Path(source).is_file():
        source = Path(source)
        kohya_ok, kohya_why = source_still_kohya_ok(source)
        if not kohya_ok:
            hold_reason = f"VIDEO_REQUIRED_MISSING:{kohya_why}"
        else:
            intent, character_id, asset_role = _structured_intent(source)
            if intent == HOLD_INTENT_MISSING:
                hold_reason = HOLD_INTENT_MISSING
            else:
                still_sha = _sha256_file(source)
                existing_meta = meta.get("motion_clip") if isinstance(meta.get("motion_clip"), dict) else {}
                if (
                    existing_meta.get("source_image_sha256") == still_sha
                    and str(existing_meta.get("kind") or existing_meta.get("clip_kind") or "release_promo") in {
                        "release_promo", "release", "promo", "",
                    }
                ):
                    ok, why = cvw.verify_motion_clip(video, existing_meta, min_seconds=cfg.min_seconds)
                    if ok:
                        return {
                            "script": "build_release_promo_clip",
                            "output": str(video),
                            "created": True,
                            "already_exists": True,
                            "media_hold": False,
                            "duration": existing_meta.get("duration"),
                            "backend": existing_meta.get("backend"),
                            "source_still": str(source),
                            "started_at": started,
                            "finished_at": started,
                        }
                produce = produce_fn or cvw.produce_chapter_clip
                produce_kwargs: dict[str, Any] = dict(
                    workflow_id=f"release-promo:{folder.name}",
                    store_root=store_root or (DEFAULT_ROOT / "output" / "chapter-video"),
                    still_approved=True,
                    source_character_intent=intent,
                    source_character_id_or_na=character_id,
                    asset_role=asset_role,
                    cfg=cfg,
                )
                if skip_comfy_guard:
                    produce_kwargs["skip_comfy_guard"] = True
                result_obj = produce(source, **produce_kwargs)
                if not getattr(result_obj, "ready", False):
                    if not str(getattr(result_obj, "asset_path", "") or "").strip():
                        hold_reason = "VIDEO_REQUIRED_MISSING:CLIP_ASSET_PATH_MISSING"
                    else:
                        hold_reason = str(getattr(result_obj, "hold_reason", None) or "VIDEO_REQUIRED_MISSING:unknown")

    finished = (now_fn or (lambda: time.strftime("%Y-%m-%d %H:%M:%S")))()
    if hold_reason:
        retire_promo_video(video)
        meta.pop("motion_clip", None)
        meta["mediaHold"] = {
            "status": "MEDIA_HOLD",
            "reason": hold_reason,
            "attempts": list(getattr(result_obj, "attempts", []) or []),
            "heldAt": finished,
            "stillPostingBlocked": True,
        }
        meta["video"] = ""
        meta["duration"] = 0.0
        meta["videoNeedsRebuild"] = True
        _write_metadata(folder, meta)
        return {
            "script": "build_release_promo_clip",
            "output": str(video),
            "created": False,
            "media_hold": True,
            "message": hold_reason,
            "source_still": str(source) if source else "",
            "started_at": started,
            "finished_at": finished,
        }

    if result_obj is None or not str(getattr(result_obj, "asset_path", "") or "").strip():
        hold_reason = "VIDEO_REQUIRED_MISSING:CLIP_ASSET_PATH_MISSING"
        retire_promo_video(video)
        meta.pop("motion_clip", None)
        meta["mediaHold"] = {
            "status": "MEDIA_HOLD",
            "reason": hold_reason,
            "attempts": list(getattr(result_obj, "attempts", []) or []),
            "heldAt": finished,
            "stillPostingBlocked": True,
        }
        meta["video"] = ""
        meta["duration"] = 0.0
        meta["videoNeedsRebuild"] = True
        _write_metadata(folder, meta)
        return {
            "script": "build_release_promo_clip",
            "output": str(video),
            "created": False,
            "media_hold": True,
            "message": hold_reason,
            "source_still": str(source) if source else "",
            "started_at": started,
            "finished_at": finished,
        }
    retire_promo_video(video)
    tmp = folder / (OUTPUT_NAME + ".tmp")
    shutil.copy2(result_obj.asset_path, tmp)
    if _sha256_file(tmp) != result_obj.asset_sha256:
        tmp.unlink(missing_ok=True)
        hold_reason = "VIDEO_REQUIRED_MISSING:CLIP_COPY_HASH_MISMATCH"
        meta.pop("motion_clip", None)
        meta["mediaHold"] = {"status": "MEDIA_HOLD", "reason": hold_reason, "heldAt": finished, "stillPostingBlocked": True}
        meta["video"] = ""
        _write_metadata(folder, meta)
        return {
            "script": "build_release_promo_clip",
            "output": str(video),
            "created": False,
            "media_hold": True,
            "message": hold_reason,
            "started_at": started,
            "finished_at": finished,
        }
    os.replace(tmp, video)
    meta.pop("mediaHold", None)
    meta["motion_clip"] = {
        "asset_sha256": result_obj.asset_sha256,
        "backend": result_obj.backend_used,
        "fallback_used": result_obj.fallback_used,
        "frame_count": result_obj.frame_count,
        "duration": result_obj.duration_seconds,
        "width": result_obj.width,
        "height": result_obj.height,
        "looped": result_obj.looped,
        "source_image": result_obj.source_image_path,
        "source_image_sha256": result_obj.source_image_sha256,
        "workflow_id": result_obj.workflow_id,
        "attempts": result_obj.attempts,
        "builtAt": finished,
        "wiring_version": result_obj.wiring_version,
        "kind": "release_promo",
        "profile": "static_subject",
    }
    meta["video"] = str(video)
    meta["duration"] = result_obj.duration_seconds
    meta["videoNeedsRebuild"] = False
    _write_metadata(folder, meta)
    return {
        "script": "build_release_promo_clip",
        "output": str(video),
        "created": True,
        "media_hold": False,
        "duration": result_obj.duration_seconds,
        "backend": result_obj.backend_used,
        "fallback_used": result_obj.fallback_used,
        "frame_count": result_obj.frame_count,
        "source_still": str(source),
        "started_at": started,
        "finished_at": finished,
    }


def inspect_folder(folder: Path, *, still: Path | None = None) -> dict[str, Any]:
    """Read-only preflight: still, kohya pin, structured intent. Does not start ComfyUI."""
    from tools import chapter_video_wiring as cvw
    from tools.wan_clip_profile import HOLD_INTENT_MISSING

    folder = Path(folder)
    meta = _read_metadata(folder)
    if still is not None:
        source, still_why = resolve_explicit_still(folder, still)
        outside = still_why.endswith("SOURCE_STILL_OUTSIDE_PACK")
    else:
        source = pick_source_still(folder, meta)
        still_why = "SOURCE_STILL_MISSING"
        outside = False
    cfg = cvw.ChapterVideoConfig.from_env({})
    report: dict[str, Any] = {
        "folder": str(folder),
        "still": str(source) if source else "",
        "frames": cfg.frames,
        "fps": cfg.fps,
        "min_seconds": cfg.min_seconds,
        "floor": MIN_SOCIAL_VIDEO_SECONDS,
        "ready": False,
        "reason": "",
        "intent": "",
        "character_id": "",
        "asset_role": "",
    }
    if source is None or not Path(source).is_file():
        report["reason"] = "SOURCE_STILL_OUTSIDE_PACK" if outside else "SOURCE_STILL_MISSING"
        return report
    kohya_ok, kohya_why = source_still_kohya_ok(source)
    report["kohya_ok"] = kohya_ok
    if not kohya_ok:
        report["reason"] = kohya_why
        return report
    intent, character_id, asset_role = _structured_intent(source)
    report["intent"] = intent
    report["character_id"] = character_id
    report["asset_role"] = asset_role
    if intent == HOLD_INTENT_MISSING:
        report["reason"] = HOLD_INTENT_MISSING
        return report
    report["ready"] = True
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a Wan 73f@24fps release/promo clip. --dry-run never starts ComfyUI; --run will via start_comfyui_wan when a job runs.",
    )
    parser.add_argument("--folder", required=True, help="Pack folder (e.g. social-posts/release-sf-127)")
    parser.add_argument("--still", default="", help="Optional explicit still path inside the folder")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true", help="Inspect still, kohya pin, and intent only")
    group.add_argument("--run", action="store_true", help="Produce the clip (may start Research ComfyUI)")
    args = parser.parse_args(argv)
    folder = Path(args.folder)
    still = Path(args.still) if str(args.still).strip() else None
    if args.dry_run:
        report = inspect_folder(folder, still=still)
        print(json.dumps(report, indent=1))
        return 0 if report.get("ready") else 2
    result = build_release_promo_clip(folder, still=still)
    print(json.dumps(result, indent=1))
    return 0 if result.get("created") else 2


if __name__ == "__main__":
    sys.exit(main())
