"""Safe, scheduled builder for daily-social packs (wrapper around tools/weekday_cadence_runner.py).

Nothing else builds packs after the hand-run ``run-now*.ps1`` scripts. This wrapper builds ONE date at a time into a staging folder and only
swaps it into ``daily-social/<date>`` when the whole pack passes:

  * manifest status ready, summary expected == ready == len(items), held == 0, every item ready with no hold_reason;
  * every media file listed in the manifest exists and is non-empty;
  * every still matches (by sha256) a ``*.v2provenance.json`` whose ``lora_sha256`` is a kohya LoRA pin;
  * every clip is at least 3 s (ffprobe; a failed probe fails the pack).

A pack that already exists and passes is left alone unless --force. A pack that exists but fails is replaced only by a passing build, and the
old one is kept as ``<date>-prev-<run>``. Any partial/held/failed build exits non-zero and leaves the live pack untouched.

A pack with ``APPROVED.json`` (who, when, manifest sha) is never rebuilt or swapped without --force, even if validation later fails. In that
case the run logs ``approved_pack_failed_validation`` and exits non-zero. ``--approve DATE --by NAME`` and ``--unapprove DATE`` write or
remove the marker and record the action in the status file.

At startup, if ``<date>`` is missing, recovery prefers a ``-prev-`` whose ``APPROVED.json`` manifest SHA still matches, then a finished
staging pack that passed validation, then the newest ``-prev-`` that passes validation. Candidates are validated before they are restored.
If none validate, nothing is restored, the run logs ``RECOVERY_NO_VALID_CANDIDATE``, and it exits non-zero. Cleanup keeps the newest 2 ``-prev-`` folders per date and deletes staging
folders older than 3 days that never got swapped in. Live packs and any pack with ``APPROVED.json`` are never deleted.

Layout: the runner writes ``<root>/daily-social/<date>``, so staging is ``daily-social/<date>.staging-<run>`` used as the runner's --root; the
finished pack is ``daily-social/<date>.staging-<run>/daily-social/<date>`` and is renamed into place (manifest media paths are relative).

The scheduled task should run the thin CRLF wrapper ``grok-jobs/daily_pack_build.py``, which imports ``tools.daily_pack_build.main`` (use
``write_task_wrapper`` to emit it).

Exit codes: 0 ok / skipped / another run active; 1 partial, held, failed, or approved_pack_failed_validation; 4 refused (today or earlier);
5 GPU_BUSY (preflight kept refusing for the whole retry budget: every 15 min for up to 4 h).

Files (all under grok-jobs/): daily_pack_build_log.json (run history), daily_pack_build_status.json (last run, last success date, next
expected run, dates still missing in the window, missed-run markers, approved packs), daily_pack_build.lock.

    python daily_pack_build.py --next 5                      # scheduled use
    python daily_pack_build.py --date 2026-12-08 --date 2026-12-09
    python daily_pack_build.py --approve 2026-12-08 --by Research
    python daily_pack_build.py --unapprove 2026-12-08
    python daily_pack_build.py --replace-item 2026-12-08 --item EN-tiktok --from new/EN-tiktok.mp4 --by Research   # clip: stays approved
    python daily_pack_build.py --review 2026-12-08 --item EN-tiktok --by Social                 # SHA-bound review, then re-seals

Posting must use the machine-readable hold, not pack ``ok``::

    from tools.daily_pack_build import postable_items
    postable_items("C:/Users/David/Documents/Automation tool/daily-social/2026-12-08")

``validate_pack`` returns per-item ``postable`` (bool) and ``postableItems`` (the ids a poster may post). A rejected clip,
a NEEDS_REVIEW item, a reviewed-SHA mismatch, a missing file, or a blocked item has postable false; pack ``ok`` is unchanged
so stills in the same pack still post. ``--status`` copies ``postableItems`` (per date). ``--by`` on a review is an audit
trail only (OS user and hostname are recorded beside the name; the name is not authenticated).
    python daily_pack_build.py --status                      # refresh the status file only
    python daily_pack_build.py --next 5 --dry-run            # plan only, nothing written
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import hashlib
import json
import os
import re
import socket
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from tools.media_validity import MIN_SOCIAL_VIDEO_SECONDS as MIN_CLIP_SECONDS
from tools.pack_posted import POSTED_LOCK_NAME, POSTED_NAME, read_posted
from tools.rejected_clip_shas import is_rejected_clip_sha, rejected_clip_reason

DEFAULT_ROOT = r"C:\Users\David\Documents\Automation tool"
KOHYA_LORA_SHAS = frozenset({
    "D5D22D74E4D1669198C148BA36AA69D98BD231E36D6414578DF9310969FE85FF",  # Main Posts kohya
    "9EE8DE743D68375F2DC4B27DD3ECCDB29CB1D5EAE178D5DC11F68E71B362B388",  # realistic kohya
})
GPU_RETRY_INTERVAL_SECONDS = 15 * 60
GPU_RETRY_MAX_SECONDS = 4 * 60 * 60
RUN_SLOTS = ((1, 0), (5, 0))  # local times of the scheduled triggers
MISSED_GRACE_SECONDS = 30 * 60
DEFAULT_MIN_DATE = "2026-12-07"  # first day of the bank; earlier dates are never "missing"
DEFAULT_WINDOW_DAYS = 5  # --next 5 covers through next week's Friday
STILL_EXT = {".png", ".jpg", ".jpeg", ".webp"}
CLIP_EXT = {".mp4", ".mov", ".webm", ".mkv"}
GPU_BUSY_MARKERS = ("GPU_PREFLIGHT:RESEARCH_PROCESS_RUNNING", "GPU_PREFLIGHT:PORT_", "PROCESS_LIST_UNAVAILABLE")
RUNNER_TIMEOUT_SECONDS = 3 * 60 * 60
LOCK_STALE_SECONDS = 12 * 60 * 60
LOG_KEEP = 300
APPROVED_NAME = "APPROVED.json"
REVIEWS_NAME = "REVIEWS.json"
# posted.json (Social's post links/times, tools/pack_posted.py) is never part of the approval hash: only manifest.json is hashed.
PACK_HASH_IGNORED_FILES = frozenset({POSTED_NAME, POSTED_LOCK_NAME})
REVIEW_STATE_KEY = "review_state"
REVIEW_STATE_NEEDS_REVIEW = "NEEDS_REVIEW"
REVIEW_STATE_REVIEWED = "REVIEWED"
CLIP_SIDECAR_SUFFIX = ".clip.json"
CLIP_SPEC_DEFAULT = (1080, 1920)
CLIP_BACKUP_DIRNAME = ("backups", "pack-clip-replace")
IDENTITY_NEEDS_REVIEW_PREFIX = "IDENTITY_NEEDS_REVIEW:"
PASS_VERDICTS = frozenset({"pass", "passed", "ok", "approve", "approved"})
RESTORE_PS1 = "\r\n".join([
    "$ErrorActionPreference = 'Stop'",
    "$here = Split-Path -Parent $MyInvocation.MyCommand.Path",
    "$map = Get-Content -LiteralPath (Join-Path $here 'restore.json') -Raw | ConvertFrom-Json",
    "foreach ($e in @($map.restore)) { Copy-Item -LiteralPath (Join-Path $here $e.backup) -Destination $e.live -Force; Write-Host \"restored $($e.live)\" }",
    "foreach ($p in @($map.remove)) { if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force; Write-Host \"removed $p\" } }",
    "",
])
SIDECAR_PATH_KEYS = frozenset({
    "IMAGE_PATH", "image_path", "output_path", "output_identity", "outputIdentity", "QUARANTINE_PATH",
})
PREV_KEEP = 2
STAGING_MAX_AGE_DAYS = 3

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_GPU_BUSY = 0, 1, 4, 5

DATE_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")
PREV_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-prev-(.+)$")
STAGING_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.staging-(.+)$")
ITEMPREV_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-itemprev-(.+)$")
REPLACE_STAGING_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.replace-staging-(.+)$")

WRAPPER_SOURCE = "\n".join([
    '"""Thin entry point for the AzureInkbladeDailyPack task. Implementation: tools/daily_pack_build.py."""',
    "from __future__ import annotations",
    "",
    "import sys",
    "from pathlib import Path",
    "",
    "_ROOT = Path(__file__).resolve().parents[1]",
    "if str(_ROOT) not in sys.path:",
    "    sys.path.insert(0, str(_ROOT))",
    "",
    "from tools.daily_pack_build import main",
    "",
    'if __name__ == "__main__":',
    "    raise SystemExit(main())",
    "",
])


# ---------------------------------------------------------------- small helpers
def _say(message: str) -> None:
    try:
        if sys.stdout is not None:
            print(message, flush=True)
    except Exception:
        pass


def _iso(value: dt.datetime) -> str:
    return value.isoformat(timespec="seconds")


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_date(value: str) -> dt.date:
    return dt.date.fromisoformat(str(value).strip())


def window_dates(today: dt.date, count: int, min_date: str | None = DEFAULT_MIN_DATE) -> list[str]:
    """The next ``count`` weekdays after ``today`` (and not before ``min_date``)."""
    start = today + dt.timedelta(days=1)
    if min_date:
        start = max(start, parse_date(min_date))
    out: list[str] = []
    day = start
    while len(out) < max(0, int(count)):
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += dt.timedelta(days=1)
    return out


def next_expected_run(now: dt.datetime) -> dt.datetime:
    for offset in (0, 1):
        day = (now + dt.timedelta(days=offset)).date()
        for hour, minute in RUN_SLOTS:
            slot = now.replace(year=day.year, month=day.month, day=day.day, hour=hour, minute=minute, second=0, microsecond=0)
            if slot > now:
                return slot
    raise RuntimeError("no slot")  # pragma: no cover


def missed_slots(last_run_at: str | None, now: dt.datetime) -> list[str]:
    """Scheduled slots (last 48 h, past the grace period) after the last recorded run with no run recorded since."""
    try:
        last = dt.datetime.fromisoformat(last_run_at) if last_run_at else None
    except ValueError:
        last = None
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=now.tzinfo)
    out: list[str] = []
    if last is None:  # never ran: nothing to compare against
        return out
    for back in (2, 1, 0):
        day = (now - dt.timedelta(days=back)).date()
        for hour, minute in RUN_SLOTS:
            slot = now.replace(year=day.year, month=day.month, day=day.day, hour=hour, minute=minute, second=0, microsecond=0)
            if slot + dt.timedelta(seconds=MISSED_GRACE_SECONDS) > now or slot < now - dt.timedelta(hours=48):
                continue
            if last < slot:
                out.append(_iso(slot))
    return out


def pid_alive(pid: int) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return k32.GetLastError() == 5  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def write_task_wrapper(path: Path) -> Path:
    """Write the thin CRLF grok-jobs entry point that imports tools.daily_pack_build.main (UTF-8, no BOM)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = WRAPPER_SOURCE.replace("\r\n", "\n").replace("\n", "\r\n")
    if not text.endswith("\r\n"):
        text += "\r\n"
    path.write_bytes(text.encode("utf-8"))
    return path


# ---------------------------------------------------------------- source commit
def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=str(root), capture_output=True, timeout=120)
    if done.returncode != 0:
        raise RuntimeError("git " + " ".join(args) + " failed: " + done.stderr.decode("utf-8", "replace")[:300])
    return done.stdout.decode("utf-8", "replace")


_DIRTY_SKIP_PREFIXES = ("backups/", "daily-social/", "grok-jobs/", "logs/", "node_modules/", ".venv", "__pycache__/", ".pytest_cache/")
_UNTRACKED_CODE_PREFIXES = ("tools/", "scripts/", "tests/")
_UNTRACKED_CODE_EXT = {".py", ".ps1", ".js", ".json", ".html", ".css", ".md", ".cmd"}


def git_state(root: Path, git: Callable[..., str] | None = None) -> dict[str, Any]:
    """Real tree state: HEAD, plus ``+dirty:<hash12>`` over the modified/untracked code files when the tree is not clean.

    The hash covers (path, sha256) of tracked files that differ from HEAD and of untracked code files under tools/, scripts/ and tests/
    (hand-applied files). Logs, backups, packs and grok-jobs are ignored. Deterministic for identical content.
    """
    run = git or (lambda *a: _git(root, *a))
    head = run("rev-parse", "HEAD").strip()
    raw = run("status", "--porcelain=v1", "-z", "--untracked-files=all")
    entries = [e for e in raw.split("\0") if e]
    files: list[str] = []
    skip_next = False
    for entry in entries:
        if skip_next:  # rename source path
            skip_next = False
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            skip_next = True
        norm = path.replace("\\", "/")
        if norm.startswith(_DIRTY_SKIP_PREFIXES) or "/__pycache__/" in norm or norm.endswith(".pyc"):
            continue
        if code == "??":
            if not norm.startswith(_UNTRACKED_CODE_PREFIXES) or Path(norm).suffix.lower() not in _UNTRACKED_CODE_EXT:
                continue
        files.append(norm)
    files = sorted(set(files))
    if not files:
        return {"head": head, "dirty": False, "dirtyFiles": [], "sourceCommit": head}
    digest = hashlib.sha256()
    for rel in files:
        target = Path(root) / rel
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update((sha256_file(target) if target.is_file() else "DELETED").encode("ascii") + b"\0")
    return {"head": head, "dirty": True, "dirtyFiles": files, "sourceCommit": f"{head}+dirty:{digest.hexdigest()[:12]}"}


# ---------------------------------------------------------------- pack validation
def default_probe_duration(path: Path) -> float | None:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tools.video_frame_probe import resolve_ffprobe  # type: ignore

        ffprobe = resolve_ffprobe()
    except Exception:
        ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        done = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return float(done.stdout.strip())
    except Exception:
        return None


def _manifest_media(item: Mapping[str, Any]) -> list[str]:
    media = item.get("media")
    out: list[str] = []
    if isinstance(media, str):
        out.append(media)
    elif isinstance(media, Mapping):
        out.extend(str(v) for v in media.values() if isinstance(v, str))
    elif isinstance(media, Sequence):
        for entry in media:
            if isinstance(entry, str):
                out.append(entry)
            elif isinstance(entry, Mapping):
                for key in ("path", "file", "relative_path", "relativePath"):
                    if isinstance(entry.get(key), str):
                        out.append(entry[key])
                        break
    return out


def _resolve_ffprobe() -> str | None:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tools.video_frame_probe import resolve_ffprobe  # type: ignore

        return resolve_ffprobe()
    except Exception:
        return shutil.which("ffprobe")


def default_probe_size(path: Path) -> tuple[int, int] | None:
    """(width, height) of the first video stream via ffprobe, or None when it cannot be read."""
    ffprobe = _resolve_ffprobe()
    if not ffprobe:
        return None
    try:
        done = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
             "-of", "csv=p=0:s=x", str(path)], capture_output=True, text=True, timeout=60)
        width, height = done.stdout.strip().splitlines()[0].split("x")[:2]
        return int(width), int(height)
    except Exception:
        return None


def clip_rels(item: Mapping[str, Any]) -> list[str]:
    return [rel for rel in _manifest_media(item) if Path(rel).suffix.lower() in CLIP_EXT]


def pack_clip_spec(manifest: Mapping[str, Any] | None) -> tuple[int, int]:
    """The pack's clip size: manifest clipSpec / config clip_width+clip_height, else 1080x1920."""
    manifest = manifest or {}
    for holder in (manifest.get("clipSpec"), manifest.get("config")):
        if isinstance(holder, Mapping):
            width = holder.get("width", holder.get("clip_width"))
            height = holder.get("height", holder.get("clip_height"))
            try:
                if width and height:
                    return int(width), int(height)
            except (TypeError, ValueError):
                continue
    return CLIP_SPEC_DEFAULT


def pack_files_digest(pack_dir: Path) -> str:
    """SHA-256 over every pack file (relative path + content) except posted.json and its lock."""
    pack_dir = Path(pack_dir)
    h = hashlib.sha256()
    for path in sorted((p for p in pack_dir.rglob("*") if p.is_file()), key=lambda p: p.relative_to(pack_dir).as_posix()):
        if path.name in PACK_HASH_IGNORED_FILES or path.name.endswith(".tmp") or ".tmp-" in path.name:
            continue
        h.update(path.relative_to(pack_dir).as_posix().encode("utf-8") + b"\0")
        h.update(sha256_file(path).encode("ascii") + b"\0")
    return h.hexdigest()


def _item_label(item: Mapping[str, Any], index: int) -> str:
    return str(item.get("id") or item.get("slot") or item.get("label") or index)


def clip_needs_review(pack_dir: Path, label: str, item: Mapping[str, Any],
                      approval: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Clips of an item that still need a SHA-bound human review.

    An item is flagged NEEDS_REVIEW (set by a clip --replace-item). It is cleared only by a passing review (REVIEWS.json or
    APPROVED.json reviews) whose sha256 equals the clip's current sha. An item marked REVIEWED whose clip no longer matches
    ``reviewed_sha256`` is flagged again.
    """
    state = str(item.get(REVIEW_STATE_KEY) or "").strip().upper()
    if state not in {REVIEW_STATE_NEEDS_REVIEW, REVIEW_STATE_REVIEWED}:
        return []
    rels = clip_rels(item)
    out: list[dict[str, Any]] = []
    if not rels:
        # REVIEWED with no clip is also a fail-closed pending review (nothing to bind a SHA to).
        return [{"id": label, "media": "", "sha256": "", "verdict": "NEEDS_REVIEW"}]
    reviewed_sha = str(item.get("reviewed_sha256") or "").strip().lower()
    for rel in rels:
        path = Path(pack_dir) / rel
        sha = sha256_file(path) if path.is_file() else ""
        if state == REVIEW_STATE_REVIEWED:
            # Fail closed: an empty or missing reviewed_sha256 never counts as a review.
            # The REVIEWED status and SHA must also match a real REVIEWS.json / APPROVED.reviews
            # record (same item, SHA, and a reviewer).
            if not reviewed_sha or not sha or sha.lower() != reviewed_sha:
                out.append({"id": label, "media": rel, "sha256": sha, "verdict": "NEEDS_REVIEW"})
            elif not reviewed_item_has_matching_record(pack_dir, label, sha):
                out.append({"id": label, "media": rel, "sha256": sha, "verdict": "REVIEW_RECORD_MISSING"})
            continue
        if sha and (pack_approval_clears_identity(approval, label, sha) or item_review_clears(Path(pack_dir), label, sha)):
            continue
        out.append({"id": label, "media": rel, "sha256": sha, "verdict": "NEEDS_REVIEW"})
    return out


def item_level_report(pack_dir: Path, items: Sequence[Any], approval: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Per-item status that never changes the pack-level ``ok``: rejected clip SHAs and clips awaiting a SHA-bound review.

    ``itemStatus[id] = {"ok", "postable", "reasons"}``. ``blockedItems`` are rejected or pending-review ids.
    ``postable`` is false for a rejected SHA, NEEDS_REVIEW, a reviewed-SHA mismatch, a missing file, a blocked item,
    or an item that is not ready / is held. ``postableItems`` is the ids a posting path may post. None of this changes pack ``ok``.
    """
    pack_dir = Path(pack_dir)
    status: dict[str, dict[str, Any]] = {}
    rejected: list[dict[str, Any]] = []
    needs: list[dict[str, Any]] = []
    sha_cache: dict[str, str] = {}

    def sha_of(rel: str) -> str:
        if rel not in sha_cache:
            path = pack_dir / rel
            sha_cache[rel] = sha256_file(path) if path.is_file() else ""
        return sha_cache[rel]

    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        label = _item_label(item, index)
        reasons: list[str] = []
        if str(item.get("status")) != "ready":
            reasons.append(f"ITEM_NOT_READY:{label}:{item.get('status')}")
        if item.get("hold_reason"):
            reasons.append(f"ITEM_HELD:{label}:{item.get('hold_reason')}")
        for rel in _manifest_media(item):
            path = pack_dir / rel
            if not path.is_file() or path.stat().st_size <= 0:
                reasons.append(f"MEDIA_MISSING:{label}:{rel}")
        for rel in clip_rels(item):
            sha = sha_of(rel)
            if sha and is_rejected_clip_sha(sha):
                rejected.append({"id": label, "media": rel, "sha256": sha, "reason": rejected_clip_reason(sha)})
                reasons.append(f"REJECTED_CLIP_SHA:{label}:{rel}")
        for rec in clip_needs_review(pack_dir, label, item, approval):
            needs.append(rec)
            if rec.get("verdict") == "REVIEW_RECORD_MISSING":
                reasons.append(f"REVIEW_RECORD_MISSING:{label}:{rec['media']}")
            else:
                reasons.append(f"NEEDS_REVIEW:{label}:{rec['media']}")
        blocked_here = any(r.startswith(("REJECTED_CLIP_SHA:", "NEEDS_REVIEW:", "REVIEW_RECORD_MISSING:")) for r in reasons)
        postable = not reasons
        status[label] = {"ok": not reasons, "postable": postable, "reasons": reasons, "blocked": blocked_here}
    blocked = sorted({r["id"] for r in rejected} | {r["id"] for r in needs})
    postable_ids = [label for label, rec in status.items() if rec.get("postable")]
    return {"itemStatus": status, "rejectedItems": rejected, "needsReviewItems": needs,
            "blockedItems": blocked, "postableItems": postable_ids}


def postable_items(pack_dir: str | os.PathLike[str],
                   probe_duration: Callable[[Path], float | None] | None = None,
                   *,
                   platform: str | None = None) -> list[str]:
    """Item ids that any posting path may post, in manifest order.

    This is the machine-readable hold. Call it instead of using pack ``ok`` or ``classify_pack``.
    Returns an empty list when the pack or manifest is missing, when ``APPROVED.json`` is missing
    or ``approval_problems()`` is non-empty (edited marker, manifest hash change, draft status),
    or when a REVIEWED item has no matching review record. Stills in the same pack stay listed
    when they are ready. Pass ``platform`` to exclude items already recorded in posted.json for
    that platform.

    Does not write anything.
    """
    pack_dir = Path(pack_dir)
    if not pack_dir.is_dir():
        return []
    approval = read_approval(pack_dir)
    if approval is None or approval_problems(pack_dir, approval, probe_duration):
        return []
    ids = list(validate_pack(pack_dir, probe_duration).get("postableItems") or [])
    if platform:
        from tools.pack_posted import read_posted
        plat = str(platform).strip().lower()
        posted = {
            str(row.get("item"))
            for row in (read_posted(pack_dir).get("posts") or [])
            if isinstance(row, dict) and str(row.get("platform") or "").strip().lower() == plat
        }
        ids = [i for i in ids if i not in posted]
    return ids


def review_audit_fields(by: str) -> dict[str, Any]:
    """OS user and hostname recorded beside ``--by``. Audit trail only, not authentication.

    Anyone who can run ``--review`` / ``--approve --by NAME`` is recorded as NAME plus the process OS user and host.
    The name is not verified. ``by_authenticated`` is always False.
    """
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    try:
        host = socket.gethostname()
    except Exception:
        host = ""
    return {"by": str(by), "by_os_user": str(user), "by_host": str(host), "by_authenticated": False}


def clip_sidecar_path(clip: Path) -> Path:
    return clip.with_name(clip.name + CLIP_SIDECAR_SUFFIX)


def clip_sidecar_problems(sidecar: Mapping[str, Any] | None, item: Mapping[str, Any], clip_sha: str, *,
                          date: str = "", item_id: str = "") -> tuple[list[str], str]:
    """Problems with a replacement clip's sidecar and the structured-intent profile it declares.

    Needs structured intent fields that classify to a profile, a declared ``prompt_profile`` equal to that profile, a profile equal
    to the one the pack item implies, and an ``asset_sha256`` equal to the file.
    """
    from tools.backfill_pack_clip_intent import structured_intent_from_pack_item
    from tools.wan_clip_profile import PROFILE_INTENT_MISSING, classify_wan_profile, structured_fields_from_mapping

    if not isinstance(sidecar, Mapping) or not sidecar:
        return ["CLIP_SIDECAR_MISSING"], ""
    problems: list[str] = []
    profile = classify_wan_profile(**structured_fields_from_mapping(sidecar))
    if profile == PROFILE_INTENT_MISSING:
        problems.append("CLIP_SIDECAR_INTENT_MISSING")
    declared = str(sidecar.get("prompt_profile") or "").strip()
    if not declared:
        problems.append("CLIP_SIDECAR_PROFILE_MISSING")
    elif profile != PROFILE_INTENT_MISSING and declared != profile:
        problems.append(f"CLIP_SIDECAR_PROFILE_FIELD_MISMATCH:declared={declared}:structured={profile}")
    item_profile = str(structured_intent_from_pack_item(item).get("prompt_profile") or "")
    if item_profile == PROFILE_INTENT_MISSING or not item_profile:
        problems.append("ITEM_INTENT_MISSING")
    elif profile != PROFILE_INTENT_MISSING and profile != item_profile:
        problems.append(f"CLIP_PROFILE_MISMATCH:sidecar={profile}:item={item_profile}")
    claimed = str(sidecar.get("asset_sha256") or sidecar.get("output_sha256") or "").strip().lower()
    if claimed != str(clip_sha).lower():
        problems.append(f"CLIP_SIDECAR_SHA_MISMATCH:sidecar={claimed or 'EMPTY'}:file={clip_sha}")
    for key, want in (("date", date), ("item_id", item_id)):
        got = sidecar.get(key)
        if want and got not in (None, "") and str(got) != want:
            problems.append(f"CLIP_SIDECAR_WRONG_{key.upper()}:{got}!={want}")
    return problems, profile


def validate_pack(pack_dir: Path, probe_duration: Callable[[Path], float | None] | None = None,
                  min_clip_seconds: float = MIN_CLIP_SECONDS, *, check_identity: bool = True,
                  strict_rejected: bool = False) -> dict[str, Any]:
    """Return {"ok": bool, "reasons": [...], "identityOnly": bool, ...}. Fails closed on anything unreadable.

    Item-level fields (they never change ``ok``): ``itemStatus`` {id: {ok, postable, reasons}}, ``rejectedItems``,
    ``needsReviewItems``, ``blockedItems`` and ``postableItems`` (the ids a posting path may post; see ``postable_items``).
    With ``strict_rejected`` a rejected clip also fails the whole pack (used for builds and new approvals, never for status).

    When check_identity is true (the default), a still whose identity verdict is not a pass
    (REJECT_REVIEW, FAIL_CLOSED, missing, unknown, malformed) fails the pack unless a recorded
    human review has cleared that still.
    """
    probe = probe_duration or default_probe_duration
    pack_dir = Path(pack_dir)
    reasons: list[str] = []
    manifest = _read_json(pack_dir / "manifest.json")
    if not isinstance(manifest, dict):
        return {"ok": False, "reasons": ["MANIFEST_MISSING_OR_UNREADABLE"], "items": 0, "itemStatus": {},
                "rejectedItems": [], "needsReviewItems": [], "blockedItems": [], "postableItems": []}
    if str(manifest.get("status")) != "ready":
        reasons.append(f"MANIFEST_STATUS:{manifest.get('status')}")
    summary = manifest.get("summary") if isinstance(manifest.get("summary"), dict) else {}
    items = manifest.get("items") if isinstance(manifest.get("items"), list) else []
    if not items:
        reasons.append("NO_ITEMS")
    expected, ready, held = summary.get("expected"), summary.get("ready"), summary.get("held")
    if expected is None or ready is None or expected != ready or expected != len(items):
        reasons.append(f"SUMMARY_NOT_COMPLETE:expected={expected}:ready={ready}:items={len(items)}")
    if held:
        reasons.append(f"HELD:{held}")
    if (manifest.get("mediaPreflight") or {}).get("ok") is False:
        reasons.append("MEDIA_PREFLIGHT:" + str((manifest.get("mediaPreflight") or {}).get("reason")))
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            reasons.append(f"ITEM_INVALID:{index}")
            continue
        label = str(item.get("id") or item.get("slot") or item.get("label") or index)
        if str(item.get("status")) != "ready":
            reasons.append(f"ITEM_NOT_READY:{label}:{item.get('status')}")
        if item.get("hold_reason"):
            reasons.append(f"ITEM_HELD:{label}:{item.get('hold_reason')}")

    prov_by_sha: dict[str, str] = {}
    for prov_path in (pack_dir / "media").rglob("*.v2provenance.json") if (pack_dir / "media").is_dir() else []:
        prov = _read_json(prov_path)
        if isinstance(prov, dict) and prov.get("output_sha256"):
            if str(prov.get("execution_status", "success")).lower() in {"success", "succeeded", "ok", "completed"}:
                prov_by_sha[str(prov["output_sha256"]).lower()] = str(prov.get("lora_sha256") or "").upper()

    seen: set[str] = set()
    stills = clips = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        for rel in _manifest_media(item):
            if rel in seen:
                continue
            seen.add(rel)
            path = pack_dir / rel
            if not path.is_file() or path.stat().st_size <= 0:
                reasons.append(f"MEDIA_MISSING:{rel}")
                continue
            ext = path.suffix.lower()
            if ext in STILL_EXT:
                stills += 1
                lora = prov_by_sha.get(sha256_file(path).lower())
                if lora is None:
                    reasons.append(f"STILL_PROVENANCE_MISSING:{rel}")
                elif lora not in KOHYA_LORA_SHAS:
                    reasons.append(f"STILL_LORA_SHA_NOT_KOHYA:{rel}:{lora or 'EMPTY'}")
            elif ext in CLIP_EXT:
                clips += 1
                seconds = probe(path)
                if seconds is None:
                    reasons.append(f"CLIP_PROBE_FAILED:{rel}")
                elif seconds < min_clip_seconds:
                    reasons.append(f"CLIP_TOO_SHORT:{rel}:{seconds:.2f}s")
    approval = read_approval(pack_dir)
    identity_reasons: list[str] = []
    if check_identity:
        raw_identity, _flagged = identity_issues(pack_dir, items, approval)
        # A pending clip review is item-level (itemStatus / needsReviewItems), not a pack failure.
        identity_reasons = [r for r in raw_identity if not str(r).startswith(IDENTITY_NEEDS_REVIEW_PREFIX)]
        reasons.extend(identity_reasons)
    report = item_level_report(pack_dir, items, approval)
    if strict_rejected:
        reasons.extend(f"REJECTED_CLIP_SHA:{r['id']}:{r['media']}" for r in report["rejectedItems"])
    identity_only = identity_only_reasons(reasons)
    return {"ok": not reasons, "reasons": reasons, "items": len(items), "stills": stills, "clips": clips,
            "sourceCommit": manifest.get("sourceCommit"), "identityOnly": identity_only,
            "identityReasons": identity_reasons, **report,
            "posted": [{k: p.get(k) for k in ("item", "platform", "url", "posted_at")}
                       for p in read_posted(pack_dir)["posts"] if isinstance(p, dict)]}


def looks_gpu_busy(manifest: Mapping[str, Any] | None, output_text: str) -> str | None:
    """The media preflight refused because a Research process/ComfyUI holds the GPU. Returns the marker text, else None."""
    haystacks: list[str] = [output_text or ""]
    if isinstance(manifest, Mapping):
        pre = manifest.get("mediaPreflight")
        if isinstance(pre, Mapping):
            haystacks.append(str(pre.get("reason") or ""))
        for item in manifest.get("items") or []:
            if isinstance(item, Mapping):
                haystacks.append(str(item.get("hold_reason") or ""))
    for text in haystacks:
        for marker in GPU_BUSY_MARKERS:
            index = text.find(marker)
            if index >= 0:
                return text[index:index + 160].splitlines()[0]
    return None


# ---------------------------------------------------------------- identity verdicts
IDENTITY_PASS_DECISIONS = frozenset({"PASS", "UNSPECIFIED_OK"})
IDENTITY_FAIL_DECISIONS = frozenset({"REJECT_REVIEW", "FAIL_CLOSED"})
IDENTITY_SKIP_MARKERS = (
    "IDENTITY_CHECK_SKIPPED:SCENERY_ONLY",
    "IDENTITY_CHECK_SKIPPED:NOT_GOVERNED_DEPICTION",
)
IDENTITY_REVIEW_PREFIX = "IDENTITY_REVIEW_NOTE"
PRIOR_REVIEW_SIDECAR_SUFFIX = ".identity_review_record.json"
PRIOR_REVIEW_HASH_FIELDS = (
    "IMAGE_SHA256", "CHARACTER_ID", "IDENTITY_CONTRACT_ID", "IDENTITY_CONTRACT_VERSION",
    "VERIFIER_DECISION", "HUMAN_REVIEW_STATUS", "TIMESTAMP", "REVIEWER",
)


def is_identity_reason(reason: str) -> bool:
    return str(reason).startswith("IDENTITY_")


def identity_only_reasons(reasons: Sequence[str]) -> bool:
    return bool(reasons) and all(is_identity_reason(r) for r in reasons)


def _review_record_hash(record: Mapping[str, Any]) -> str:
    canon = {k: str(record.get(k, "") or "").strip() for k in PRIOR_REVIEW_HASH_FIELDS}
    canon["IMAGE_SHA256"] = canon["IMAGE_SHA256"].lower()
    blob = json.dumps(canon, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def parse_identity_note_decisions(note: str) -> list[str]:
    """Decision tokens from a manifest identity_review_note. Worst-case later wins the item."""
    found: list[str] = []
    for part in str(note or "").split("|"):
        part = part.strip()
        if not part:
            continue
        if any(marker in part for marker in IDENTITY_SKIP_MARKERS):
            found.append("SKIPPED_OK")
            continue
        if IDENTITY_REVIEW_PREFIX in part or "decision=" in part.lower():
            match = re.search(r"decision=([A-Za-z0-9_]+)", part, re.I)
            found.append(match.group(1).upper() if match else "MALFORMED")
            continue
        if part.startswith("IDENTITY_"):
            found.append("UNKNOWN")
    return found


def read_still_identity_decision(still: Path) -> str | None:
    """VERIFIER_DECISION from an identity_preservation sidecar, matched by path or sha256. None if absent."""
    still = Path(still)
    candidates = [Path(str(still) + ".identity_preservation.json"), still.with_name(still.name + ".identity_preservation.json")]
    data = None
    for cand in candidates:
        if cand.is_file():
            data = _read_json(cand)
            break
    if not isinstance(data, dict) and still.is_file() and still.parent.is_dir():
        sha = sha256_file(still).lower()
        for cand in still.parent.glob("*.identity_preservation.json"):
            rec = _read_json(cand)
            if isinstance(rec, dict) and str(rec.get("IMAGE_SHA256") or "").lower() == sha:
                data = rec
                break
    if not isinstance(data, dict):
        return None
    raw = data.get("VERIFIER_DECISION") if data.get("VERIFIER_DECISION") not in (None, "") else data.get("IDENTITY_VERIFIER_DECISION")
    if raw is None or str(raw).strip() == "":
        return "MALFORMED"
    decision = str(raw).strip().upper()
    if decision in IDENTITY_PASS_DECISIONS or decision in IDENTITY_FAIL_DECISIONS:
        return decision
    return "UNKNOWN"


def _review_sidecars(still: Path) -> list[Path]:
    still = Path(still)
    out = [Path(str(still) + PRIOR_REVIEW_SIDECAR_SUFFIX), still.with_name(still.name + PRIOR_REVIEW_SIDECAR_SUFFIX)]
    if still.parent.is_dir():
        out.extend(still.parent.glob("*" + PRIOR_REVIEW_SIDECAR_SUFFIX))
    # unique preserve order
    seen: set[str] = set()
    uniq: list[Path] = []
    for path in out:
        key = str(path)
        if key not in seen:
            seen.add(key)
            uniq.append(path)
    return uniq


def identity_review_record_clears(still: Path, sha: str) -> bool:
    """A human APPROVED identity review record for these exact bytes clears a non-pass verdict."""
    want = str(sha or "").lower()
    if not want:
        return False
    for side in _review_sidecars(still):
        if not side.is_file():
            continue
        data = _read_json(side)
        records: list[dict[str, Any]] = []
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            records = [r for r in data["records"] if isinstance(r, dict)]
        elif isinstance(data, dict):
            records = [data]
        for rec in records:
            if rec.get("__invalid__"):
                continue
            if str(rec.get("HUMAN_REVIEW_STATUS") or "").strip().upper() != "APPROVED":
                continue
            if str(rec.get("IMAGE_SHA256") or "").strip().lower() != want:
                continue
            stored = str(rec.get("PRIOR_REVIEW_RECORD_HASH") or "").strip().lower()
            if stored and stored != _review_record_hash(rec):
                continue
            return True
    return False


def pack_approval_clears_identity(approval: Mapping[str, Any] | None, item_id: str, sha: str) -> bool:
    if not approval or approval.get("invalid"):
        return False
    want = str(sha or "").lower()
    if not want:
        return False
    records = []
    for key in ("clearedIdentityItems", "reviews"):
        val = approval.get(key) or []
        if isinstance(val, dict):
            records.extend(val.values())
        elif isinstance(val, list):
            records.extend(val)
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rec_sha = str(rec.get("sha256") or rec.get("imageSha256") or "").strip().lower()
        rec_id = str(rec.get("id") or rec.get("item") or "")
        verdict = str(rec.get("verdict") or "pass").strip().lower()
        if verdict not in {"pass", "passed", "ok", "approve", "approved"}:
            continue
        if rec_sha == want and (not rec_id or rec_id == item_id):
            return True
    return False


def _worst_identity_verdict(decisions: Sequence[str]) -> str | None:
    """Return a non-pass token if any decision is not a pass/skip; else None if a pass exists; else MISSING."""
    if not decisions:
        return "MISSING"
    for token, tag in (("FAIL_CLOSED", "FAIL_CLOSED"), ("REJECT_REVIEW", "REJECT_REVIEW"),
                       ("MALFORMED", "MALFORMED"), ("UNKNOWN", "UNKNOWN")):
        if token in decisions:
            return tag
    leftover = [d for d in decisions if d not in IDENTITY_PASS_DECISIONS and d != "SKIPPED_OK"]
    if leftover:
        return "UNKNOWN"
    return None


def identity_issues(pack_dir: Path, items: Sequence[Any] | None = None,
                    approval: Mapping[str, Any] | None = None) -> tuple[list[str], list[dict[str, Any]]]:
    """Non-pass still or clip identity verdicts that have not been cleared by a human review.

    A still or clip is a pass only when its verdict is PASS / UNSPECIFIED_OK, or an
    intentional scenery / not-governed skip. REJECT_REVIEW, FAIL_CLOSED, missing, unknown
    and malformed verdicts fail the pack unless a matching human review (REVIEWS.json,
    APPROVED.json reviews/clearedIdentityItems, or a .identity_review_record.json with
    HUMAN_REVIEW_STATUS=APPROVED) still matches that file's sha256.
    """
    pack_dir = Path(pack_dir)
    if items is None:
        manifest = _read_json(pack_dir / "manifest.json")
        items = manifest.get("items") if isinstance(manifest, dict) and isinstance(manifest.get("items"), list) else []
    if approval is None:
        approval = read_approval(pack_dir)
    reasons: list[str] = []
    cleared_or_flagged: list[dict[str, Any]] = []
    for index, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        label = str(item.get("id") or item.get("slot") or item.get("label") or index)
        note = str(item.get("identity_review_note") or "")
        media_rels = [rel for rel in _manifest_media(item)
                      if Path(rel).suffix.lower() in STILL_EXT or Path(rel).suffix.lower() in CLIP_EXT]
        pending = {rec["media"]: rec for rec in clip_needs_review(pack_dir, label, item, approval)}
        for rel in media_rels:
            path = pack_dir / rel
            sha = sha256_file(path) if path.is_file() else ""
            if rel in pending:
                # A replaced clip needs a SHA-bound human review; a sidecar or note can never self-clear it.
                reasons.append(f"{IDENTITY_NEEDS_REVIEW_PREFIX}{label}:{rel}")
                cleared_or_flagged.append({"id": label, "media": rel, "sha256": sha, "verdict": "NEEDS_REVIEW", "note": note})
                continue
            decisions = parse_identity_note_decisions(note)
            sidecar = read_still_identity_decision(path) if path.is_file() else None
            if sidecar:
                decisions.append(sidecar)
            if not decisions:
                verdict = "MISSING"
            else:
                verdict = _worst_identity_verdict(decisions) or ""
            if not verdict:
                continue
            rec = {"id": label, "media": rel, "sha256": sha, "verdict": verdict, "note": note}
            if sha and (identity_review_record_clears(path, sha)
                        or pack_approval_clears_identity(approval, label, sha)
                        or item_review_clears(pack_dir, label, sha)):
                continue
            reasons.append(f"IDENTITY_{verdict}:{label}:{rel}")
            cleared_or_flagged.append(rec)
    return reasons, cleared_or_flagged


def load_kohya_sidecar(image: Path) -> dict[str, Any]:
    """Load a Research/V2 provenance sidecar next to a still. Accepts .v2provenance.json and provider.json."""
    image = Path(image)
    names = [
        image.with_name(image.name + ".v2provenance.json"),
        image.with_suffix(".v2provenance.json"),
        image.with_name(image.stem + ".v2provenance.json"),
        image.with_name(image.name + ".provider.json"),
        image.with_name(image.stem + ".provider.json"),
    ]
    if image.parent.is_dir():
        names.extend(sorted(image.parent.glob(image.name + "*.json")))
        names.extend(sorted(image.parent.glob(image.stem + "*provenance*.json")))
    seen: set[str] = set()
    for cand in names:
        key = str(cand.resolve()) if cand.exists() else str(cand)
        if key in seen:
            continue
        seen.add(key)
        if not cand.is_file():
            continue
        data = _read_json(cand)
        if not isinstance(data, dict):
            continue
        nested = data.get("v2Provenance") if isinstance(data.get("v2Provenance"), dict) else {}
        v2 = data.get("v2") if isinstance(data.get("v2"), dict) else {}
        lora = (data.get("lora_sha256") or nested.get("lora_sha256") or v2.get("lora_sha256")
                or data.get("loraSha256") or "")
        out_sha = (data.get("output_sha256") or data.get("v2OutputSha256") or nested.get("output_sha256")
                   or v2.get("output_sha256") or "")
        status = str(data.get("execution_status") or nested.get("execution_status") or v2.get("execution_status")
                     or data.get("status") or "success")
        if lora or out_sha:
            return {"path": cand, "lora_sha256": str(lora).upper(), "output_sha256": str(out_sha).lower(),
                    "execution_status": status, "raw": data}
    return {}


def _provider_beside(image: Path) -> Path | None:
    image = Path(image)
    for cand in (image.with_name(image.name + ".provider.json"), image.with_name(image.stem + ".provider.json")):
        if cand.is_file():
            return cand
    return None


def write_replaced_provider_json(dest: Path, *, src: Path, sidecar: Mapping[str, Any] | None = None) -> Path:
    """Rewrite the .provider.json beside a replaced still so it describes the new image.

    The previous provider (if any) is expected to already live in the itemprev backup.
    Path and SHA fields are updated; prompt text is taken from the new sidecar when present.
    """
    dest = Path(dest)
    src = Path(src)
    template: dict[str, Any] = {}
    src_provider = _provider_beside(src)
    if src_provider:
        data = _read_json(src_provider)
        if isinstance(data, dict):
            template = dict(data)
    dest_provider = dest.with_name(dest.name + ".provider.json")
    if not template and dest_provider.is_file():
        data = _read_json(dest_provider)
        if isinstance(data, dict):
            template = dict(data)
    raw = (sidecar or {}).get("raw") if isinstance(sidecar, Mapping) else None
    if isinstance(raw, dict):
        prompt = (raw.get("prompt") or (raw.get("v2Provenance") or {}).get("caller_prompt")
                  or raw.get("caller_prompt") or template.get("prompt"))
        if prompt:
            template["prompt"] = prompt
        if raw.get("v2Provenance") and not template.get("v2Provenance"):
            template["v2Provenance"] = raw["v2Provenance"]
        for key in ("v2Profile", "v2Pipeline", "v2ExecutionId", "v2PromptId", "selectedSource"):
            if raw.get(key) and not template.get(key):
                template[key] = raw[key]
    sha = sha256_file(dest)
    resolved = str(dest.resolve()) if dest.exists() else str(dest)
    template["target"] = resolved
    for key in ("IMAGE_PATH", "image_path", "output_path"):
        if key in template or key in SIDECAR_PATH_KEYS:
            if key in template or key in {"output_path", "IMAGE_PATH"}:
                if key in template or template.get(key) is not None:
                    template[key] = resolved
    # Always record the live path and the new bytes.
    template["output_path"] = resolved
    template["IMAGE_PATH"] = resolved
    template["v2OutputSha256"] = sha
    template["output_sha256"] = sha
    try:
        from PIL import Image
        with Image.open(dest) as img:
            template["width"] = img.width
            template["height"] = img.height
            if isinstance(template.get("v2Provenance"), dict):
                template["v2Provenance"]["resolution"] = [img.width, img.height]
    except Exception:
        pass
    _write_json(dest_provider, template)
    return dest_provider


def reviews_path(pack: Path) -> Path:
    return Path(pack) / REVIEWS_NAME


def read_item_reviews(pack: Path) -> dict[str, dict[str, Any]]:
    """Per-item human reviews from REVIEWS.json, falling back to APPROVED.json reviews/clearedIdentityItems."""
    out: dict[str, dict[str, Any]] = {}
    data = _read_json(reviews_path(pack))
    if isinstance(data, dict):
        items = data.get("items")
        if isinstance(items, dict):
            for key, rec in items.items():
                if isinstance(rec, dict):
                    out[str(key)] = rec
        for rec in data.get("reviews") or []:
            if isinstance(rec, dict) and rec.get("id"):
                out[str(rec["id"])] = rec
    approval = _read_json(Path(pack) / APPROVED_NAME)
    if isinstance(approval, dict):
        extra = approval.get("reviews") or approval.get("clearedIdentityItems") or []
        if isinstance(extra, dict):
            extra = extra.values()
        for rec in extra:
            if isinstance(rec, dict) and rec.get("id") and str(rec["id"]) not in out:
                out[str(rec["id"])] = rec
    return out


def item_review_clears(pack: Path, item_id: str, sha: str) -> bool:
    """A per-item review clears a non-pass verdict only while the reviewed file's sha256 still matches."""
    rec = read_item_reviews(pack).get(item_id)
    if not isinstance(rec, dict):
        return False
    verdict = str(rec.get("verdict") or "pass").strip().lower()
    if verdict not in {"pass", "passed", "ok", "approve", "approved"}:
        return False
    want = str(sha or "").strip().lower()
    shas = {str(rec.get("sha256") or rec.get("imageSha256") or "").strip().lower()}
    for entry in rec.get("files") or []:
        if isinstance(entry, dict):
            shas.add(str(entry.get("sha256") or entry.get("imageSha256") or "").strip().lower())
    return bool(want) and want in shas


def _review_record_reviewer(rec: Mapping[str, Any]) -> str:
    return str(rec.get("by") or rec.get("reviewed_by") or rec.get("reviewer") or "").strip()


def _review_record_shas(rec: Mapping[str, Any]) -> set[str]:
    shas = {str(rec.get("sha256") or rec.get("imageSha256") or "").strip().lower()}
    for entry in rec.get("files") or []:
        if isinstance(entry, dict):
            shas.add(str(entry.get("sha256") or entry.get("imageSha256") or "").strip().lower())
    shas.discard("")
    return shas


def reviewed_item_has_matching_record(pack: Path, item_id: str, sha: str) -> bool:
    """True when REVIEWS.json or APPROVED.reviews has a passing record for this item, SHA, and a reviewer."""
    rec = read_item_reviews(pack).get(item_id)
    if not isinstance(rec, dict):
        return False
    rec_id = str(rec.get("id") or rec.get("item") or item_id)
    if rec_id and rec_id != item_id:
        return False
    verdict = str(rec.get("verdict") or "pass").strip().lower()
    if verdict not in {"pass", "passed", "ok", "approve", "approved"}:
        return False
    want = str(sha or "").strip().lower()
    if not want or want not in _review_record_shas(rec):
        return False
    if not _review_record_reviewer(rec):
        return False
    return True


def write_item_review(pack: Path, rec: Mapping[str, Any]) -> dict[str, Any]:
    """Upsert one item review into REVIEWS.json. Also mirrors it into APPROVED.json if that marker exists."""
    pack = Path(pack)
    path = reviews_path(pack)
    data = _read_json(path)
    if not isinstance(data, dict):
        data = {"date": pack.name, "items": {}}
    items = data.get("items")
    if not isinstance(items, dict):
        items = {}
        data["items"] = items
    item_id = str(rec["id"])
    stored = dict(rec)
    items[item_id] = stored
    data["date"] = data.get("date") or pack.name
    _write_json(path, data)
    approval_path = pack / APPROVED_NAME
    if approval_path.is_file():
        approval = _read_json(approval_path)
        if isinstance(approval, dict) and not approval.get("invalid"):
            reviews = approval.get("reviews")
            if not isinstance(reviews, list):
                reviews = []
            reviews = [r for r in reviews if not (isinstance(r, dict) and r.get("id") == item_id)]
            reviews.append(stored)
            approval["reviews"] = reviews
            _write_json(approval_path, approval)
    return stored


SIDECAR_SHA_KEYS = frozenset({
    "output_sha256", "OUTPUT_SHA256", "IMAGE_SHA256", "image_sha256", "lora_sha256", "LORA_SHA256",
    "v2OutputSha256", "presented_video_sha256", "raw_video_sha256", "source_image_sha256",
    "asset_sha256", "checkpoint_sha256", "generation_spec_sha256", "workflow_template_sha256",
    "resolved_workflow_sha256", "PRIOR_REVIEW_RECORD_HASH",
})


def _relocate_sidecar_path(value: str, pack: Path, from_roots: Sequence[Path]) -> str:
    pack = Path(pack)
    for root in from_roots:
        root_s = str(Path(root))
        if value.startswith(root_s):
            suffix = value[len(root_s):].lstrip("\\/")
            return str((pack / suffix).resolve()) if pack.exists() else str(pack / suffix)
    name = Path(value).name
    live = pack / "media" / name
    if name and live.is_file():
        normalized = value.replace("\\", "/")
        if "daily-social" in normalized or ".staging-" in normalized or pack.name in normalized:
            return str(live.resolve())
    return value


def rewrite_sidecar_paths(pack: Path, from_roots: Sequence[Path] | None = None) -> int:
    """Rewrite IMAGE_PATH / output_path / output_identity in sidecars to the live pack path.

    Changes only path fields, never SHA fields. Returns the number of files updated.
    """
    pack = Path(pack)
    if not pack.is_dir():
        return 0
    roots = [Path(r) for r in (from_roots or [])]
    skip_names = {APPROVED_NAME, REVIEWS_NAME, "manifest.json"}
    changed = 0
    for side in pack.rglob("*.json"):
        if side.name in skip_names:
            continue
        data = _read_json(side)
        if not isinstance(data, dict):
            continue

        def walk(obj: Any) -> bool:
            dirty = False
            if isinstance(obj, dict):
                for key, val in list(obj.items()):
                    if key in SIDECAR_SHA_KEYS:
                        continue
                    if key in SIDECAR_PATH_KEYS and isinstance(val, str) and val:
                        relocated = _relocate_sidecar_path(val, pack, roots)
                        if relocated != val:
                            obj[key] = relocated
                            dirty = True
                    elif isinstance(val, (dict, list)):
                        dirty = walk(val) or dirty
            elif isinstance(obj, list):
                for entry in obj:
                    dirty = walk(entry) or dirty
            return dirty

        if walk(data):
            _write_json(side, data)
            changed += 1
    return changed


# ---------------------------------------------------------------- approval
def approval_marker(pack: Path) -> Path:
    return Path(pack) / APPROVED_NAME


def read_approval(pack: Path) -> dict[str, Any] | None:
    """Return the approval record, or a fail-closed stub if the marker exists but is unreadable. None if absent."""
    path = approval_marker(pack)
    if not path.is_file():
        return None
    data = _read_json(path)
    if isinstance(data, dict) and data.get("manifestSha256") is not None and data.get("by"):
        return data
    return {"by": "unknown", "when": None, "manifestSha256": "", "invalid": True}


def approval_problems(pack: Path, approval: Mapping[str, Any],
                      probe: Callable[[Path], float | None] | None = None) -> list[str]:
    """Empty if the approved pack still matches its marker and passes validation."""
    reasons: list[str] = []
    if approval.get("invalid"):
        reasons.append("APPROVED_MARKER_UNREADABLE")
    check = validate_pack(pack, probe)
    reasons.extend(check["reasons"])
    manifest = Path(pack) / "manifest.json"
    actual = sha256_file(manifest) if manifest.is_file() else ""
    expected = str(approval.get("manifestSha256") or "").lower()
    if not actual or actual.lower() != expected:
        reasons.append(f"APPROVED_MANIFEST_SHA_MISMATCH:expected={expected or 'EMPTY'}:actual={actual or 'EMPTY'}")
    if approval.get("draft") is True or str(approval.get("status") or "").strip().lower() == "draft":
        reasons.append("APPROVED_DRAFT")
    manifest_data = _read_json(manifest) if manifest.is_file() else None
    if isinstance(manifest_data, dict):
        status = str(manifest_data.get("status") or manifest_data.get("stage") or "").strip().lower()
        if status == "draft":
            reasons.append("PACK_STATUS_DRAFT")
    return reasons


# ---------------------------------------------------------------- the builder
class PackBuilder:
    def __init__(self, root: str | os.PathLike[str] | None = None, *,
                 now: Callable[[], dt.datetime] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 run_runner: Callable[[str, Path, str], tuple[int, str]] | None = None,
                 probe_duration: Callable[[Path], float | None] | None = None,
                 probe_size: Callable[[Path], tuple[int, int] | None] | None = None,
                 git: Callable[..., str] | None = None,
                 alive: Callable[[int], bool] | None = None,
                 min_date: str | None = DEFAULT_MIN_DATE,
                 gpu_retry_interval: float = GPU_RETRY_INTERVAL_SECONDS,
                 gpu_retry_max: float = GPU_RETRY_MAX_SECONDS,
                 runner_python: str | None = None) -> None:
        self.root = Path(root or os.environ.get("DAILY_PACK_ROOT") or DEFAULT_ROOT)
        self.now = now or (lambda: dt.datetime.now().astimezone())
        self.sleep = sleep or time.sleep
        self.probe = probe_duration or default_probe_duration
        self.probe_size = probe_size or default_probe_size
        self.git = git
        self.alive = alive or pid_alive
        self.min_date = min_date
        self.gpu_retry_interval = gpu_retry_interval
        self.gpu_retry_max = gpu_retry_max
        self.runner_python = runner_python
        self._run_runner = run_runner or self._default_run_runner
        self.social = self.root / "daily-social"
        self.jobs = self.root / "grok-jobs"
        self.log_path = self.jobs / "daily_pack_build_log.json"
        self.status_path = self.jobs / "daily_pack_build_status.json"
        self.lock_path = self.jobs / "daily_pack_build.lock"

    # -- runner
    def _python(self) -> str:
        if self.runner_python:
            return self.runner_python
        exe = Path(sys.executable)
        if exe.name.lower() == "pythonw.exe":  # scheduled task: need a console python to capture output
            cand = exe.with_name("python.exe")
            if cand.is_file():
                return str(cand)
        return str(exe)

    def _default_run_runner(self, date: str, stage_root: Path, source_commit: str) -> tuple[int, str]:
        cmd = [self._python(), str(self.root / "tools" / "weekday_cadence_runner.py"), "--date", date, "--with-media",
               "--root", str(stage_root), "--app-root", str(self.root), "--source-commit", source_commit]
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        try:
            done = subprocess.run(cmd, cwd=str(self.root), capture_output=True, text=True, errors="replace",
                                  timeout=RUNNER_TIMEOUT_SECONDS, creationflags=flags)
        except subprocess.TimeoutExpired as exc:
            return 124, f"RUNNER_TIMEOUT after {RUNNER_TIMEOUT_SECONDS}s\n{exc.stdout or ''}"
        return done.returncode, (done.stdout or "") + "\n" + (done.stderr or "")

    # -- lock
    def acquire_lock(self) -> bool:
        self.jobs.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                info = _read_json(self.lock_path, {}) or {}
                started = info.get("startedAt")
                try:
                    age = (self.now() - dt.datetime.fromisoformat(started)).total_seconds()
                except Exception:
                    age = LOCK_STALE_SECONDS + 1
                if self.alive(info.get("pid", 0)) and age < LOCK_STALE_SECONDS:
                    return False
                try:
                    self.lock_path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"pid": os.getpid(), "startedAt": _iso(self.now())}, fh)
            return True
        return False

    def release_lock(self) -> None:
        try:
            info = _read_json(self.lock_path, {}) or {}
            if info.get("pid") == os.getpid():
                self.lock_path.unlink()
        except FileNotFoundError:
            pass

    def _mtime(self, path: Path) -> dt.datetime:
        now = self.now()
        stamp = dt.datetime.fromtimestamp(path.stat().st_mtime)
        if now.tzinfo is not None and stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=now.tzinfo)
        return stamp

    # -- status / log
    def pack_passes(self, date: str) -> dict[str, Any]:
        pack = self.social / date
        if not pack.is_dir():
            return {"ok": False, "reasons": ["PACK_MISSING"], "identityOnly": False}
        return validate_pack(pack, self.probe)

    def classify_pack(self, date: str) -> tuple[str, list[str]]:
        """passing | needs_review | missing | invalid."""
        pack = self.social / date
        if not pack.is_dir():
            return "missing", ["PACK_MISSING"]
        check = validate_pack(pack, self.probe)
        if check["ok"]:
            return "passing", []
        if check.get("identityOnly") or identity_only_reasons(check["reasons"]):
            return "needs_review", list(check["reasons"])
        return "invalid", list(check["reasons"])

    def missing_dates(self, window: Sequence[str]) -> list[str]:
        # Live packs that only need a human identity review are present; they are not rebuilt.
        return [d for d in window if self.classify_pack(d)[0] in {"missing", "invalid"}]

    def needs_review_dates(self, window: Sequence[str]) -> list[str]:
        return [d for d in window if self.classify_pack(d)[0] == "needs_review"]

    def needs_review_items(self, window: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for date in window:
            if self.classify_pack(date)[0] != "needs_review":
                continue
            _reasons, flagged = identity_issues(self.social / date)
            out[date] = flagged
        return out

    def postable_items_by_date(self, window: Sequence[str]) -> dict[str, list[str]]:
        """Per date, the item ids a posting path may post (same helper as postable_items). Missing packs are omitted."""
        out: dict[str, list[str]] = {}
        for date in window:
            pack = self.social / date
            if pack.is_dir():
                out[date] = postable_items(pack, self.probe)
        return out

    def item_flags(self, window: Sequence[str]) -> dict[str, dict[str, list[str]]]:
        """Per date: ids of items with a rejected clip sha or a clip awaiting review. Item-level only; pack status is unchanged."""
        out: dict[str, dict[str, list[str]]] = {}
        for date in window:
            pack = self.social / date
            if not pack.is_dir():
                continue
            check = validate_pack(pack, self.probe)
            rejected = sorted({r["id"] for r in check.get("rejectedItems") or []})
            needs = sorted({r["id"] for r in check.get("needsReviewItems") or []})
            if rejected or needs:
                out[date] = {"rejected": rejected, "needsReview": needs}
        return out

    def list_approved(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.social.is_dir():
            return out
        for child in sorted(self.social.iterdir()):
            if child.is_dir() and DATE_DIR_RE.match(child.name):
                rec = read_approval(child)
                if rec:
                    item = dict(rec)
                    item["date"] = child.name
                    out.append(item)
        return out

    def approved_failed_validation(self) -> list[str]:
        failed: list[str] = []
        for rec in self.list_approved():
            if approval_problems(self.social / rec["date"], rec, self.probe):
                failed.append(rec["date"])
        return failed

    def write_status(self, **fields: Any) -> dict[str, Any]:
        prev = _read_json(self.status_path, {}) or {}
        now = self.now()
        status = dict(prev)
        status.update(fields)
        status["updatedAt"] = _iso(now)
        status["nextExpectedRun"] = _iso(next_expected_run(now))
        status["expectedRunSlots"] = [f"{h:02d}:{m:02d}" for h, m in RUN_SLOTS]
        status["missedSlots"] = missed_slots(status.get("lastRunAt"), now)
        status["missed"] = bool(status["missedSlots"])
        status["approvedPacks"] = self.list_approved()
        status["approvedFailedValidation"] = self.approved_failed_validation()
        window = status.get("windowDates") or window_dates(now.date(), int(status.get("windowDays") or DEFAULT_WINDOW_DAYS), self.min_date)
        if "missingDates" not in fields:
            status["missingDates"] = self.missing_dates(window)
        status["windowDates"] = list(window)
        status["needsReviewDates"] = self.needs_review_dates(window)
        status["needsReviewItems"] = self.needs_review_items(window)
        status["itemFlags"] = self.item_flags(window)
        status["postableItems"] = self.postable_items_by_date(window)
        _write_json(self.status_path, status)
        return status

    def refresh_status(self, window_days: int = DEFAULT_WINDOW_DAYS) -> dict[str, Any]:
        """Read-only evaluation: recompute missing dates, needs-review, and the missed marker without building."""
        window = window_dates(self.now().date(), window_days, self.min_date)
        return self.write_status(windowDates=window, missingDates=self.missing_dates(window), windowDays=window_days)

    def append_log(self, record: dict[str, Any]) -> None:
        data = _read_json(self.log_path, None)
        entries = data.get("entries") if isinstance(data, dict) and isinstance(data.get("entries"), list) else []
        entries.append(record)
        _write_json(self.log_path, {"entries": entries[-LOG_KEEP:]})

    # -- approval commands
    def _record_reviews(self, pack: Path, date: str, by: str, item_ids: Sequence[str], *, verdict: str = "pass") -> list[dict[str, Any]]:
        recorded: list[dict[str, Any]] = []
        manifest = _read_json(pack / "manifest.json") or {}
        items = manifest.get("items") if isinstance(manifest, dict) else []
        by_id = {str(it.get("id")): it for it in items if isinstance(it, dict)}
        when = _iso(self.now())
        passing = str(verdict or "").strip().lower() in PASS_VERDICTS
        flagged_ids = [str(i).strip() for i in item_ids if str(i).strip() in by_id
                       and str(by_id[str(i).strip()].get(REVIEW_STATE_KEY) or "").strip().upper() == REVIEW_STATE_NEEDS_REVIEW]
        if flagged_ids and passing:
            self._backup_files(f"{date}-{'+'.join(flagged_ids)}-{self.now().strftime('%Y%m%d-%H%M%S')}-clipreview", pack,
                               ["manifest.json", APPROVED_NAME, REVIEWS_NAME], maybe_new=[REVIEWS_NAME])
        for item_id in item_ids:
            item_id = str(item_id).strip()
            if not item_id:
                continue
            item = by_id.get(item_id)
            rels = [rel for rel in _manifest_media(item or {})
                    if Path(rel).suffix.lower() in STILL_EXT or Path(rel).suffix.lower() in CLIP_EXT] if item else []
            files = []
            for rel in rels:
                path = pack / rel
                sha = sha256_file(path) if path.is_file() else ""
                files.append({"media": rel, "sha256": sha})
            primary = files[0] if files else {"media": "", "sha256": ""}
            rec = {"id": item_id, "when": when, "verdict": verdict,
                   "sha256": primary["sha256"], "media": primary["media"], "files": files, "date": date,
                   **review_audit_fields(by)}
            write_item_review(pack, rec)
            recorded.append(rec)
            if passing and item_id in flagged_ids:
                rec["clipReview"] = self._finalize_clip_review(pack, by, rec)
        return recorded

    def review_item(self, date: str, item_id: str, by: str, *, verdict: str = "pass") -> int:
        try:
            parse_date(date)
        except ValueError:
            _say(f"review {date}: BAD_DATE")
            return EXIT_FAILED
        by = str(by or "").strip()
        item_id = str(item_id or "").strip()
        if not by or not item_id:
            _say("review requires --item and --by")
            return EXIT_FAILED
        if not self.acquire_lock():
            self.append_log({"action": "review", "date": date, "item": item_id, "by": by, "result": "review_locked"})
            _say("another run is active; review not written")
            return EXIT_FAILED
        try:
            pack = self.social / date
            record: dict[str, Any] = {"action": "review", "date": date, "item": item_id, "by": by,
                                      "verdict": verdict, "when": _iso(self.now())}
            if not pack.is_dir():
                record.update(result="review_failed", reasons=["PACK_MISSING"])
                code = EXIT_FAILED
            else:
                manifest = _read_json(pack / "manifest.json") or {}
                ids = {str(it.get("id")) for it in (manifest.get("items") or []) if isinstance(it, dict)}
                if item_id not in ids:
                    record.update(result="review_failed", reasons=[f"ITEM_NOT_FOUND:{item_id}"])
                    code = EXIT_FAILED
                else:
                    written = self._record_reviews(pack, date, by, [item_id], verdict=verdict)
                    record.update(result="reviewed", review=written[0] if written else None)
                    code = EXIT_OK
            self.append_log(record)
            self.write_status(lastReviewAction=record)
            _say(f"{date} {item_id}: {record['result']}")
            return code
        finally:
            self.release_lock()

    def approve(self, date: str, by: str, *, force: bool = False,
                reviewed_items: Sequence[str] | None = None) -> int:
        try:
            parse_date(date)
        except ValueError:
            _say(f"approve {date}: BAD_DATE")
            return EXIT_FAILED
        by = str(by or "").strip()
        if not by:
            _say("approve requires --by")
            return EXIT_FAILED
        if not self.acquire_lock():
            self.append_log({"action": "approve", "date": date, "by": by, "result": "approve_locked",
                             "when": _iso(self.now())})
            _say("another run is active; approve not written")
            return EXIT_FAILED
        try:
            pack = self.social / date
            record: dict[str, Any] = {"action": "approve", "date": date, "by": by, "when": _iso(self.now())}
            if not pack.is_dir():
                record.update(result="approve_failed", reasons=["PACK_MISSING"])
                code = EXIT_FAILED
            else:
                structural = validate_pack(pack, self.probe, check_identity=False, strict_rejected=True)
                if not structural["ok"] and not force:
                    record.update(result="approve_failed", reasons=["PACK_FAILED_VALIDATION", *structural["reasons"][:20]])
                    code = EXIT_FAILED
                elif not (pack / "manifest.json").is_file():
                    record.update(result="approve_failed", reasons=["MANIFEST_MISSING"])
                    code = EXIT_FAILED
                else:
                    reviewed: list[dict[str, Any]] = []
                    if reviewed_items:
                        reviewed = self._record_reviews(pack, date, by, reviewed_items, verdict="pass")
                    ident, flagged = identity_issues(pack)
                    if ident:
                        record.update(result="approve_failed",
                                      reasons=["IDENTITY_REVIEW_REQUIRED", *ident[:20]],
                                      pendingIdentity=flagged)
                        code = EXIT_FAILED
                    else:
                        rec = {"date": date, "by": by, "when": record["when"],
                               "manifestSha256": sha256_file(pack / "manifest.json"),
                               "reviews": list(read_item_reviews(pack).values()),
                               "clearedIdentityItems": reviewed or flagged}
                        _write_json(approval_marker(pack), rec)
                        # Mirror reviews into REVIEWS.json / APPROVED.json together
                        for item in rec["reviews"]:
                            if isinstance(item, dict) and item.get("id"):
                                write_item_review(pack, item)
                        rec = _read_json(approval_marker(pack)) or rec
                        record.update(result="approved", **{k: rec.get(k) for k in ("manifestSha256", "reviews", "clearedIdentityItems")})
                        code = EXIT_OK
            self.append_log(record)
            self.write_status(lastApprovalAction=record)
            _say(f"{date}: {record['result']}")
            return code
        finally:
            self.release_lock()

    def replace_item(self, date: str, item_id: str, source: str | os.PathLike[str], by: str) -> int:
        """Replace one item's media.

        A still goes through staging and is refused on an approved pack until --unapprove. A clip (an .mp4 given by --from) is
        swapped in place, also on an approved pack, and only that item becomes NEEDS_REVIEW (see _replace_clip).
        """
        try:
            parse_date(date)
        except ValueError:
            _say(f"replace-item {date}: BAD_DATE")
            return EXIT_FAILED
        by = str(by or "").strip()
        item_id = str(item_id or "").strip()
        src = Path(source)
        if not by or not item_id:
            _say("replace-item requires --item, --from and --by")
            return EXIT_FAILED
        if not self.acquire_lock():
            self.append_log({"action": "replace_item", "date": date, "item": item_id, "result": "replace_locked"})
            _say("another run is active; replace not written")
            return EXIT_FAILED
        try:
            pack = self.social / date
            record: dict[str, Any] = {"action": "replace_item", "date": date, "item": item_id, "by": by,
                                      "from": str(src), "when": _iso(self.now())}
            if src.suffix.lower() in CLIP_EXT:
                if not pack.is_dir():
                    record.update(result="replace_failed", reasons=["PACK_MISSING"])
                    code = EXIT_FAILED
                elif not src.is_file():
                    record.update(result="replace_failed", reasons=[f"SOURCE_MISSING:{src}"])
                    code = EXIT_FAILED
                else:
                    code = self._replace_clip(pack, date, item_id, src, by, record)
            elif read_approval(pack):
                record.update(result="replace_failed", reasons=["PACK_IS_APPROVED (use --unapprove first)"])
                code = EXIT_FAILED
            elif not pack.is_dir():
                record.update(result="replace_failed", reasons=["PACK_MISSING"])
                code = EXIT_FAILED
            elif not src.is_file():
                record.update(result="replace_failed", reasons=[f"SOURCE_MISSING:{src}"])
                code = EXIT_FAILED
            else:
                sidecar = load_kohya_sidecar(src)
                src_sha = sha256_file(src)
                lora = str(sidecar.get("lora_sha256") or "").upper()
                out_sha = str(sidecar.get("output_sha256") or "").lower()
                if not sidecar:
                    record.update(result="replace_failed", reasons=["PROVENANCE_SIDECAR_MISSING"])
                    code = EXIT_FAILED
                elif not lora or lora not in KOHYA_LORA_SHAS:
                    record.update(result="replace_failed", reasons=[f"LEGACY_OR_MISMATCHED_LORA_SHA:{lora or 'EMPTY'}"])
                    code = EXIT_FAILED
                elif not out_sha or out_sha != src_sha.lower():
                    record.update(result="replace_failed",
                                  reasons=[f"OUTPUT_SHA256_MISMATCH:sidecar={out_sha or 'EMPTY'}:file={src_sha}"])
                    code = EXIT_FAILED
                else:
                    manifest = _read_json(pack / "manifest.json") or {}
                    item = next((it for it in (manifest.get("items") or [])
                                 if isinstance(it, dict) and str(it.get("id")) == item_id), None)
                    if item is None:
                        record.update(result="replace_failed", reasons=[f"ITEM_NOT_FOUND:{item_id}"])
                        code = EXIT_FAILED
                    else:
                        still_rels = [rel for rel in _manifest_media(item) if Path(rel).suffix.lower() in STILL_EXT]
                        if not still_rels:
                            record.update(result="replace_failed", reasons=[f"ITEM_HAS_NO_STILL:{item_id}"])
                            code = EXIT_FAILED
                        else:
                            code = self._swap_replaced_still(pack, date, item_id, still_rels, src, sidecar, by, record)
            self.append_log(record)
            self.write_status(lastReplaceAction=record)
            _say(f"{date} {item_id}: {record.get('result')}")
            return code
        finally:
            self.release_lock()

    # -- clip replace (in place, also on an approved pack)
    def _backup_files(self, tag: str, pack: Path, rels: Sequence[str], *, maybe_new: Sequence[str] = ()) -> tuple[Path, dict[str, Any]]:
        """Copy each existing pack file to <root>/backups/pack-clip-replace/<tag>/pack/<rel> and write restore.json + RESTORE.ps1."""
        root = self.root.joinpath(*CLIP_BACKUP_DIRNAME) / tag
        suffix = 1
        while root.exists():
            suffix += 1
            root = self.root.joinpath(*CLIP_BACKUP_DIRNAME) / f"{tag}-{suffix}"
        (root / "pack").mkdir(parents=True)
        restore: list[dict[str, str]] = []
        remove: list[str] = []
        for rel in dict.fromkeys(rels):
            live = Path(pack) / rel
            if live.is_file():
                dest = root / "pack" / Path(rel)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(live, dest)
                restore.append({"backup": "pack/" + Path(rel).as_posix(), "live": str(live), "sha256": sha256_file(dest)})
            elif rel in maybe_new:
                remove.append(str(live))
        plan = {"pack": str(pack), "restore": restore, "remove": remove}
        (root / "restore.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
        (root / "RESTORE.ps1").write_bytes(RESTORE_PS1.encode("utf-8"))
        return root, plan

    @staticmethod
    def _restore_backup(root: Path, plan: Mapping[str, Any]) -> None:
        for entry in plan.get("restore") or []:
            live = Path(entry["live"])
            tmp = live.with_name(live.name + ".restore.tmp")
            shutil.copy2(Path(root) / entry["backup"], tmp)
            os.replace(tmp, live)
        for path in plan.get("remove") or []:
            try:
                Path(path).unlink()
            except OSError:
                pass

    def _reseal(self, pack: Path, by: str, reason: str, new_manifest_sha: str) -> dict[str, Any]:
        """Atomically re-bind APPROVED.json to the current manifest.json (the caller has already backed APPROVED.json up)."""
        approval = _read_json(approval_marker(pack))
        if not isinstance(approval, dict):
            raise OSError("APPROVED_UNREADABLE")
        previous = str(approval.get("manifestSha256") or "")
        approval["manifestSha256"] = new_manifest_sha
        history = approval.get("resealed")
        history = list(history) if isinstance(history, list) else []
        history.append({"when": _iso(self.now()), "by": by, "reason": reason,
                        "previousManifestSha256": previous, "newManifestSha256": new_manifest_sha})
        approval["resealed"] = history
        _write_json(approval_marker(pack), approval)
        return {"previousManifestSha256": previous, "newManifestSha256": new_manifest_sha}

    def _finalize_clip_review(self, pack: Path, by: str, rec: Mapping[str, Any]) -> dict[str, Any]:
        """After a passing SHA-bound review of a NEEDS_REVIEW item: mark it REVIEWED in the manifest and re-seal APPROVED.json."""
        manifest_path = pack / "manifest.json"
        manifest = _read_json(manifest_path)
        items = manifest.get("items") if isinstance(manifest, dict) else None
        item = next((it for it in (items or []) if isinstance(it, dict) and str(it.get("id")) == str(rec.get("id"))), None)
        if item is None:
            return {"finalized": False, "reason": "ITEM_NOT_FOUND"}
        shas = [str(f.get("sha256") or "") for f in rec.get("files") or []
                if Path(str(f.get("media") or "")).suffix.lower() in CLIP_EXT]
        if not shas or not all(shas):
            return {"finalized": False, "reason": "CLIP_SHA_EMPTY"}
        approval = read_approval(pack)
        before = sha256_file(manifest_path)
        sealed = bool(approval) and not approval.get("invalid") and str(approval.get("manifestSha256") or "").lower() == before.lower()
        item[REVIEW_STATE_KEY] = REVIEW_STATE_REVIEWED
        item["reviewed_by"] = by
        item["reviewed_at"] = rec.get("when")
        item["reviewed_sha256"] = shas[0]
        _write_json(manifest_path, manifest)
        out: dict[str, Any] = {"finalized": True, "approvalResealed": False}
        if sealed:
            out.update(self._reseal(pack, by, f"clip_review:{rec.get('id')}", sha256_file(manifest_path)))
            out["approvalResealed"] = True
        elif approval:
            out["reason"] = "APPROVAL_NOT_SEALED_TO_PREVIOUS_MANIFEST (not re-sealed)"
        return out

    def _replace_clip(self, pack: Path, date: str, item_id: str, src: Path, by: str, record: dict[str, Any]) -> int:
        """Swap one item's clip for ``src`` without unapproving the pack.

        Requires: an .mp4 at least MIN_CLIP_SECONDS long, the pack's clip size (default 1080x1920), a sha that is not rejected,
        and a ``<mp4>.clip.json`` sidecar with structured intent, a prompt_profile and asset_sha256 that match the file and the
        item's profile. The old clip, sidecar, manifest, APPROVED.json and REVIEWS.json are backed up first (with RESTORE.ps1). The
        file is swapped atomically, the manifest entry updated and ONLY that item set to NEEDS_REVIEW, and APPROVED.json
        (if present and sealed to the current manifest) is re-sealed atomically. Any failure rolls everything back.
        """
        def fail(reasons: Sequence[str], **extra: Any) -> int:
            record.update(result="replace_failed", reasons=list(reasons)[:40], **extra)
            return EXIT_FAILED

        manifest_path = pack / "manifest.json"
        manifest = _read_json(manifest_path)
        if not isinstance(manifest, dict) or not manifest_path.is_file():
            return fail(["MANIFEST_MISSING_OR_UNREADABLE"])
        before_manifest_sha = sha256_file(manifest_path)
        approval = read_approval(pack)
        if approval is not None:
            if approval.get("invalid"):
                return fail(["APPROVED_MARKER_UNREADABLE"])
            if str(approval.get("manifestSha256") or "").lower() != before_manifest_sha.lower():
                return fail([f"APPROVED_MANIFEST_SHA_MISMATCH:expected={approval.get('manifestSha256')}:actual={before_manifest_sha}"])
        item = next((it for it in (manifest.get("items") or []) if isinstance(it, dict) and str(it.get("id")) == item_id), None)
        if item is None:
            return fail([f"ITEM_NOT_FOUND:{item_id}"])
        rels = clip_rels(item)
        if not rels:
            return fail([f"ITEM_HAS_NO_CLIP:{item_id}"])
        if len(rels) > 1:
            return fail([f"ITEM_HAS_MULTIPLE_CLIPS:{item_id}"])
        rel = rels[0]
        live = pack / rel
        try:
            live.resolve().relative_to(pack.resolve())
        except ValueError:
            return fail([f"CLIP_PATH_OUTSIDE_PACK:{rel}"])
        reasons: list[str] = []
        if src.suffix.lower() != ".mp4":
            reasons.append(f"SOURCE_NOT_MP4:{src.name}")
        if src.resolve() == live.resolve():
            reasons.append("SOURCE_IS_THE_PACK_CLIP")
        new_sha = sha256_file(src)
        old_sha = sha256_file(live) if live.is_file() else ""
        if is_rejected_clip_sha(new_sha):
            reasons.append(f"REJECTED_CLIP_SHA:{new_sha}:{rejected_clip_reason(new_sha)}")
        if old_sha and new_sha.lower() == old_sha.lower():
            reasons.append("CLIP_UNCHANGED_SAME_SHA")
        seconds = self.probe(src)
        if seconds is None:
            reasons.append("CLIP_PROBE_FAILED")
        elif seconds < MIN_CLIP_SECONDS:
            reasons.append(f"CLIP_TOO_SHORT:{seconds:.2f}s<{MIN_CLIP_SECONDS}s")
        want = pack_clip_spec(manifest)
        size = self.probe_size(src)
        if size is None:
            reasons.append("CLIP_SIZE_PROBE_FAILED")
        elif tuple(size) != tuple(want):
            reasons.append(f"CLIP_SIZE_MISMATCH:got={size[0]}x{size[1]}:want={want[0]}x{want[1]}")
        sidecar_src = clip_sidecar_path(src)
        sidecar = _read_json(sidecar_src) if sidecar_src.is_file() else None
        problems, profile = clip_sidecar_problems(sidecar, item, new_sha, date=date, item_id=item_id)
        reasons.extend(problems)
        record.update(newSha256=new_sha, oldSha256=old_sha, clip=rel, promptProfile=profile or None)
        if reasons:
            return fail(reasons)

        before = validate_pack(pack, self.probe)
        run_id = self.now().strftime("%Y%m%d-%H%M%S")
        side_rel = rel + CLIP_SIDECAR_SUFFIX
        backup, plan = self._backup_files(f"{date}-{item_id}-{run_id}-clipreplace", pack,
                                          ["manifest.json", rel, side_rel, APPROVED_NAME, REVIEWS_NAME],
                                          maybe_new=[side_rel])
        record.update(backupDir=str(backup), restoreScript=str(backup / "RESTORE.ps1"))
        tmp_clip = live.with_name(live.name + f".new-{run_id}")
        tmp_side = live.with_name(live.name + CLIP_SIDECAR_SUFFIX + f".new-{run_id}")
        try:
            live.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, tmp_clip)
            if sha256_file(tmp_clip).lower() != new_sha.lower():
                raise OSError("COPY_SHA_MISMATCH")
            shutil.copyfile(sidecar_src, tmp_side)
            os.replace(tmp_clip, live)
            os.replace(tmp_side, clip_sidecar_path(live))
            when = _iso(self.now())
            item["clip_replaced"] = {"previous_sha256": old_sha, "new_sha256": new_sha, "by": by, "when": when,
                                     "source": str(src), "prompt_profile": profile, "backup": str(backup)}
            item[REVIEW_STATE_KEY] = REVIEW_STATE_NEEDS_REVIEW
            item["clip_reused_existing"] = False
            for stale in ("reviewed_by", "reviewed_at", "reviewed_sha256"):
                item.pop(stale, None)
            _write_json(manifest_path, manifest)
            resealed = None
            if approval is not None:
                resealed = self._reseal(pack, by, f"clip_replace:{item_id}", sha256_file(manifest_path))
            after = validate_pack(pack, self.probe)
            introduced = [r for r in after["reasons"] if r not in before["reasons"]]
            if introduced:
                raise OSError("VALIDATE_PACK_REGRESSED:" + "; ".join(introduced[:5]))
        except Exception as exc:  # roll everything back from the backup
            for tmp in (tmp_clip, tmp_side):
                try:
                    tmp.unlink()
                except OSError:
                    pass
            self._restore_backup(backup, plan)
            return fail([f"SWAP_FAILED_ROLLED_BACK:{exc}"], backupDir=str(backup))
        record.update(result="replaced_clip", reasons=[], needsReview=item_id, approvalResealed=resealed is not None,
                      reseal=resealed, manifestSha256=sha256_file(manifest_path),
                      next=f"Social: --review {date} --item {item_id} --by <name> (or --approve {date} --by <name> --reviewed-items {item_id})")
        return EXIT_OK

    def _swap_replaced_still(self, pack: Path, date: str, item_id: str, still_rels: Sequence[str],
                             src: Path, sidecar: Mapping[str, Any], by: str, record: dict[str, Any]) -> int:
        run_id = self.now().strftime("%Y%m%d-%H%M%S")
        stage_root = self.social / f"{date}.replace-staging-{run_id}"
        staged = stage_root / "daily-social" / date
        backup = self.social / f"{date}-itemprev-{run_id}" / item_id
        shutil.copytree(pack, staged)
        backup.mkdir(parents=True, exist_ok=True)
        old_shas = {rel: sha256_file(pack / rel) for rel in still_rels if (pack / rel).is_file()}
        # Also update same-sha chapter-named copies (EN-still.png and EN-129-still.png).
        extra: list[str] = []
        media_dir = pack / "media"
        if media_dir.is_dir() and old_shas:
            wanted = set(old_shas.values())
            for path in media_dir.iterdir():
                if path.is_file() and path.suffix.lower() in STILL_EXT:
                    rel = f"media/{path.name}"
                    if rel not in old_shas and sha256_file(path) in wanted:
                        extra.append(rel)
        for rel in list(still_rels) + extra:
            live_file = pack / rel
            if live_file.is_file():
                shutil.copy2(live_file, backup / live_file.name)
                for side in live_file.parent.glob(live_file.name + ".*"):
                    shutil.copy2(side, backup / side.name)
            dest = staged / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            side_src = sidecar.get("path")
            if side_src:
                side_dest = dest.with_name(dest.name + ".v2provenance.json")
                if Path(side_src).suffix == ".json":
                    # Keep Research's filename style when it is already a v2provenance sidecar
                    if str(side_src).endswith(".v2provenance.json"):
                        shutil.copy2(side_src, dest.with_name(dest.name + ".v2provenance.json"))
                    else:
                        shutil.copy2(side_src, dest.with_name(dest.name + Path(side_src).name[len(src.name):] if Path(side_src).name.startswith(src.name) else dest.name + ".v2provenance.json"))
            write_replaced_provider_json(dest, src=src, sidecar=sidecar)
        check = validate_pack(staged, self.probe)
        record.update(backupDir=str(backup), stagingDir=str(stage_root), newSha256=sha256_file(src),
                      loraSha256=sidecar.get("lora_sha256"), by=by)
        if not check["ok"] and not check.get("identityOnly"):
            shutil.rmtree(stage_root, ignore_errors=True)
            record.update(result="replace_failed", reasons=["VALIDATION_FAILED", *check["reasons"][:20]])
            return EXIT_FAILED
        prev = self.social / f"{date}-prev-{run_id}"
        try:
            os.replace(pack, prev)
            os.replace(staged, pack)
        except OSError as exc:
            if prev.exists() and not pack.exists():
                os.replace(prev, pack)
            record.update(result="replace_failed", reasons=[f"SWAP_FAILED:{exc}"])
            return EXIT_FAILED
        rewrite_sidecar_paths(pack, from_roots=[staged])
        shutil.rmtree(stage_root, ignore_errors=True)
        record.update(result="replaced", previousPack=str(prev),
                      identityOnly=bool(check.get("identityOnly")), reasons=check["reasons"][:20])
        return EXIT_OK

    def unapprove(self, date: str) -> int:
        try:
            parse_date(date)
        except ValueError:
            _say(f"unapprove {date}: BAD_DATE")
            return EXIT_FAILED
        if not self.acquire_lock():
            self.append_log({"action": "unapprove", "date": date, "result": "unapprove_locked",
                             "when": _iso(self.now())})
            _say("another run is active; unapprove not written")
            return EXIT_FAILED
        try:
            marker = approval_marker(self.social / date)
            existed = marker.is_file()
            if existed:
                marker.unlink()
            record = {"action": "unapprove", "date": date, "when": _iso(self.now()),
                      "result": "unapproved" if existed else "already_unapproved"}
            self.append_log(record)
            self.write_status(lastApprovalAction=record)
            _say(f"{date}: {record['result']}")
            return EXIT_OK
        finally:
            self.release_lock()

    # -- crash recovery and cleanup
    def recover_orphans(self) -> list[dict[str, Any]]:
        """Restore a missing live date from a validated candidate, or log RECOVERY_NO_VALID_CANDIDATE.

        Preference: a -prev- with APPROVED.json whose manifest SHA still matches; else a finished
        staging pack that passed validation; else the newest -prev- that passes validation.
        Nothing is moved until that check succeeds.
        """
        actions: list[dict[str, Any]] = []
        if not self.social.is_dir():
            return actions
        prevs: dict[str, list[Path]] = {}
        stagings: dict[str, list[Path]] = {}
        for child in self.social.iterdir():
            if not child.is_dir():
                continue
            matched = PREV_DIR_RE.match(child.name)
            if matched:
                prevs.setdefault(matched.group(1), []).append(child)
                continue
            matched = STAGING_DIR_RE.match(child.name)
            if matched:
                stagings.setdefault(matched.group(1), []).append(child)
        for date in sorted(set(prevs) | set(stagings)):
            live = self.social / date
            if live.exists():
                continue
            action = self._recover_one_date(date, live, prevs.get(date, []), stagings.get(date, []))
            if action:
                actions.append(action)
        return actions

    def _newest(self, folders: list[Path]) -> list[Path]:
        return sorted(folders, key=lambda p: (p.name, self._mtime(p)), reverse=True)

    def _approved_prev_sha_matches(self, pack: Path) -> bool:
        """An approved -prev- may be restored only if the approval SHA matches AND the pack still validates."""
        approval = read_approval(pack)
        if not approval or approval.get("invalid"):
            return False
        manifest = pack / "manifest.json"
        if not manifest.is_file():
            return False
        if sha256_file(manifest).lower() != str(approval.get("manifestSha256") or "").lower():
            return False
        return bool(validate_pack(pack, self.probe)["ok"])

    def _restore_to_live(self, date: str, live: Path, src: Path, result: str, *, staging: bool = False) -> dict[str, Any]:
        old_pack = src / "daily-social" / date if staging else src
        try:
            if staging:
                os.replace(old_pack, live)
                shutil.rmtree(src, ignore_errors=True)
            else:
                os.replace(src, live)
            rewrite_sidecar_paths(live, from_roots=[old_pack])
            return {"date": date, "result": result, "from": src.name}
        except OSError as exc:
            return {"date": date, "result": "restore_failed", "from": src.name, "error": str(exc)}

    def _recover_one_date(self, date: str, live: Path, prev_folders: list[Path], stage_folders: list[Path]) -> dict[str, Any] | None:
        approved = self._newest([p for p in prev_folders if self._approved_prev_sha_matches(p)])
        if approved:
            return self._restore_to_live(date, live, approved[0], "restored_from_approved_prev")
        staged_ok = []
        for stage in stage_folders:
            pack = stage / "daily-social" / date
            if pack.is_dir() and validate_pack(pack, self.probe)["ok"]:
                staged_ok.append(stage)
        staged_ok = self._newest(staged_ok)
        if staged_ok:
            return self._restore_to_live(date, live, staged_ok[0], "restored_from_staging", staging=True)
        passing_prev = self._newest([p for p in prev_folders if validate_pack(p, self.probe)["ok"]])
        if passing_prev:
            return self._restore_to_live(date, live, passing_prev[0], "restored_from_prev")
        return {"date": date, "result": "RECOVERY_NO_VALID_CANDIDATE",
                "candidates": [p.name for p in self._newest(list(prev_folders) + list(stage_folders))]}

    def cleanup(self) -> list[dict[str, Any]]:
        """Keep the newest 2 -prev- / -itemprev- folders per date; delete staging and replace-staging older than 3 days. Never delete live or approved packs."""
        actions: list[dict[str, Any]] = []
        if not self.social.is_dir():
            return actions
        cutoff = self.now() - dt.timedelta(days=STAGING_MAX_AGE_DAYS)
        prevs: dict[str, list[Path]] = {}
        itemprevs: dict[str, list[Path]] = {}
        for child in list(self.social.iterdir()):
            if not child.is_dir():
                continue
            if DATE_DIR_RE.match(child.name):
                continue  # live pack
            matched = STAGING_DIR_RE.match(child.name) or REPLACE_STAGING_DIR_RE.match(child.name)
            if matched:
                staged = child / "daily-social" / matched.group(1)
                if read_approval(child) or read_approval(staged):
                    continue
                if self._mtime(child) < cutoff:
                    try:
                        shutil.rmtree(child)
                        kind = "deleted_replace_staging" if "replace-staging" in child.name else "deleted_staging"
                        actions.append({"action": kind, "path": child.name})
                    except OSError as exc:
                        actions.append({"action": "delete_failed", "path": child.name, "error": str(exc)})
                continue
            matched = PREV_DIR_RE.match(child.name)
            if matched:
                prevs.setdefault(matched.group(1), []).append(child)
                continue
            matched = ITEMPREV_DIR_RE.match(child.name)
            if matched:
                itemprevs.setdefault(matched.group(1), []).append(child)
        def _prune(buckets: dict[str, list[Path]], action: str) -> None:
            for folders in buckets.values():
                protected = [p for p in folders if read_approval(p)]
                others = [p for p in folders if p not in protected]
                others.sort(key=lambda p: (p.name, self._mtime(p)), reverse=True)
                for path in others[PREV_KEEP:]:
                    if DATE_DIR_RE.match(path.name) or read_approval(path):
                        continue
                    try:
                        shutil.rmtree(path)
                        actions.append({"action": action, "path": path.name})
                    except OSError as exc:
                        actions.append({"action": "delete_failed", "path": path.name, "error": str(exc)})
        _prune(prevs, "deleted_prev")
        _prune(itemprevs, "deleted_itemprev")
        return actions

    # -- one date
    def build_date(self, date: str, *, force: bool, source: dict[str, Any], budget: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {"date": date, "result": None, "reasons": [], "attempts": 0, "swapped": False}
        today = self.now().date()
        try:
            day = parse_date(date)
        except ValueError:
            result.update(result="refused_bad_date", reasons=["BAD_DATE"])
            return result
        if day <= today and not force:
            result.update(result="refused_past", reasons=[f"DATE_NOT_AFTER_TODAY:{date}<= {today.isoformat()} (use --force)"])
            return result
        if day.weekday() >= 5:
            result.update(result="failed", reasons=["WEEKEND_DATE (the runner only builds weekdays)"])
            return result
        target = self.social / date
        approval = read_approval(target) if target.is_dir() else None
        if approval and not force:
            problems = approval_problems(target, approval, self.probe)
            result["approval"] = {k: approval.get(k) for k in ("by", "when", "manifestSha256")}
            if not problems:
                result.update(result="skipped_approved", reasons=[])
                return result
            result.update(result="approved_pack_failed_validation", reasons=problems[:60])
            return result
        if target.is_dir() and not force:
            check = validate_pack(target, self.probe)
            if check["ok"]:
                result.update(result="skipped_passing", reasons=[])
                return result
            if check.get("identityOnly") or identity_only_reasons(check["reasons"]):
                # A rebuild cannot supply a missing human review. Leave the live pack in place.
                result.update(result="needs_review", reasons=check["reasons"][:60],
                              identityItems=identity_issues(target)[1])
                return result
            result["existingFailed"] = check["reasons"][:20]
        if budget.get("exhausted"):
            result.update(result="not_attempted", reasons=["GPU_BUSY_BUDGET_EXHAUSTED"])
            return result

        run_id = self.now().strftime("%Y%m%d-%H%M%S")
        stage_root = self.social / f"{date}.staging-{run_id}"
        staged = stage_root / "daily-social" / date
        result.update(runId=run_id, stagingDir=str(stage_root), sourceCommit=source["sourceCommit"])
        stage_root.mkdir(parents=True, exist_ok=True)
        output = ""
        while True:
            result["attempts"] += 1
            code, output = self._run_runner(date, stage_root, source["sourceCommit"])
            result["runnerExit"] = code
            (stage_root / f"runner-attempt{result['attempts']}.log").write_text(output or "", encoding="utf-8", errors="replace")
            manifest = _read_json(staged / "manifest.json")
            busy = looks_gpu_busy(manifest if isinstance(manifest, dict) else None, output)
            if not busy:
                break
            result["gpuBusy"] = busy
            if budget.get("started") is None:
                budget["started"] = self.now()
            waited = (self.now() - budget["started"]).total_seconds()
            if waited + self.gpu_retry_interval > self.gpu_retry_max:
                budget["exhausted"] = True
                result.update(result="gpu_busy", reasons=["GPU_BUSY", busy], gpuBusyWaitedSeconds=waited)
                return result
            shutil.rmtree(staged, ignore_errors=True)  # a clean retry
            self.write_status(state="waiting_gpu", waitingFor=date, gpuBusy=busy, lastRunAt=_iso(self.now()))
            _say(f"{date}: GPU busy ({busy}); retrying in {self.gpu_retry_interval / 60:.0f} min")
            self.sleep(self.gpu_retry_interval)
        if budget.get("started") is not None:
            result["gpuBusyWaitedSeconds"] = (self.now() - budget["started"]).total_seconds()

        reasons: list[str] = []
        if code != 0:
            reasons.append(f"RUNNER_EXIT:{code}")
        check = validate_pack(staged, self.probe, strict_rejected=True)
        reasons.extend(check["reasons"])
        if check.get("sourceCommit") != source["sourceCommit"] and not reasons:
            reasons.append(f"SOURCE_COMMIT_MISMATCH:{check.get('sourceCommit')}!={source['sourceCommit']}")
        if reasons:
            result.update(result="partial" if staged.is_dir() else "failed", reasons=reasons[:60],
                          outputTail=(output or "")[-1500:])
            return result  # live pack untouched; staging kept for diagnosis

        prev: Path | None = None
        try:
            if target.exists():
                prev = self.social / f"{date}-prev-{run_id}"
                os.replace(target, prev)
            os.replace(staged, target)
            if prev is not None and (prev / POSTED_NAME).is_file() and not (target / POSTED_NAME).exists():
                shutil.copy2(prev / POSTED_NAME, target / POSTED_NAME)  # post links must survive a rebuild swap
        except OSError as exc:
            if prev is not None and prev.exists() and not target.exists():
                os.replace(prev, target)
            result.update(result="failed", reasons=[f"SWAP_FAILED:{exc}"])
            return result
        rewrite_sidecar_paths(target, from_roots=[staged])
        shutil.rmtree(stage_root, ignore_errors=True)
        result.update(result="built", swapped=True, previousPack=str(prev) if prev else None, stagingDir=None, reasons=[])
        return result

    # -- orchestration
    def run(self, *, dates: Sequence[str] = (), next_n: int = 0, force: bool = False, dry_run: bool = False) -> int:
        started = self.now()
        planned = list(dates) if dates else window_dates(started.date(), next_n, self.min_date)
        if dry_run:
            for d in planned:
                state = self.pack_passes(d)
                approved = read_approval(self.social / d)
                if approved and not force:
                    label = "approved (would skip)" if not approval_problems(self.social / d, approved, self.probe) else "approved, failed validation (would not swap)"
                else:
                    label = "passes (would skip)" if state["ok"] and not force else "would build"
                _say(f"{d}: {label}")
            return EXIT_OK
        if not self.acquire_lock():
            self.append_log({"startedAt": _iso(started), "finishedAt": _iso(self.now()), "result": "skipped_locked",
                             "reason": "another daily_pack_build run is active", "dates": planned})
            _say("another run is active; nothing to do")
            return EXIT_OK
        record: dict[str, Any] = {"startedAt": _iso(started), "args": {"dates": list(dates), "next": next_n, "force": force},
                                  "plannedDates": planned, "results": [], "recoveries": [], "cleanup": []}
        prev_status = _read_json(self.status_path, {}) or {}
        record["missedSlotsBeforeThisRun"] = missed_slots(prev_status.get("lastRunAt"), started)
        try:
            self.write_status(state="running", runId=started.strftime("%Y%m%d-%H%M%S"), lastRunAt=_iso(started),
                              lastMissedSlots=record["missedSlotsBeforeThisRun"] or prev_status.get("lastMissedSlots", []))
            source = git_state(self.root, self.git)
            record.update(sourceCommit=source["sourceCommit"], head=source["head"], dirty=source["dirty"],
                          dirtyFiles=source["dirtyFiles"][:50])
            record["recoveries"] = self.recover_orphans()
            for rec in record["recoveries"]:
                _say(f"recovery {rec['date']}: {rec['result']}")
            budget: dict[str, Any] = {"started": None, "exhausted": False}
            for date in planned:
                res = self.build_date(date, force=force, source=source, budget=budget)
                record["results"].append(res)
                _say(f"{date}: {res['result']} {res.get('reasons') or ''}")
            record["cleanup"] = self.cleanup()
            outcomes = {r["result"] for r in record["results"]}
            recovery_results = {r.get("result") for r in record["recoveries"]}
            if "approved_pack_failed_validation" in outcomes:
                code, reason = EXIT_FAILED, "APPROVED_PACK_FAILED_VALIDATION"
            elif "RECOVERY_NO_VALID_CANDIDATE" in recovery_results:
                code, reason = EXIT_FAILED, "RECOVERY_NO_VALID_CANDIDATE"
            elif "gpu_busy" in outcomes or "not_attempted" in outcomes:
                code, reason = EXIT_GPU_BUSY, "GPU_BUSY"
            elif outcomes & {"partial", "failed"}:
                code, reason = EXIT_FAILED, "PARTIAL_OR_FAILED"
            elif "needs_review" in outcomes:
                code, reason = EXIT_FAILED, "NEEDS_REVIEW"
            elif outcomes & {"refused_past", "refused_bad_date"}:
                code, reason = EXIT_REFUSED, "REFUSED"
            else:
                code, reason = EXIT_OK, "OK"
            record.update(exit=code, reason=reason)
        except Exception as exc:  # never leave a half-written story
            code, reason = EXIT_FAILED, f"EXCEPTION:{type(exc).__name__}:{exc}"
            record.update(exit=code, reason=reason)
        finally:
            self.release_lock()
        finished = self.now()
        record["finishedAt"] = _iso(finished)
        self.append_log(record)
        window_days = next_n if next_n > 0 else DEFAULT_WINDOW_DAYS
        window = window_dates(finished.date(), window_days, self.min_date)
        missing = self.missing_dates(window)
        fields: dict[str, Any] = dict(
            state="idle", lastRunAt=_iso(started), lastRunFinishedAt=_iso(finished), lastResult=record["reason"], lastExit=code,
            lastSourceCommit=record.get("sourceCommit"), lastResults=[{"date": r["date"], "result": r["result"]} for r in record["results"]],
            lastRecoveries=record.get("recoveries") or [], lastCleanup=record.get("cleanup") or [],
            windowDays=window_days, windowDates=window, missingDates=missing,
            waitingFor=None, gpuBusy=None)
        if code == EXIT_OK:
            fields.update(lastSuccessAt=_iso(finished), lastSuccessDate=finished.date().isoformat())
        self.write_status(**fields)
        return code


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", action="append", default=[], help="build this date (YYYY-MM-DD); repeatable, built in order")
    ap.add_argument("--next", type=int, default=0, dest="next_n", help="build the missing dates among the next N weekdays, one at a time")
    ap.add_argument("--force", action="store_true", help="allow today/past dates, rebuild a passing or approved pack (old one kept as -prev-), or approve a pack that fails validation")
    ap.add_argument("--status", action="store_true", help="refresh the status file (missing dates, missed marker, approvals) and exit")
    ap.add_argument("--approve", metavar="DATE", help="write APPROVED.json for an existing pack (requires --by)")
    ap.add_argument("--reviewed-items", default=None, help="comma-separated item ids to record as pass reviews with --approve")
    ap.add_argument("--review", metavar="DATE", help="record a per-item identity review (requires --item and --by)")
    ap.add_argument("--item", default=None, help="item id for --review or --replace-item")
    ap.add_argument("--verdict", default="pass", help="review verdict (default: pass)")
    ap.add_argument("--replace-item", metavar="DATE", help="replace one item from --from (requires --item and --by): a still (refused on an approved pack) or an .mp4 clip with a .clip.json sidecar (swapped in place on an approved pack; only that item becomes NEEDS_REVIEW)")
    ap.add_argument("--from", dest="from_path", default=None, help="source still, or .mp4 clip (with <mp4>.clip.json beside it), for --replace-item")
    ap.add_argument("--unapprove", metavar="DATE", help="remove APPROVED.json for a date")
    ap.add_argument("--by", default=None, help="name recorded with --approve, --review or --replace-item")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--min-date", default=DEFAULT_MIN_DATE, help="first date --next may consider (default: first bank day)")
    ap.add_argument("--root", default=None)
    ap.add_argument("--gpu-retry-minutes", type=float, default=GPU_RETRY_INTERVAL_SECONDS / 60)
    ap.add_argument("--gpu-retry-max-hours", type=float, default=GPU_RETRY_MAX_SECONDS / 3600)
    args = ap.parse_args(argv)
    if sum(bool(x) for x in (args.approve, args.unapprove, args.review, args.replace_item)) > 1:
        ap.error("use only one of --approve / --unapprove / --review / --replace-item")
    if args.approve and not (args.by or "").strip():
        ap.error("--approve requires --by")
    if args.review and (not (args.by or "").strip() or not (args.item or "").strip()):
        ap.error("--review requires --item and --by")
    if args.replace_item and (not (args.by or "").strip() or not (args.item or "").strip() or not args.from_path):
        ap.error("--replace-item requires --item, --from and --by")
    builder = PackBuilder(args.root, min_date=args.min_date or None, gpu_retry_interval=args.gpu_retry_minutes * 60,
                          gpu_retry_max=args.gpu_retry_max_hours * 3600)
    if args.status:
        status = builder.refresh_status(args.next_n or DEFAULT_WINDOW_DAYS)
        _say(json.dumps(status, indent=2))
        return EXIT_OK
    if args.review:
        return builder.review_item(args.review, args.item, args.by, verdict=args.verdict)
    if args.replace_item:
        return builder.replace_item(args.replace_item, args.item, args.from_path, args.by)
    if args.approve:
        items = [p.strip() for p in str(args.reviewed_items or "").split(",") if p.strip()]
        return builder.approve(args.approve, args.by, force=args.force, reviewed_items=items or None)
    if args.unapprove:
        return builder.unapprove(args.unapprove)
    if not args.date and args.next_n <= 0:
        ap.error("give --date D (repeatable) or --next N, or --approve / --review / --replace-item / --unapprove / --status")
    return builder.run(dates=args.date, next_n=args.next_n, force=args.force, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
