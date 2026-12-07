"""Record where and when Social posted a pack item, without touching the approved manifest.

``record_pack_post(pack, item, platform, url, posted_at)`` upserts one entry in ``<pack>/posted.json`` with an atomic
replace (tmp file + fsync + os.replace, under an O_EXCL lock file that records the PID and a timestamp). The lock is broken only if that PID is dead or the lock is older than 10 minutes. On Windows, PermissionError from the lock create is treated as contention (same as FileExistsError) and retried; a final failure raises PostRecordError (POSTED_LOCK_BUSY or POSTED_WRITE_FAILED) and never drops a record silently. A stale lock is renamed aside first and deleted only if the aside file is still that stale record, so a waiter cannot delete a newer holder's lock. The break is logged. It never opens ``manifest.json`` for writing, so
the approval hash (``APPROVED.json`` manifestSha256, which covers manifest.json only) is unaffected. ``validate_pack``
and ``approval_problems`` ignore ``posted.json``.

    from tools.pack_posted import record_pack_post
    record_pack_post("daily-social/2026-12-08", "EN-tiktok", "tiktok", "https://www.tiktok.com/@x/video/1",
                     "2026-12-08T09:03:00-07:00")

    python -m tools.pack_posted --pack <dir> --item EN-tiktok --platform tiktok --url https://... --posted-at 2026-12-08T09:03:00-07:00
    python -m tools.pack_posted --pack <dir> --show

An entry is keyed by (item, platform). Recording the same key again replaces the entry and keeps the earlier values
under ``history``. The item must exist in the manifest and, when the manifest item names a platform, must match it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

POSTED_NAME = "posted.json"
POSTED_LOCK_NAME = "posted.json.lock"
SCHEMA = 1
LOCK_WAIT_SECONDS = 10.0
LOCK_STALE_SECONDS = 10 * 60  # break only when the recorded PID is dead, or the lock is older than 10 minutes
LOCK_BREAKS: list[dict[str, Any]] = []
# Serialize in-process waiters so they do not open the lock file for a read
# while the holder is unlinking it (Windows cannot delete a file that is open).
_PROCESS_LOCK = threading.Lock()


class PostRecordError(ValueError):
    """Raised with a stable reason token; nothing is written."""


def _now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _norm_platform(value: Any) -> str:
    return str(value or "").strip().lower()


def _manifest_item(pack: Path, item_id: str) -> dict[str, Any]:
    manifest = _read_json(pack / "manifest.json")
    if not isinstance(manifest, dict):
        raise PostRecordError("MANIFEST_MISSING_OR_UNREADABLE")
    for item in manifest.get("items") or []:
        if isinstance(item, dict) and str(item.get("id")) == item_id:
            return item
    raise PostRecordError(f"ITEM_NOT_FOUND:{item_id}")


def _check_posted_at(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise PostRecordError("POSTED_AT_MISSING")
    try:
        dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PostRecordError(f"POSTED_AT_NOT_ISO:{text}") from exc
    return text


def read_posted(pack: str | os.PathLike[str]) -> dict[str, Any]:
    """The parsed posted.json, or an empty skeleton when absent or unreadable."""
    data = _read_json(Path(pack) / POSTED_NAME)
    if isinstance(data, dict) and isinstance(data.get("posts"), list):
        return data
    return {"schema": SCHEMA, "date": Path(pack).name, "posts": []}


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
    except OSError:
        return False


def _parse_lock(path: Path) -> dict[str, Any]:
    raw = ""
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return {}
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            return data
    try:
        return {"pid": int(raw), "when": ""}
    except ValueError:
        return {}


def _lock_age_seconds(path: Path, rec: dict[str, Any], now: float | None = None) -> float:
    now = time.time() if now is None else now
    if rec.get("when"):
        try:
            return now - dt.datetime.fromisoformat(str(rec["when"]).replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    try:
        return now - path.stat().st_mtime
    except OSError:
        return 0.0


def log_lock_break(path: Path, rec: dict[str, Any], reason: str) -> dict[str, Any]:
    entry = {"path": str(path), "pid": rec.get("pid"), "when": rec.get("when") or None,
             "reason": reason, "at": _now().isoformat(timespec="seconds")}
    LOCK_BREAKS.append(entry)
    print(f"POSTED_LOCK_BROKEN:pid={rec.get('pid')}:reason={reason}:path={path}", file=sys.stderr, flush=True)
    return entry



def _stale_lock_reason(path: Path, rec: dict[str, Any]) -> str | None:
    pid = rec.get("pid")
    try:
        age = _lock_age_seconds(path, rec)
    except OSError:
        age = 0.0
    if pid is not None and not pid_alive(pid):
        return "DEAD_PID"
    if age > LOCK_STALE_SECONDS:
        return "STALE"
    return None


def _same_lock_record(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (left.get("pid") == right.get("pid")
            and str(left.get("when") or "") == str(right.get("when") or ""))


def _break_stale_lock(path: Path, observed: dict[str, Any], reason: str) -> bool:
    """Atomically rename the lock aside; delete it only if it is still the stale record.

    A waiter must never unlink a newer holder's lock. If the file at the path is no
    longer the observed stale record (or is no longer stale), restore it and retry.
    """
    unique = path.with_name(f"{path.name}.breaking-{os.getpid()}-{time.time_ns()}")
    try:
        os.rename(str(path), str(unique))
    except OSError:
        return False
    rec = _parse_lock(unique)
    still = _same_lock_record(rec, observed) and _stale_lock_reason(unique, rec) is not None
    if still:
        log_lock_break(path, rec, reason)
        try:
            unique.unlink()
        except OSError:
            pass
        return True
    try:
        if not path.exists():
            os.rename(str(unique), str(path))
    except OSError:
        pass
    return False


class _Lock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: int | None = None
        self._thread_locked = False

    def __enter__(self) -> "_Lock":
        # Hold the process lock for the whole acquire+critical-section so sibling
        # threads never open the lock file while this thread is creating or unlinking it.
        _PROCESS_LOCK.acquire()
        self._thread_locked = True
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        try:
            while True:
                try:
                    self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    payload = json.dumps({"pid": os.getpid(), "when": _now().isoformat(timespec="seconds")})
                    os.write(self.fd, payload.encode("utf-8"))
                    return self
                except (FileExistsError, PermissionError):
                    # Windows often raises PermissionError (ERROR_ACCESS_DENIED) instead of
                    # FileExistsError when the lock exists or is delete-pending. Treat it as
                    # contention, wait, and retry. A real permission problem times out as
                    # POSTED_LOCK_BUSY rather than dropping the record.
                    rec = _parse_lock(self.path)
                    reason = _stale_lock_reason(self.path, rec)
                    if reason and _break_stale_lock(self.path, rec, reason):
                        continue
                    if time.monotonic() > deadline:
                        raise PostRecordError("POSTED_LOCK_BUSY")
                    time.sleep(0.05)
        except Exception:
            self._release_thread_lock()
            raise

    def _release_thread_lock(self) -> None:
        if self._thread_locked:
            self._thread_locked = False
            _PROCESS_LOCK.release()

    def _unlink_lock(self) -> None:
        # Retry: another process may still have the file open for a stale-record read.
        for _ in range(50):
            try:
                self.path.unlink()
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.01)

    def __exit__(self, *exc: Any) -> None:
        try:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            self._unlink_lock()
        finally:
            self._release_thread_lock()


def _atomic_write(path: Path, payload: Any) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def record_pack_post(pack: str | os.PathLike[str], item: str, platform: str, url: str, posted_at: str,
                     *, now: dt.datetime | None = None) -> dict[str, Any]:
    """Write or update the post record for (item, platform) in <pack>/posted.json. Returns the stored entry.

    Raises PostRecordError (nothing written) for a missing pack/manifest/item, a platform that does not match the item,
    a non-http(s) URL, or a posted_at that is not ISO-8601. manifest.json is only read.
    """
    pack = Path(pack)
    if not pack.is_dir():
        raise PostRecordError("PACK_MISSING")
    item_id = str(item or "").strip()
    if not item_id:
        raise PostRecordError("ITEM_MISSING")
    plat = _norm_platform(platform)
    if not plat:
        raise PostRecordError("PLATFORM_MISSING")
    link = str(url or "").strip()
    if not (link.lower().startswith("https://") or link.lower().startswith("http://")) or " " in link:
        raise PostRecordError(f"URL_NOT_HTTP:{link}")
    stamp = _check_posted_at(posted_at)
    manifest_item = _manifest_item(pack, item_id)
    item_platform = _norm_platform(manifest_item.get("platform"))
    if item_platform and item_platform != plat:
        raise PostRecordError(f"PLATFORM_MISMATCH:item={item_platform}:given={plat}")
    recorded_at = (now or _now()).isoformat(timespec="seconds")
    with _Lock(pack / POSTED_LOCK_NAME):
        data = read_posted(pack)
        posts = [p for p in data["posts"] if isinstance(p, dict)]
        entry: dict[str, Any] = {"item": item_id, "platform": plat, "url": link, "posted_at": stamp,
                                 "recorded_at": recorded_at}
        previous = next((p for p in posts if str(p.get("item")) == item_id and _norm_platform(p.get("platform")) == plat), None)
        if previous is not None:
            history = list(previous.get("history") or [])
            history.append({k: previous.get(k) for k in ("url", "posted_at", "recorded_at")})
            entry["history"] = history
            posts = [p for p in posts if p is not previous]
        posts.append(entry)
        out = {"schema": SCHEMA, "date": pack.name, "posts": posts, "updatedAt": recorded_at}
        try:
            _atomic_write(pack / POSTED_NAME, out)
        except OSError as exc:
            raise PostRecordError(f"POSTED_WRITE_FAILED:{type(exc).__name__}") from exc
    return entry


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pack", required=True, help="the pack folder, e.g. daily-social/2026-12-08")
    ap.add_argument("--show", action="store_true", help="print posted.json and exit")
    ap.add_argument("--item")
    ap.add_argument("--platform")
    ap.add_argument("--url")
    ap.add_argument("--posted-at", dest="posted_at")
    args = ap.parse_args(argv)
    if args.show:
        print(json.dumps(read_posted(args.pack), indent=2))
        return 0
    if not (args.item and args.platform and args.url and args.posted_at):
        ap.error("--item, --platform, --url and --posted-at are required")
    try:
        entry = record_pack_post(args.pack, args.item, args.platform, args.url, args.posted_at)
    except PostRecordError as exc:
        print(f"POST_NOT_RECORDED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(entry, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())