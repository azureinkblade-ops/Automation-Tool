"""Build a Wan 73-frame 24 fps release/promo clip from a source still.

Promo-video items and chapter-release pack media currently either use the
legacy ffmpeg slideshow (make_video.py, 20 s stills) or have no motion clip
at all. This module wires them to the same Wan 2.2 path as weekday clips:
static-subject or static-scene prompts from structured intent, INTENT_MISSING
hold, the shared 2.9 s floor, and a kohya LoRA SHA pin on the source still.
Without --still, the unique pack still with a valid kohya sidecar is used;
none holds KOHYA_SIDECAR_MISSING and more than one holds AMBIGUOUS_STILL.
A failed clip is a clip-only promoClipHold and never blocks still posting.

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
import logging
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from tools.media_validity import MIN_SOCIAL_VIDEO_SECONDS

LOGGER = logging.getLogger(__name__)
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



# Fields the child (build_release_promo_clip) writes into pack metadata.json.
# The make_release_chapter_pack hook must re-read and keep these after the child exits.
CHILD_PACK_METADATA_KEYS = (
    "motion_clip",
    "video",
    "duration",
    "videoNeedsRebuild",
)

HOOK_PACK_METADATA_KEYS = (
    "promo_clip",
    "promoClipHold",
)


def merge_pack_metadata_after_child(
    payload: Mapping[str, Any],
    disk: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge hook payload with metadata.json the child just wrote.

    Starts from the in-memory payload the hook had before the child ran, then
    keeps every child field (motion_clip, video, duration, videoNeedsRebuild)
    and any other key that exists only on disk. Hook-only promo_clip /
    promoClipHold values from the payload are applied last so a hold is recorded
    without wiping the child's fields.
    """
    merged = dict(payload or {})
    on_disk = dict(disk or {})
    for key, value in on_disk.items():
        if key in CHILD_PACK_METADATA_KEYS or key not in merged:
            merged[key] = value
    for key in HOOK_PACK_METADATA_KEYS:
        if key in (payload or {}):
            merged[key] = payload[key]
    return merged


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


def _pack_image_files(folder: Path) -> list[Path]:
    """Image files that live in the pack folder, excluding identity-review artifacts."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    found: list[Path] = []
    seen: set[str] = set()
    try:
        root = folder.resolve()
    except OSError:
        return []
    for pattern in ("*.png", "*.jpg", "*.jpeg", "*.webp"):
        for cand in sorted(p for p in folder.glob(pattern) if p.is_file()):
            if "identity-review" in cand.name.lower():
                continue
            try:
                resolved = cand.resolve()
            except OSError:
                continue
            if root not in resolved.parents and resolved.parent != root:
                continue
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            found.append(resolved)
    return found


def pack_stills_with_valid_kohya_sidecar(folder: Path) -> list[Path]:
    """Pack stills whose kohya sidecar is present and valid. Never guesses."""
    return [path for path in _pack_image_files(folder) if source_still_kohya_ok(path)[0]]


def resolve_auto_source_still(folder: Path, metadata: Mapping[str, Any] | None = None) -> tuple[Path | None, str]:
    """Without --still, prefer the unique pack still with a valid kohya sidecar.

    Ignores legacy metadata.image. More than one valid sidecar -> AMBIGUOUS_STILL.
    No pack images -> SOURCE_STILL_MISSING. No valid sidecar -> KOHYA_SIDECAR_MISSING,
    or the specific kohya failure when there is exactly one pack still.
    """
    del metadata  # legacy metadata.image is never used to pick a still
    images = _pack_image_files(folder)
    valid: list[Path] = []
    invalid: list[tuple[Path, str]] = []
    for path in images:
        ok, why = source_still_kohya_ok(path)
        if ok:
            valid.append(path)
        else:
            invalid.append((path, why))
    if len(valid) == 1:
        return valid[0], ""
    if len(valid) > 1:
        return None, "VIDEO_REQUIRED_MISSING:AMBIGUOUS_STILL"
    if not images:
        return None, "VIDEO_REQUIRED_MISSING:SOURCE_STILL_MISSING"
    if len(images) == 1 and invalid:
        return None, f"VIDEO_REQUIRED_MISSING:{invalid[0][1]}"
    return None, "VIDEO_REQUIRED_MISSING:KOHYA_SIDECAR_MISSING"


def pick_source_still(folder: Path, metadata: Mapping[str, Any] | None = None) -> Path | None:
    """Choose the unique kohya-pinned pack still, or None. Never a bank path, never a guess."""
    source, _why = resolve_auto_source_still(folder, metadata)
    return source


def _structured_intent(still: Path) -> tuple[str, str, str]:
    from tools.weekday_cadence_stills import cadence_clip_structured_intent
    return cadence_clip_structured_intent(still)


def _clip_hold_result(
    folder: Path,
    meta: dict[str, Any],
    video: Path,
    hold_reason: str,
    started: str,
    finished: str,
    source: Path | None = None,
    result_obj: Any = None,
) -> dict[str, Any]:
    """Record a clip-only MEDIA_HOLD. Never blocks still posting or pack auto-publish."""
    retire_promo_video(video)
    meta.pop("motion_clip", None)
    attempts = list(getattr(result_obj, "attempts", []) or []) if result_obj is not None else []
    meta["promoClipHold"] = {
        "status": "MEDIA_HOLD",
        "reason": hold_reason,
        "attempts": attempts,
        "heldAt": finished,
    }
    vid = str(meta.get("video") or "").strip()
    if vid:
        try:
            name = Path(vid).name
        except (OSError, ValueError):
            name = vid
        if name in {OUTPUT_NAME, LEGACY_NAME}:
            meta["video"] = ""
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


def build_release_promo_clip(
    folder: Path,
    *,
    metadata: Mapping[str, Any] | None = None,
    still: Path | None = None,
    produce_fn: Callable[..., Any] | None = None,
    skip_comfy_guard: bool = False,
    store_root: Path | None = None,
    now_fn: Callable[[], str] | None = None,
    force: bool = False,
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
    intent = ""
    character_id = ""
    asset_role = ""

    source = None
    if still is not None:
        source, still_why = resolve_explicit_still(folder, still)
        if source is None:
            hold_reason = still_why
    else:
        source, still_why = resolve_auto_source_still(folder, meta)
        if source is None or not Path(source).is_file():
            hold_reason = still_why or "VIDEO_REQUIRED_MISSING:SOURCE_STILL_MISSING"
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
                from tools.i2v_production_adapter import (
                    BACKEND_ID_WAN_22,
                    SourceImageRef,
                    resolve_prompt_fingerprint,
                )
                from tools.rejected_clip_shas import HOLD_REJECTED_CLIP_SHA, is_rejected_clip_sha
                src_ref = SourceImageRef(
                    source_image_sha256=still_sha,
                    image_generation_complete=True,
                    image_validation_complete=True,
                    image_source_approved=True,
                    source_width=1,
                    source_height=1,
                    source_character_intent=intent,
                    source_character_id_or_na=character_id,
                    asset_role=asset_role,
                    source_path=str(source),
                )
                _pos, _neg, prompt_profile, prompt_hash = resolve_prompt_fingerprint(src_ref, None, BACKEND_ID_WAN_22)
                can_reuse_pack = (
                    not force
                    and existing_meta.get("source_image_sha256") == still_sha
                    and str(existing_meta.get("kind") or existing_meta.get("clip_kind") or "release_promo") in {
                        "release_promo", "release", "promo", "",
                    }
                )
                if can_reuse_pack:
                    rec_profile = existing_meta.get("prompt_profile", existing_meta.get("profile"))
                    rec_hash = existing_meta.get("prompt_hash")
                    existing_sha = existing_meta.get("asset_sha256")
                    if video.is_file() and not existing_sha:
                        existing_sha = _sha256_file(video)
                    fingerprint_ok = rec_hash is not None and str(rec_hash).strip() and rec_profile is not None and str(rec_profile) == str(prompt_profile) and str(rec_hash).lower() == str(prompt_hash).lower()
                    if is_rejected_clip_sha(existing_sha):
                        LOGGER.info("refusing pack reuse: rejected clip sha %s", existing_sha)
                    elif not fingerprint_ok:
                        LOGGER.info("refusing pack reuse: missing or mismatched prompt fingerprint (legacy mismatch)")
                    else:
                        ok, why = cvw.verify_motion_clip(video, existing_meta, min_seconds=cfg.min_seconds)
                        if ok:
                            matched_key = existing_meta.get("video_idempotency_key") or existing_meta.get("idempotency_key") or ""
                            LOGGER.info("reused_existing=true matched_key=%s profile=%s", matched_key, prompt_profile)
                            print(f"reused_existing=true matched_key={matched_key} profile={prompt_profile}")
                            return {
                                "script": "build_release_promo_clip",
                                "output": str(video),
                                "created": True,
                                "already_exists": True,
                                "reused_existing": True,
                                "idempotency_key": matched_key,
                                "prompt_profile": prompt_profile,
                                "prompt_hash": prompt_hash,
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
                    force=force,
                )
                if skip_comfy_guard:
                    produce_kwargs["skip_comfy_guard"] = True
                result_obj = produce(source, **produce_kwargs)
                result_sha = getattr(result_obj, "asset_sha256", None)
                if result_obj is not None and is_rejected_clip_sha(result_sha):
                    hold_reason = f"VIDEO_REQUIRED_MISSING:{HOLD_REJECTED_CLIP_SHA}:{result_sha}"
                    result_obj = None
                if not getattr(result_obj, "ready", False):
                    if not str(getattr(result_obj, "asset_path", "") or "").strip():
                        hold_reason = "VIDEO_REQUIRED_MISSING:CLIP_ASSET_PATH_MISSING"
                    else:
                        hold_reason = str(getattr(result_obj, "hold_reason", None) or "VIDEO_REQUIRED_MISSING:unknown")

    finished = (now_fn or (lambda: time.strftime("%Y-%m-%d %H:%M:%S")))()
    if hold_reason:
        return _clip_hold_result(folder, meta, video, hold_reason, started, finished, source, result_obj)

    if result_obj is None or not str(getattr(result_obj, "asset_path", "") or "").strip():
        hold_reason = "VIDEO_REQUIRED_MISSING:CLIP_ASSET_PATH_MISSING"
        return _clip_hold_result(folder, meta, video, hold_reason, started, finished, source, result_obj)
    retire_promo_video(video)
    tmp = folder / (OUTPUT_NAME + ".tmp")
    shutil.copy2(result_obj.asset_path, tmp)
    if _sha256_file(tmp) != result_obj.asset_sha256:
        tmp.unlink(missing_ok=True)
        hold_reason = "VIDEO_REQUIRED_MISSING:CLIP_COPY_HASH_MISMATCH"
        return _clip_hold_result(folder, meta, video, hold_reason, started, finished, source, result_obj)
    os.replace(tmp, video)
    from tools.wan_clip_profile import classify_wan_profile

    meta.pop("mediaHold", None)
    meta.pop("promoClipHold", None)
    clip_profile = classify_wan_profile(
        intent=intent,
        character_id=character_id,
        asset_role=asset_role,
    )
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
        "profile": clip_profile,
        "prompt_profile": clip_profile,
        "prompt_hash": prompt_hash,
        "reused_existing": bool(getattr(result_obj, "reused_existing", False)),
    }
    meta["video"] = str(video)
    meta["duration"] = result_obj.duration_seconds
    meta["videoNeedsRebuild"] = False
    _write_metadata(folder, meta)
    reused = bool(getattr(result_obj, "reused_existing", False))
    matched_key = str((getattr(result_obj, "clip_metadata", None) or {}).get("video_idempotency_key") or getattr(result_obj, "workflow_id", "") or "")
    LOGGER.info("reused_existing=%s matched_key=%s profile=%s", reused, matched_key, clip_profile)
    print(f"reused_existing={str(reused).lower()} matched_key={matched_key} profile={clip_profile}")
    return {
        "script": "build_release_promo_clip",
        "output": str(video),
        "created": True,
        "reused_existing": reused,
        "idempotency_key": matched_key,
        "prompt_profile": clip_profile,
        "prompt_hash": prompt_hash,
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
    else:
        source, still_why = resolve_auto_source_still(folder, meta)
    short_why = still_why.split(":")[-1] if still_why else ""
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
        "profile": "",
    }
    if source is None or not Path(source).is_file():
        report["reason"] = short_why or "SOURCE_STILL_MISSING"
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
    from tools.wan_clip_profile import classify_wan_profile
    report["profile"] = classify_wan_profile(intent=intent, character_id=character_id, asset_role=asset_role)
    report["ready"] = True
    return report


def run_release_promo_clip_job(
    folder: Path,
    *,
    still: Path | None = None,
    timeout: float = 900,
    python_exe: str | None = None,
    command: list[str] | None = None,
    cwd: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Run ``python -m tools.build_release_promo_clip --run`` in a subprocess.

    ``timeout`` kills the child (not ComfyUI). The caller should hold
    ``HeavyJobLimiter.instance()`` around this so the limiter is released on timeout.
    """
    folder = Path(folder)
    repo_root = Path(cwd) if cwd is not None else Path(__file__).resolve().parents[1]
    if command is None:
        py = python_exe or sys.executable
        command = [str(py), "-m", "tools.build_release_promo_clip", "--folder", str(folder), "--run"]
        if still is not None:
            command.extend(["--still", str(still)])
        if force:
            command.append("--force")
    try:
        proc = subprocess.Popen(
            command,
            cwd=str(repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        return {
            "created": False,
            "media_hold": True,
            "message": f"VIDEO_REQUIRED_MISSING:PROMO_CLIP_EXCEPTION:{type(exc).__name__}",
            "killed": False,
        }
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        return {
            "created": False,
            "media_hold": True,
            "message": "VIDEO_REQUIRED_MISSING:PROMO_CLIP_TIMEOUT",
            "killed": True,
            "pid": proc.pid,
        }
    payload: dict[str, Any] = {}
    text = (stdout or "").strip()
    if text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            payload = {"stdout": text[-2000:]}
    if not payload:
        payload = {
            "created": proc.returncode == 0,
            "media_hold": proc.returncode != 0,
            "message": (stderr or "").strip()[-2000:] or f"exit {proc.returncode}",
        }
    payload.setdefault("killed", False)
    return payload


def attach_release_pack_promo_clip(
    folder: Path,
    *,
    timeout: float = 900,
    still: Path | None = None,
    run_job: Callable[..., dict[str, Any]] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Additive pack hook: run the Wan clip job and record a clip-only hold on failure.

    Never sets stillPostingBlocked or pack-level mediaHold. The caller continues
    to remember_chapter_revision / auto-publish regardless of this result.
    """
    folder = Path(folder)
    job = run_job or run_release_promo_clip_job
    result = job(folder, still=still, timeout=timeout, force=force)
    if result.get("media_hold") or not result.get("created"):
        meta = _read_metadata(folder)
        if "promoClipHold" not in meta:
            reason = str(result.get("message") or "VIDEO_REQUIRED_MISSING")
            finished = str(result.get("finished_at") or time.strftime("%Y-%m-%d %H:%M:%S"))
            meta["promoClipHold"] = {"status": "MEDIA_HOLD", "reason": reason, "heldAt": finished}
            if "stillPostingBlocked" in meta.get("promoClipHold", {}):
                meta["promoClipHold"].pop("stillPostingBlocked", None)
            # Do not invent a pack-level mediaHold.
            _write_metadata(folder, meta)
        result = dict(result)
        result["media_hold"] = True
        result.setdefault("created", False)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a Wan 73f@24fps release/promo clip. --dry-run never starts ComfyUI; --run will via start_comfyui_wan when a job runs.",
    )
    parser.add_argument("--folder", required=True, help="Pack folder (e.g. social-posts/release-sf-127)")
    parser.add_argument("--still", default="", help="Optional explicit still path inside the folder")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true", help="Inspect still, kohya pin, and intent only")
    group.add_argument("--run", action="store_true", help="Produce the clip (may start Research ComfyUI)")
    parser.add_argument("--force", action="store_true", help="Skip cached/reused clips and build a new one")
    args = parser.parse_args(argv)
    folder = Path(args.folder)
    still = Path(args.still) if str(args.still).strip() else None
    if args.dry_run:
        report = inspect_folder(folder, still=still)
        print(json.dumps(report, indent=1))
        return 0 if report.get("ready") else 2
    result = build_release_promo_clip(folder, still=still, force=bool(args.force))
    print(json.dumps(result, indent=1))
    return 0 if result.get("created") else 2


if __name__ == "__main__":
    sys.exit(main())
