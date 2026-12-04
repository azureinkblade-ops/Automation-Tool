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
    python daily_pack_build.py --status                      # refresh the status file only
    python daily_pack_build.py --next 5 --dry-run            # plan only, nothing written
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

DEFAULT_ROOT = r"C:\Users\David\Documents\Automation tool"
KOHYA_LORA_SHAS = frozenset({
    "D5D22D74E4D1669198C148BA36AA69D98BD231E36D6414578DF9310969FE85FF",  # Main Posts kohya
    "9EE8DE743D68375F2DC4B27DD3ECCDB29CB1D5EAE178D5DC11F68E71B362B388",  # realistic kohya
})
MIN_CLIP_SECONDS = 3.0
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
PREV_KEEP = 2
STAGING_MAX_AGE_DAYS = 3

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_GPU_BUSY = 0, 1, 4, 5

DATE_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")
PREV_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-prev-(.+)$")
STAGING_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.staging-(.+)$")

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


def validate_pack(pack_dir: Path, probe_duration: Callable[[Path], float | None] | None = None,
                  min_clip_seconds: float = MIN_CLIP_SECONDS) -> dict[str, Any]:
    """Return {"ok": bool, "reasons": [...], ...}. Fails closed on anything unreadable."""
    probe = probe_duration or default_probe_duration
    pack_dir = Path(pack_dir)
    reasons: list[str] = []
    manifest = _read_json(pack_dir / "manifest.json")
    if not isinstance(manifest, dict):
        return {"ok": False, "reasons": ["MANIFEST_MISSING_OR_UNREADABLE"], "items": 0}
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
    return {"ok": not reasons, "reasons": reasons, "items": len(items), "stills": stills, "clips": clips,
            "sourceCommit": manifest.get("sourceCommit")}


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
    return reasons


# ---------------------------------------------------------------- the builder
class PackBuilder:
    def __init__(self, root: str | os.PathLike[str] | None = None, *,
                 now: Callable[[], dt.datetime] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 run_runner: Callable[[str, Path, str], tuple[int, str]] | None = None,
                 probe_duration: Callable[[Path], float | None] | None = None,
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
            return {"ok": False, "reasons": ["PACK_MISSING"]}
        return validate_pack(pack, self.probe)

    def missing_dates(self, window: Sequence[str]) -> list[str]:
        return [d for d in window if not self.pack_passes(d)["ok"]]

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
        _write_json(self.status_path, status)
        return status

    def refresh_status(self, window_days: int = DEFAULT_WINDOW_DAYS) -> dict[str, Any]:
        """Read-only evaluation: recompute missing dates and the missed marker without building."""
        window = window_dates(self.now().date(), window_days, self.min_date)
        return self.write_status(windowDates=window, missingDates=self.missing_dates(window), windowDays=window_days)

    def append_log(self, record: dict[str, Any]) -> None:
        data = _read_json(self.log_path, None)
        entries = data.get("entries") if isinstance(data, dict) and isinstance(data.get("entries"), list) else []
        entries.append(record)
        _write_json(self.log_path, {"entries": entries[-LOG_KEEP:]})

    # -- approval commands
    def approve(self, date: str, by: str, *, force: bool = False) -> int:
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
                check = validate_pack(pack, self.probe)
                if not check["ok"] and not force:
                    record.update(result="approve_failed", reasons=["PACK_FAILED_VALIDATION", *check["reasons"][:20]])
                    code = EXIT_FAILED
                elif not (pack / "manifest.json").is_file():
                    record.update(result="approve_failed", reasons=["MANIFEST_MISSING"])
                    code = EXIT_FAILED
                else:
                    rec = {"date": date, "by": by, "when": record["when"],
                           "manifestSha256": sha256_file(pack / "manifest.json")}
                    _write_json(approval_marker(pack), rec)
                    record.update(result="approved", **rec)
                    code = EXIT_OK
            self.append_log(record)
            self.write_status(lastApprovalAction=record)
            _say(f"{date}: {record['result']}")
            return code
        finally:
            self.release_lock()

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
        approval = read_approval(pack)
        if not approval or approval.get("invalid"):
            return False
        manifest = pack / "manifest.json"
        if not manifest.is_file():
            return False
        return sha256_file(manifest).lower() == str(approval.get("manifestSha256") or "").lower()

    def _restore_to_live(self, date: str, live: Path, src: Path, result: str, *, staging: bool = False) -> dict[str, Any]:
        try:
            if staging:
                os.replace(src / "daily-social" / date, live)
                shutil.rmtree(src, ignore_errors=True)
            else:
                os.replace(src, live)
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
        """Keep the newest 2 -prev- folders per date; delete staging older than 3 days. Never delete live or approved packs."""
        actions: list[dict[str, Any]] = []
        if not self.social.is_dir():
            return actions
        cutoff = self.now() - dt.timedelta(days=STAGING_MAX_AGE_DAYS)
        prevs: dict[str, list[Path]] = {}
        for child in list(self.social.iterdir()):
            if not child.is_dir():
                continue
            if DATE_DIR_RE.match(child.name):
                continue  # live pack
            matched = STAGING_DIR_RE.match(child.name)
            if matched:
                staged = child / "daily-social" / matched.group(1)
                if read_approval(child) or read_approval(staged):
                    continue
                if self._mtime(child) < cutoff:
                    try:
                        shutil.rmtree(child)
                        actions.append({"action": "deleted_staging", "path": child.name})
                    except OSError as exc:
                        actions.append({"action": "delete_failed", "path": child.name, "error": str(exc)})
                continue
            matched = PREV_DIR_RE.match(child.name)
            if matched:
                prevs.setdefault(matched.group(1), []).append(child)
        for folders in prevs.values():
            protected = [p for p in folders if read_approval(p)]
            others = [p for p in folders if p not in protected]
            others.sort(key=lambda p: (p.name, self._mtime(p)), reverse=True)
            for path in others[PREV_KEEP:]:
                if DATE_DIR_RE.match(path.name) or read_approval(path):
                    continue
                try:
                    shutil.rmtree(path)
                    actions.append({"action": "deleted_prev", "path": path.name})
                except OSError as exc:
                    actions.append({"action": "delete_failed", "path": path.name, "error": str(exc)})
            _ = protected  # kept regardless of age or count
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
        check = validate_pack(staged, self.probe)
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
        except OSError as exc:
            if prev is not None and prev.exists() and not target.exists():
                os.replace(prev, target)
            result.update(result="failed", reasons=[f"SWAP_FAILED:{exc}"])
            return result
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
    ap.add_argument("--unapprove", metavar="DATE", help="remove APPROVED.json for a date")
    ap.add_argument("--by", default=None, help="name recorded with --approve")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--min-date", default=DEFAULT_MIN_DATE, help="first date --next may consider (default: first bank day)")
    ap.add_argument("--root", default=None)
    ap.add_argument("--gpu-retry-minutes", type=float, default=GPU_RETRY_INTERVAL_SECONDS / 60)
    ap.add_argument("--gpu-retry-max-hours", type=float, default=GPU_RETRY_MAX_SECONDS / 3600)
    args = ap.parse_args(argv)
    if args.approve and args.unapprove:
        ap.error("use only one of --approve / --unapprove")
    if args.approve and not (args.by or "").strip():
        ap.error("--approve requires --by")
    builder = PackBuilder(args.root, min_date=args.min_date or None, gpu_retry_interval=args.gpu_retry_minutes * 60,
                          gpu_retry_max=args.gpu_retry_max_hours * 3600)
    if args.status:
        status = builder.refresh_status(args.next_n or DEFAULT_WINDOW_DAYS)
        _say(json.dumps(status, indent=2))
        return EXIT_OK
    if args.approve:
        return builder.approve(args.approve, args.by, force=args.force)
    if args.unapprove:
        return builder.unapprove(args.unapprove)
    if not args.date and args.next_n <= 0:
        ap.error("give --date D (repeatable) or --next N, or --approve / --unapprove / --status")
    return builder.run(dates=args.date, next_n=args.next_n, force=args.force, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
