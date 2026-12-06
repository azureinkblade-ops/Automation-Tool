"""Mark cache jobs for rejected clip SHAs as SUPERSEDED. Never deletes mp4s.

Takes a backup of the chapter-video store and writes a restore script first.
Default is dry-run. --write applies the status change (reason + timestamp).
Does not touch daily-social pack media or APPROVED.json.
"""
from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path
from typing import Any

from tools.rejected_clip_shas import (
    JOB_STATE_SUPERSEDED,
    REJECTED_CLIP_RECORDS,
    is_rejected_clip_sha,
    normalize_clip_sha,
    rejected_clip_reason,
)

DEFAULT_STORE = Path(r"C:\Users\David\Documents\Automation tool\output\chapter-video")
DEFAULT_BACKUP_PARENT = Path(r"C:\Users\David\Documents\Automation tool\backups")

_SHA_KEYS = (
    "result_video_sha256",
    "video_sha256",
    "asset_sha256",
    "presented_sha256",
    "output_sha256",
    "sha256",
)


def _iter_job_json(store_root: Path) -> list[Path]:
    paths: list[Path] = []
    if not store_root.is_dir():
        return paths
    for folder in ("i2v_jobs", "presentation_jobs", "media_records"):
        root = store_root / folder
        if root.is_dir():
            paths.extend(sorted(root.glob("*.json")))
        # also one level down (backend folder)
    for backend in store_root.iterdir() if store_root.is_dir() else []:
        if not backend.is_dir():
            continue
        for folder in ("i2v_jobs", "presentation_jobs", "media_records"):
            root = backend / folder
            if root.is_dir():
                paths.extend(sorted(root.glob("*.json")))
    # unique
    uniq = []
    seen = set()
    for p in paths:
        key = str(p.resolve())
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def _collect_shas(data: Any) -> list[str]:
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if key in _SHA_KEYS and isinstance(value, str) and len(value.strip()) >= 40:
                found.append(value)
            elif isinstance(value, (dict, list)):
                found.extend(_collect_shas(value))
        result = data.get("result")
        if isinstance(result, dict):
            found.extend(_collect_shas(result))
    elif isinstance(data, list):
        for item in data:
            found.extend(_collect_shas(item))
    return found


def find_rejected_jobs(store_root: Path) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for path in _iter_job_json(Path(store_root)):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        shas = [normalize_clip_sha(s) for s in _collect_shas(data)]
        matched = [s for s in shas if is_rejected_clip_sha(s)]
        if not matched:
            continue
        reason = rejected_clip_reason(matched[0]) or ""
        hits.append({
            "path": str(path),
            "state": data.get("state") or data.get("status"),
            "already_superseded": str(data.get("state") or data.get("status") or "").upper() == JOB_STATE_SUPERSEDED,
            "matched_shas": matched,
            "reason": reason,
            "idempotency_key": data.get("idempotency_key") or data.get("pipeline_key"),
        })
    return hits


def backup_store(store_root: Path, backup_root: Path) -> Path:
    backup_root = Path(backup_root)
    if backup_root.exists():
        raise FileExistsError(f"backup already exists: {backup_root}")
    shutil.copytree(store_root, backup_root)
    restore = backup_root.parent / (backup_root.name + "-RESTORE.ps1")
    restore.write_text(
        "# Restore the chapter-video store from this backup. Does not delete mp4s in place; replaces JSON + tree.\n"
        f"$src = {json.dumps(str(backup_root))}\n"
        f"$dst = {json.dumps(str(Path(store_root).resolve()))}\n"
        "if (-not (Test-Path $src)) { throw \"backup missing: $src\" }\n"
        "Copy-Item -Recurse -Force $src\\* $dst\n"
        "Write-Host \"Restored $dst from $src\"\n",
        encoding="utf-8",
    )
    (backup_root / "RESTORE.txt").write_text(str(restore), encoding="utf-8")
    return restore


def mark_superseded(hits: list[dict[str, Any]], *, when: str) -> list[dict[str, Any]]:
    updated = []
    for hit in hits:
        path = Path(hit["path"])
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            continue
        data["state"] = JOB_STATE_SUPERSEDED
        data["superseded_reason"] = hit["reason"]
        data["superseded_at"] = when
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        updated.append({**hit, "state": JOB_STATE_SUPERSEDED, "superseded_at": when})
    return updated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mark rejected-clip cache jobs SUPERSEDED (dry-run default).")
    parser.add_argument("--store-root", default=str(DEFAULT_STORE))
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--backup-dir", default="")
    args = parser.parse_args(argv)
    store = Path(args.store_root)
    hits = find_rejected_jobs(store)
    report: dict[str, Any] = {
        "dry_run": not args.write,
        "store_root": str(store),
        "rejected_sha_count": len({r["sha256"].lower() for r in REJECTED_CLIP_RECORDS}),
        "jobs": hits,
        "mp4s_kept": True,
    }
    if args.write:
        stamp = time.strftime("%Y-%m-%d-%H%M%S")
        backup = Path(args.backup_dir) if args.backup_dir else (
            DEFAULT_BACKUP_PARENT / f"rejected-clip-store-{stamp}"
        )
        restore = backup_store(store, backup)
        when = time.strftime("%Y-%m-%d %H:%M:%S")
        updated = mark_superseded(hits, when=when)
        report["backup_dir"] = str(backup)
        report["restore"] = str(restore)
        report["updated"] = updated
        report["dry_run"] = False
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
