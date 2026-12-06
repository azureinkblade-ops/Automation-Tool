"""Dry-run (default) backfill of structured clip intent into locked pack still sidecars.

Backfill ONLY from structured durable provenance on the pack manifest item
(depiction, asset_role, structured character id, depicted_characters, scene
subject / release flag fields). Never from prompt text, caption, visual copy,
or image appearance.

Items without that structured evidence stay INTENT_MISSING (held/review).
Default is dry-run and prints what would be written. --write takes a sidecar
backup first and writes a restore script. Media files and APPROVED.json are
never modified. SHA-bound reviews stay valid because they bind to the media
SHA, not the sidecar.

Do not run --write against the live 12/7-12/11 packs from a scheduled task.
"""
from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path
from typing import Any, Mapping

from tools.rejected_clip_shas import SOCIAL_REVIEW_REJECTED_CLIPS, normalize_clip_sha
from tools.wan_clip_profile import (
    HOLD_INTENT_MISSING,
    PROFILE_INTENT_MISSING,
    PROFILE_PRESERVE_FRAME,
    PROFILE_STATIC_SCENE,
    canonical_clip_intent,
    classify_wan_profile,
)

DEFAULT_SOCIAL = Path(r"C:\Users\David\Documents\Automation tool\daily-social")
LOCKED_DATES = ("2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11")
# Manifest keys that are structured intent evidence. visual/caption/prompt are excluded.
_INTENT_KEYS = ("depiction", "source_character_intent", "intent", "CANON_DEPICTION_STATUS")
_ID_KEYS = ("character_id", "CHARACTER_ID", "source_character_id", "source_character_id_or_na")
_ROLE_KEYS = ("asset_role", "campaign_asset_role", "requested_asset_type", "ASSET_ROLE")
_SUBJECT_KEYS = ("scene_subject", "shot_subject")
_RELEASE_KEYS = ("release_flag", "release", "is_release")


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _first(item: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = item.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def structured_intent_from_pack_item(item: Mapping[str, Any] | None) -> dict[str, Any]:
    """Exact sidecar fields that would be written, from manifest structured fields only."""
    item = dict(item or {})
    intent = _first(item, _INTENT_KEYS)
    character_id = _first(item, _ID_KEYS)
    asset_role = _first(item, _ROLE_KEYS)
    scene_subject = _first(item, _SUBJECT_KEYS)
    depicted = item.get("depicted_characters") or item.get("character_ids") or ()
    if isinstance(depicted, (str, bytes)):
        depicted = [depicted]
    depicted_list = [str(x).strip() for x in depicted if str(x or "").strip()]
    release_flag = _first(item, _RELEASE_KEYS)
    if release_flag and not intent:
        token = release_flag.strip().lower()
        if token in {"1", "true", "yes", "release"}:
            intent = "release"

    has_evidence = bool(intent or character_id or asset_role or depicted_list or scene_subject or release_flag)
    if not has_evidence:
        return {
            "source_character_intent": HOLD_INTENT_MISSING,
            "CHARACTER_ID": "n/a",
            "character_id": "n/a",
            "asset_role": "",
            "depicted_characters": [],
            "canonical_intent": HOLD_INTENT_MISSING,
            "prompt_profile": PROFILE_INTENT_MISSING,
            "static_scene_rerender_eligible": False,
            "rerender_eligible": False,
            "evidence": "none",
            "status": HOLD_INTENT_MISSING,
        }

    profile = classify_wan_profile(
        intent=intent,
        character_id=character_id,
        asset_role=asset_role,
        depicted_characters=depicted_list,
    )
    canonical = canonical_clip_intent(
        intent=intent,
        character_id=character_id,
        asset_role=asset_role,
        depicted_characters=depicted_list,
    )
    return {
        "source_character_intent": intent,
        "CHARACTER_ID": character_id or "n/a",
        "character_id": character_id or "n/a",
        "asset_role": asset_role,
        "depicted_characters": depicted_list,
        "canonical_intent": canonical,
        "prompt_profile": profile,
        "static_scene_rerender_eligible": profile == PROFILE_STATIC_SCENE,
        "rerender_eligible": profile in {PROFILE_STATIC_SCENE, PROFILE_PRESERVE_FRAME},
        "evidence": "pack_manifest_item",
        "status": "WOULD_WRITE" if profile != PROFILE_INTENT_MISSING else HOLD_INTENT_MISSING,
    }


def _sidecar_fields(intent: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "source_character_intent": intent["source_character_intent"],
        "CHARACTER_ID": intent["CHARACTER_ID"],
        "character_id": intent["character_id"],
        "asset_role": intent["asset_role"],
        "depicted_characters": list(intent["depicted_characters"]),
        "intent_backfill": {
            "source": "pack_manifest_item",
            "canonical_intent": intent["canonical_intent"],
            "prompt_profile": intent["prompt_profile"],
        },
    }


def _tiktok_still_sidecar(pack: Path, novel: str) -> Path | None:
    media = pack / "media"
    if not media.is_dir():
        return None
    for cand in (
        media / f"{novel}-tiktok.png.v2provenance.json",
        *sorted(media.glob(f"{novel}-*-tiktok.png.v2provenance.json")),
    ):
        if cand.is_file():
            return cand
    return None


def _clip_rel(item: Mapping[str, Any]) -> str:
    media = item.get("media") or []
    if isinstance(media, str):
        media = [media]
    for rel in media:
        if str(rel).lower().endswith((".mp4", ".mov", ".webm", ".mkv")):
            return str(rel).replace("\\", "/")
    return ""


def _sha256_file(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def social_review_priority_key(date: str, novel: str) -> int:
    order = [(row["date"], row["novel"]) for row in SOCIAL_REVIEW_REJECTED_CLIPS]
    try:
        return order.index((date, novel))
    except ValueError:
        return 1000


def collect_locked_pack_clips(social_root: Path, dates: tuple[str, ...] = LOCKED_DATES) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for date in dates:
        pack = Path(social_root) / date
        man = _read_json(pack / "manifest.json")
        for item in man.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            if not item_id.endswith("-tiktok"):
                continue
            novel = str(item.get("novel") or item_id.split("-")[0]).upper()
            rel = _clip_rel(item)
            clip_path = pack / rel if rel else None
            sha = _sha256_file(clip_path) if clip_path is not None and clip_path.is_file() else ""
            intent = structured_intent_from_pack_item(item)
            sidecar = _tiktok_still_sidecar(pack, novel)
            priority = social_review_priority_key(date, novel)
            rows.append({
                "date": date,
                "novel": novel,
                "item_id": item_id,
                "clip": rel,
                "clip_sha256": sha,
                "social_review_rejected": priority < 1000,
                "sidecar": str(sidecar) if sidecar else "",
                "intent": intent,
                "would_write": _sidecar_fields(intent) if intent["status"] == "WOULD_WRITE" else None,
                "static_scene_rerender_eligible": bool(intent["static_scene_rerender_eligible"]),
                "rerender_eligible": bool(intent["rerender_eligible"]),
            })
    rows.sort(key=lambda row: (0 if row["social_review_rejected"] else 1,
                               social_review_priority_key(row["date"], row["novel"]),
                               row["date"], row["novel"]))
    return rows


def reviews_remain_valid_note() -> str:
    return (
        "SHA-bound reviews in APPROVED.json are bound to the media file SHA, not the sidecar. "
        "Writing intent into the sidecar only does not invalidate those reviews."
    )


def write_sidecars(rows: list[dict[str, Any]], *, backup_root: Path) -> dict[str, Any]:
    backup_root = Path(backup_root)
    backup_root.mkdir(parents=True, exist_ok=True)
    written = []
    skipped = []
    for row in rows:
        sidecar = Path(row["sidecar"]) if row.get("sidecar") else None
        payload = row.get("would_write")
        if not sidecar or not sidecar.is_file() or not payload:
            skipped.append({**{k: row[k] for k in ("date", "novel", "item_id")}, "reason": row["intent"]["status"]})
            continue
        dest = backup_root / row["date"] / sidecar.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sidecar, dest)
        data = _read_json(sidecar)
        data.update(payload)
        tmp = sidecar.with_name(sidecar.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(sidecar)
        written.append({"date": row["date"], "novel": row["novel"], "sidecar": str(sidecar), "backup": str(dest)})
    restore = backup_root / "RESTORE_SIDECARS.ps1"
    restore.write_text(
        "# Restore pack still sidecars from this backup. Does not touch media or APPROVED.json.\n"
        "$here = $PSScriptRoot\n"
        "Get-ChildItem -Recurse -Filter *.v2provenance.json $here | ForEach-Object {\n"
        "  $date = $_.Directory.Name\n"
        "  $dest = Join-Path \"C:\\Users\\David\\Documents\\Automation tool\\daily-social\" $date \"media\" $_.Name\n"
        "  if (Test-Path $dest) { Copy-Item $_.FullName $dest -Force }\n"
        "}\n",
        encoding="utf-8",
    )
    return {"backup_root": str(backup_root), "restore": str(restore), "written": written, "skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill structured clip intent into pack still sidecars (dry-run default).")
    parser.add_argument("--social-root", default=str(DEFAULT_SOCIAL))
    parser.add_argument("--write", action="store_true", help="Backup sidecars and write intent. Default is dry-run.")
    parser.add_argument("--backup-dir", default="")
    args = parser.parse_args(argv)
    rows = collect_locked_pack_clips(Path(args.social_root))
    report: dict[str, Any] = {
        "dry_run": not args.write,
        "reviews_remain_valid": reviews_remain_valid_note(),
        "social_review_rejected_listed_first": True,
        "items": rows,
    }
    if args.write:
        stamp = time.strftime("%Y-%m-%d-%H%M%S")
        backup = Path(args.backup_dir) if args.backup_dir else (
            Path(args.social_root).resolve().parent / "backups" / f"pack-clip-intent-sidecars-{stamp}"
        )
        report["write"] = write_sidecars(rows, backup_root=backup)
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
