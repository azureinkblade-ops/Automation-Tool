"""Optional weekday-cadence media step, gated by --with-media.

Design (not run on the real GPU from tests or dry-run):
- Reuse an existing promo image or approved still first.
- Generate a still only when nothing reusable is found.
- Build each TikTok Wan clip through the existing 603cbeb chain, then apply
  the frame probe and SVD social hold already used by weekday_cadence_posts.
- Kai, Kael, Liang, and Jarek stills go to the identity approval batch.
- The GPU is taken only through the existing ExclusiveGpuLease, and only after
  a preflight that refuses to start or touch ComfyUI while a Research python or
  ffmpeg process is running. The production --with-media runner then brings
  ComfyUI up the same way the Wan clip step does (ensure_comfy_ready via the
  launcher, dynvram_disabled=True). It reuses a healthy instance already up,
  and stops Comfy at the end only if this runner started it. Tests inject stubs
  and never call the real launcher.

Default CLI dry-run never calls this producer. --with-media without --dry-run
still refuses the lease and generation when preflight or Comfy start fails, so a
mistaken invocation cannot start ComfyUI during a Research GPU test.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from tools.weekday_cadence_config import (
    COMFYUI_PORT,
    DEPICTION_GOVERNED,
    DEPICTION_NOT_GOVERNED,
    DEPICTION_SCENERY_ONLY,
    DEPICTION_UNKNOWN,
    HOLD_CLIP_MISSING,
    HOLD_GRAY_LOOK_UNDECIDED,
    IDENTITY_CHARACTERS,
    WAN_BACKEND,
)

StillFinder = Callable[[str, int | None], Path | None]
StillGenerator = Callable[[str, int | None], Path | None]
ClipProducer = Callable[..., Any]
ProcessLister = Callable[[], Sequence[Mapping[str, Any]]]
PortChecker = Callable[[int], bool]
LeaseFactory = Callable[[], Any]


class GpuPreflightError(RuntimeError):
    """Raised when the cadence must not take the GPU."""


class CadenceMediaPreflightError(RuntimeError):
    """Raised when --with-media cannot start. No pack should be written."""


def _default_bible_projection() -> Any:
    """CPU-only Studio Bible projection. Does not import app or use the GPU."""
    from tools.studio_bible_adapter import build_projection

    return build_projection("en", 1, "")


def bible_media_preflight(
    *,
    yaml_importer: Callable[[], Any] | None = None,
    projector: Callable[[], Any] | None = None,
    executable: str | None = None,
) -> tuple[bool, str]:
    """Check that yaml imports and a Studio Bible projection has usable canon.

    Returns (ok, message). On failure the message names sys.executable and
    what is missing. This does not change studio_bible_adapter's swallow of a
    missing yaml import; it checks yaml itself first so the failure is clear.
    """
    exe = str(executable or sys.executable)
    nl = chr(10)
    try:
        if yaml_importer is not None:
            yaml_importer()
        else:
            import yaml  # noqa: F401
    except Exception as exc:
        return False, (
            "WEEKDAY_CADENCE_MEDIA_PREFLIGHT_FAILED"
            + nl
            + "interpreter: "
            + exe
            + nl
            + "missing: yaml (import failed: "
            + type(exc).__name__
            + ": "
            + str(exc)
            + ")"
        )

    try:
        projection = projector() if projector is not None else _default_bible_projection()
    except Exception as exc:
        return False, (
            "WEEKDAY_CADENCE_MEDIA_PREFLIGHT_FAILED"
            + nl
            + "interpreter: "
            + exe
            + nl
            + "missing: Studio Bible projection (failed under this interpreter: "
            + type(exc).__name__
            + ": "
            + str(exc)
            + ")"
        )

    n_chars = len(getattr(projection, "characters", None) or ())
    n_locs = len(getattr(projection, "locations", None) or ())
    n_styles = len(getattr(projection, "styles", None) or ())
    missing: list[str] = []
    if n_chars <= 0:
        missing.append("characters")
    if n_locs <= 0:
        missing.append("locations")
    if n_styles <= 0:
        missing.append("style palettes")
    if missing:
        return False, (
            "WEEKDAY_CADENCE_MEDIA_PREFLIGHT_FAILED"
            + nl
            + "interpreter: "
            + exe
            + nl
            + "missing: Studio Bible "
            + ", ".join(missing)
            + " (loaded "
            + str(n_chars)
            + " characters, "
            + str(n_locs)
            + " locations, "
            + str(n_styles)
            + " style palettes; each must be > 0)"
        )
    return True, ""


def check_bible_media_preflight(**kwargs: Any) -> None:
    """Raise CadenceMediaPreflightError when the --with-media bible preflight fails."""
    ok, message = bible_media_preflight(**kwargs)
    if not ok:
        raise CadenceMediaPreflightError(message)


def default_port_free(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.3)
    try:
        result = sock.connect_ex(("127.0.0.1", int(port)))
        return result != 0
    except OSError:
        return True
    finally:
        sock.close()


def _command_looks_like_research(command: str) -> bool:
    text = str(command or "").lower()
    if not text:
        return False
    markers = (
        "comfyui",
        "comfy_ui",
        "comfy ui",
        "--listen 8188",
        ":8188",
        "research",
        "ffmpeg stress",
        "stress test",
    )
    return any(marker in text for marker in markers)


class ProcessListError(RuntimeError):
    """The local process list could not be read (error, timeout, empty or unparsable output)."""


PROCESS_LIST_UNAVAILABLE = "PROCESS_LIST_UNAVAILABLE"


def list_local_processes() -> list[dict[str, Any]]:
    """Process list. Raises ProcessListError on any failure: callers treat that as BUSY, never as "no processes"."""
    out: list[dict[str, Any]] = []
    try:
        import subprocess

        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process | Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"],
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        import json

        if completed.returncode != 0 or not str(completed.stdout or "").strip():
            raise ProcessListError(f"exit={completed.returncode} empty={not str(completed.stdout or '').strip()}")
        payload = json.loads(completed.stdout)
        if isinstance(payload, dict):
            payload = [payload]
        for row in payload or []:
            if isinstance(row, dict):
                out.append(
                    {
                        "pid": row.get("ProcessId"),
                        "name": str(row.get("Name") or ""),
                        "command": str(row.get("CommandLine") or ""),
                    }
                )
    except Exception as exc:
        raise ProcessListError(f"{type(exc).__name__}:{str(exc)[:120]}") from exc
    if not out:
        raise ProcessListError("empty process list")
    return out


def research_processes(
    processes: Sequence[Mapping[str, Any]] | None = None,
    *,
    lister: ProcessLister | None = None,
) -> list[dict[str, Any]]:
    try:
        rows = list(processes if processes is not None else (lister or list_local_processes)())
    except Exception as exc:  # noqa: BLE001 - an unreadable process list is BUSY, not empty
        return [{"pid": "unknown", "name": "python.exe", "command": f"{PROCESS_LIST_UNAVAILABLE}|{type(exc).__name__}|{str(exc)[:80]}"}]
    found: list[dict[str, Any]] = []
    for row in rows:
        name = str(row.get("name") or row.get("Name") or "").lower()
        command = str(row.get("command") or row.get("CommandLine") or "")
        if name.startswith("ffmpeg") or name == "ffmpeg.exe":
            found.append(dict(row))
            continue
        if "python" in name and _command_looks_like_research(command):
            found.append(dict(row))
    return found


PortOwnerLookup = Callable[[int], Mapping[str, Any] | None]

_CMD_SNIPPET_LIMIT = 100
_SECRET_FLAG_RE = re.compile(
    r"(?i)(--?[\w-]*(?:token|secret|passw(?:or)?d|api[-_]?key|apikey|auth|cookie|bearer|credential)[\w-]*)([=\s:]+)(\"[^\"]*\"|'[^']*'|\S+)"
)
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b([\w.-]*(?:token|secret|passw(?:or)?d|api[-_]?key|apikey|cookie|credential)[\w.-]*)=(\"[^\"]*\"|'[^']*'|\S+)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+\S+")
_LONG_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_\-+/=]{28,}\b")


def redact_command_snippet(command: Any, limit: int = _CMD_SNIPPET_LIMIT) -> str:
    """Short, single-line command text safe for a hold reason or log line.

    Redacts secret-looking flags, assignments, bearer values and long opaque
    tokens, collapses whitespace, strips colons that would break the reason
    field, and truncates. Never returns the raw command line.
    """
    text = " ".join(str(command or "").split())
    text = _SECRET_FLAG_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", text)
    text = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} <redacted>", text)
    text = _LONG_TOKEN_RE.sub("<redacted>", text)
    text = text.replace(":", "|")
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


def _row_pid(row: Mapping[str, Any]) -> str:
    for key in ("pid", "ProcessId", "processId"):
        value = row.get(key)
        if value not in (None, ""):
            return str(value)
    return "unknown"


def _row_name(row: Mapping[str, Any]) -> str:
    return str(row.get("name") or row.get("Name") or "").strip() or "unknown"


def default_port_owner(
    port: int,
    *,
    netstat_text: str | None = None,
    lister: ProcessLister | None = None,
) -> dict[str, Any] | None:
    """Best-effort owner (pid + image name) of a listening TCP port. Read-only."""
    text = netstat_text
    if text is None:
        try:
            completed = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            text = completed.stdout or ""
        except Exception:
            return None
    pid = None
    for line in str(text).splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            if parts[1].rsplit(":", 1)[-1] == str(int(port)):
                pid = parts[4]
                break
    if pid is None:
        return None
    name = "unknown"
    try:
        for row in (lister or list_local_processes)():
            if _row_pid(row) == str(pid):
                name = _row_name(row)
                break
    except Exception:
        pass
    return {"pid": pid, "name": name}


def port_in_use_reason(port: int, owner: Mapping[str, Any] | None) -> str:
    pid = _row_pid(owner) if owner else "unknown"
    name = _row_name(owner) if owner else "unknown"
    return f"GPU_PREFLIGHT:PORT_{int(port)}_IN_USE:pid={pid}:{name}"


def research_busy_reason(busy: Sequence[Mapping[str, Any]]) -> str:
    first = busy[0]
    snippet = redact_command_snippet(first.get("command") or first.get("CommandLine") or "")
    if not snippet:
        snippet = _row_name(first)
    extra = f":+{len(busy) - 1}_more" if len(busy) > 1 else ""
    return f"GPU_PREFLIGHT:RESEARCH_PROCESS_RUNNING:pid={_row_pid(first)}:{snippet}{extra}"


def gpu_preflight(
    *,
    port: int = COMFYUI_PORT,
    processes: Sequence[Mapping[str, Any]] | None = None,
    port_free: PortChecker | None = None,
    lister: ProcessLister | None = None,
    port_owner: PortOwnerLookup | None = None,
) -> tuple[bool, str]:
    checker = port_free or default_port_free
    if not checker(int(port)):
        owner = None
        if port_owner is not None:
            owner = port_owner(int(port))
        elif port_free is None:
            owner = default_port_owner(int(port), lister=lister)
        return False, port_in_use_reason(port, owner)
    busy = research_processes(processes, lister=lister)
    if busy:
        return False, research_busy_reason(busy)
    return True, ""



def research_gpu_busy(
    processes: Sequence[Mapping[str, Any]] | None = None,
    lister: ProcessLister | None = None,
) -> bool:
    return bool(research_processes(processes, lister=lister))



def _is_comfy_start_argv(args: Sequence[str]) -> bool:
    """True for a bare launcher start (no -Status / -Stop / -Foreground)."""
    for raw in list(args)[1:]:
        flag = str(raw).strip()
        if flag.startswith("-") or flag.startswith("/"):
            return False
    return True


def _windows_detached_creationflags() -> int:
    flags = 0
    if os.name == "nt":
        flags |= int(getattr(subprocess, "DETACHED_PROCESS", 0))
        flags |= int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    return flags


def cadence_comfy_port_ready(port: int = COMFYUI_PORT) -> bool:
    """True when something is accepting connections on the ComfyUI port."""
    return not default_port_free(int(port))


def cadence_comfy_health_ok(port: int = COMFYUI_PORT, timeout: float = 2.0) -> bool:
    """True when the local ComfyUI HTTP health endpoint answers."""
    import urllib.request

    url = f"http://127.0.0.1:{int(port)}/system_stats"
    try:
        with urllib.request.urlopen(url, timeout=float(timeout)) as resp:  # noqa: S310 (local ComfyUI)
            status = int(getattr(resp, "status", 200) or 200)
            return 200 <= status < 300
    except Exception:
        return False


COMFY_STATS_WAIT_S = 120.0


def wait_for_comfy_stats(
    port: int = COMFYUI_PORT,
    timeout: float = COMFY_STATS_WAIT_S,
    interval: float = 2.0,
    *,
    health: Callable[[], bool] | None = None,
    sleep: Callable[[float], Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> bool:
    """Poll ComfyUI's /system_stats until it answers (True) or ``timeout`` seconds pass (False).

    The launcher can report READY (port open) a little before the HTTP server answers; the first Wan submit then failed with
    "comfy unreachable".  Called after the runner starts ComfyUI and before the first clip."""
    probe = health or (lambda: cadence_comfy_health_ok(port))
    nap = sleep or time.sleep
    now = clock or time.monotonic
    deadline = now() + max(0.0, float(timeout))
    while True:
        if probe():
            return True
        if now() >= deadline:
            return False
        nap(max(0.0, float(interval)))


def run_cadence_comfy_start(
    args: Sequence[str],
    timeout: float,
    *,
    popen: Callable[..., Any] | None = None,
    port_ready: Callable[[], bool] | None = None,
    health: Callable[[], bool] | None = None,
    sleep: Callable[[float], Any] | None = None,
    clock: Callable[[], float] | None = None,
    log_path: str | Path | None = None,
    port: int = COMFYUI_PORT,
) -> tuple[int, str]:
    """Start the Comfy launcher detached and poll port 8188 / health.

    Never pipes child output, never calls wait()/communicate() on the start
    process, and closes any log handle in the parent right after spawn.
    """
    spawn = popen or subprocess.Popen
    port_is_up = port_ready or (lambda: cadence_comfy_port_ready(port))
    health_ok = health or (lambda: cadence_comfy_health_ok(port))
    nap = sleep or time.sleep
    now = clock or time.monotonic

    log_f = None
    if log_path is not None:
        log_f = open(log_path, "ab")  # noqa: SIM115
    try:
        popen_kw: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": log_f if log_f is not None else subprocess.DEVNULL,
            "stderr": subprocess.STDOUT if log_f is not None else subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kw["creationflags"] = _windows_detached_creationflags()
        else:
            popen_kw["start_new_session"] = True
        spawn(list(args), **popen_kw)
    finally:
        if log_f is not None:
            log_f.close()

    deadline = now() + max(0.0, float(timeout))
    while now() < deadline:
        if port_is_up() and health_ok():
            return 0, "detached_start:ready"
        nap(0.5)
    raise subprocess.TimeoutExpired(list(args), float(timeout))


def _run_short_launcher(
    args: Sequence[str],
    timeout: float,
    *,
    popen: Callable[..., Any] | None = None,
) -> tuple[int, str]:
    """Run -Status / -Stop, capturing output to a file (never a pipe)."""
    import tempfile

    spawn = popen or subprocess.Popen
    with tempfile.TemporaryFile() as out_f:
        popen_kw: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": out_f,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kw["creationflags"] = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        else:
            popen_kw["start_new_session"] = True
        proc = spawn(list(args), **popen_kw)
        try:
            rc = proc.wait(timeout=timeout)
        except BaseException:
            try:
                proc.kill()
            except Exception:
                pass
            raise
        out_f.seek(0)
        text = out_f.read().decode("utf-8", "replace")
    return rc, text


def cadence_launcher_runner(args: Sequence[str], timeout: float) -> tuple[int, str]:
    """Launcher runner for weekday cadence: detach starts, capture short commands."""
    if _is_comfy_start_argv(args):
        return run_cadence_comfy_start(args, timeout)
    return _run_short_launcher(args, timeout)


def ensure_cadence_comfy(
    *,
    cfg: Any = None,
    runner: Any = None,
    queue_probe: Any = None,
    sleep: Callable[[float], Any] | None = None,
) -> Any:
    """Start or reuse ComfyUI through the Wan launcher, with a detached start.

    The shared default_launcher_runner waits on the launcher process with
    redirected stdout. That can hang after READY if ComfyUI inherits the
    capture handle. Cadence therefore uses cadence_launcher_runner: start is
    detached (DEVNULL or a parent-closed log, Windows DETACHED_PROCESS /
    CREATE_NEW_PROCESS_GROUP, close_fds) and readiness is polled on port 8188
    / health. Tests must inject a stub; this default talks to the real launcher.
    """
    from tools.chapter_video_wiring import (
        ChapterVideoConfig,
        default_queue_probe,
        ensure_comfy_ready,
    )

    return ensure_comfy_ready(
        cfg or ChapterVideoConfig.from_env(),
        runner or cadence_launcher_runner,
        queue_probe or default_queue_probe,
        sleep or time.sleep,
    )


def stop_cadence_comfy_if_started(
    comfy: Any,
    *,
    cfg: Any = None,
    runner: Any = None,
) -> None:
    """Stop ComfyUI only when this runner started it (started_by_us=True)."""
    if not getattr(comfy, "ok", False) or not getattr(comfy, "started_by_us", False):
        return
    from tools.chapter_video_wiring import (
        ChapterVideoConfig,
        default_launcher_runner,
        stop_comfy_started_by_us,
    )

    stop_comfy_started_by_us(
        cfg or ChapterVideoConfig.from_env(),
        runner or default_launcher_runner,
    )


def _is_gray_look_held(item: Any) -> bool:
    return str(getattr(item, "hold_reason", "") or "") == HOLD_GRAY_LOOK_UNDECIDED


def _unheld_platforms(items: Sequence[Any] | None, novel: str, chapter: int | None) -> set[str]:
    if not items:
        return {"facebook", "instagram", "tiktok"}
    plats: set[str] = set()
    for item in items:
        if str(getattr(item, "novel", "") or "") != novel:
            continue
        if getattr(item, "source_chapter", None) != chapter:
            continue
        platform = str(getattr(item, "platform", "") or "")
        if platform == "x" or _is_gray_look_held(item):
            continue
        if platform:
            plats.add(platform)
    return plats


def _hold_all_plans(result: MediaPreparation, plans: Sequence[StillPlan], reason: str) -> None:
    for plan in plans:
        if plan.chapter is not None:
            result.generation_holds[(plan.novel, int(plan.chapter))] = reason


_GOVERNED_SIDECAR_STATUS = frozenset({"CANONICAL_IDENTITY_GOVERNED"})
_NOT_GOVERNED_SIDECAR_STATUS = frozenset({
    "NOT_APPLICABLE_NO_GOVERNED_CHARACTER",
    "NO_GOVERNED_CHARACTER",
})
_SCENERY_SIDECAR_CLASSES = frozenset({
    "SCENERY_ONLY", "ENVIRONMENT_ONLY", "OBJECT_ONLY", "ABSTRACT",
})


def depiction_from_still(path: Path | None) -> str:
    """Structured depiction evidence from the stills pipeline sidecar, if present.

    Missing or unreadable sidecars are unknown. This is never inferred from the
    novel alone.
    """
    if path is None:
        return DEPICTION_UNKNOWN
    image = Path(path)
    side = image.with_name(image.name + ".identity_preservation.json")
    if not side.is_file():
        return DEPICTION_UNKNOWN
    try:
        rec = json.loads(side.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return DEPICTION_UNKNOWN
    if not isinstance(rec, dict):
        return DEPICTION_UNKNOWN
    status = str(rec.get("CANON_DEPICTION_STATUS") or rec.get("DECISION") or "").strip()
    if (
        status in _GOVERNED_SIDECAR_STATUS
        or str(rec.get("APPROVED_CHARACTER_PORTRAIT") or "").strip().upper() == "YES"
        or str(rec.get("CHARACTER_ID") or rec.get("character_id") or "").strip()
    ):
        return DEPICTION_GOVERNED
    intent_class = str(rec.get("IMAGE_INTENT_CLASS") or "").strip().upper()
    if intent_class in _SCENERY_SIDECAR_CLASSES:
        return DEPICTION_SCENERY_ONLY
    if status in _NOT_GOVERNED_SIDECAR_STATUS or status.endswith("NO_GOVERNED_CHARACTER"):
        return DEPICTION_NOT_GOVERNED
    return DEPICTION_UNKNOWN


def identity_character_for(novel: str) -> str | None:
    return IDENTITY_CHARACTERS.get(str(novel).strip().upper())


@dataclass
class StillPlan:
    novel: str
    chapter: int | None
    path: Path | None
    origin: str  # existing_promo | approved_still | generate | missing
    identity_character: str | None = None
    needs_approval: bool = False

    @property
    def reusable(self) -> bool:
        return self.path is not None and self.origin in {"existing_promo", "approved_still"}


@dataclass
class MediaPreparation:
    stills: dict[str, Path] = field(default_factory=dict)
    clips: dict[str, Path] = field(default_factory=dict)
    stills_by_chapter: dict[tuple[str, int], Path] = field(default_factory=dict)
    clips_by_chapter: dict[tuple[str, int], Path] = field(default_factory=dict)
    tiktok_stills: dict[tuple[str, int], Path] = field(default_factory=dict)
    generation_holds: dict[tuple[str, int], str] = field(default_factory=dict)
    tiktok_holds: dict[tuple[str, int], str] = field(default_factory=dict)
    clip_holds: dict[tuple[str, int], str] = field(default_factory=dict)
    identity_needed: dict[str, bool] = field(default_factory=dict)
    plans: list[StillPlan] = field(default_factory=list)
    preflight_ok: bool = True
    preflight_reason: str = ""
    generated: list[str] = field(default_factory=list)
    lease_acquired: bool = False


def plan_still(
    novel: str,
    chapter: int | None,
    *,
    existing: Path | None = None,
    finder: StillFinder | None = None,
) -> StillPlan:
    character = identity_character_for(novel)
    if existing is not None and Path(existing).is_file():
        return StillPlan(
            novel=novel,
            chapter=chapter,
            path=Path(existing),
            origin="existing_promo",
            identity_character=character,
            needs_approval=False,
        )
    found = finder(novel, chapter) if finder is not None else None
    if found is not None and Path(found).is_file():
        return StillPlan(
            novel=novel,
            chapter=chapter,
            path=Path(found),
            origin="approved_still",
            identity_character=character,
            needs_approval=False,
        )
    return StillPlan(
        novel=novel,
        chapter=chapter,
        path=None,
        origin="missing",
        identity_character=character,
        needs_approval=False,
    )


def _acquire_lease(lease: Any, job_id: str) -> None:
    if lease is None:
        return
    kind = getattr(lease, "KIND_I2V", "i2v")
    lease.acquire(job_id, kind, stage="CADENCE_WITH_MEDIA", backend_id=WAN_BACKEND)


def _release_lease(lease: Any, job_id: str) -> None:
    if lease is None:
        return
    try:
        lease.release(job_id)
    except Exception:
        return



def _accepts_size(generate_still) -> bool:
    if generate_still is None:
        return False
    try:
        import inspect

        sig = inspect.signature(generate_still)
    except (TypeError, ValueError):
        return False
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()):
        return True
    return "size" in sig.parameters


def _call_generate_still(generate_still, novel, chapter, size=None):
    """Call generate_still, requesting size only when the callable accepts it."""
    if size is None:
        return generate_still(novel, chapter)
    if not _accepts_size(generate_still):
        return None
    return generate_still(novel, chapter, size=size)


def _still_pixel_size(path: Path | None) -> tuple[int, int] | None:
    if path is None or not Path(path).is_file():
        return None
    try:
        from PIL import Image

        with Image.open(path) as image:
            return image.size
    except Exception:
        return None


def prepare_media(
    *,
    novels: Sequence[str],
    chapters: Mapping[str, int | None],
    with_media: bool,
    dry_run: bool,
    existing_stills: Mapping[str, Path] | None = None,
    finder: StillFinder | None = None,
    generate_still: StillGenerator | None = None,
    produce_clip: ClipProducer | None = None,
    gpu_lease: Any = None,
    lease_factory: LeaseFactory | None = None,
    port: int = COMFYUI_PORT,
    port_free: PortChecker | None = None,
    processes: Sequence[Mapping[str, Any]] | None = None,
    lister: ProcessLister | None = None,
    port_owner: PortOwnerLookup | None = None,
    job_id: str = "weekday-cadence-media",
    items: Sequence[Any] | None = None,
    output_dir: Path | None = None,
    acquire_lease: bool = True,
    ensure_comfy: Callable[..., Any] | None = None,
    stop_comfy: Callable[..., Any] | None = None,
    wait_comfy: Callable[[], bool] | None = None,
) -> MediaPreparation:
    """Resolve or (optionally) generate per-novel stills and Wan clips.

    Tests inject stubs for finder, generate_still, produce_clip, lease, and
    preflight. This function never imports ComfyUI or ffmpeg itself.
    """
    result = MediaPreparation()
    if not with_media:
        return result

    existing = dict(existing_stills or {})
    jobs: list[tuple[str, int | None]] = []
    seen: set[tuple[str, int | None]] = set()
    provided_items = items is not None and len(list(items)) > 0
    if provided_items:
        for item in items:
            if getattr(item, "platform", "") == "x":
                continue
            if _is_gray_look_held(item):
                continue
            novel = str(getattr(item, "novel", "") or "")
            chapter = getattr(item, "source_chapter", None)
            key = (novel, chapter)
            if not novel or key in seen:
                continue
            seen.add(key)
            jobs.append(key)
    if not jobs and not provided_items:
        jobs = [(str(novel), chapters.get(novel)) for novel in novels]

    plans: list[StillPlan] = []
    for novel, chapter in jobs:
        plans.append(
            plan_still(
                novel,
                chapter,
                existing=existing.get(novel),
                finder=finder,
            )
        )
    result.plans = plans
    for plan in plans:
        if plan.needs_approval:
            result.identity_needed[plan.novel] = True
        if plan.path is not None:
            result.stills[plan.novel] = plan.path
            if plan.chapter is not None:
                result.stills_by_chapter[(plan.novel, int(plan.chapter))] = plan.path

    from tools.weekday_cadence_stills import STILL_SIZE_TIKTOK

    def _platforms_for(plan):
        return _unheld_platforms(items, plan.novel, plan.chapter)

    needs_generation = [
        plan
        for plan in plans
        if plan.path is None and _platforms_for(plan) & {"facebook", "instagram"}
    ]
    needs_clips = [plan for plan in plans if "tiktok" in _platforms_for(plan)]
    for plan in plans:
        if plan.path is None or plan.chapter is None:
            continue
        if _still_pixel_size(plan.path) == STILL_SIZE_TIKTOK:
            result.tiktok_stills[(plan.novel, int(plan.chapter))] = plan.path
    can_native_tiktok = _accepts_size(generate_still)
    needs_tiktok = [
        plan
        for plan in plans
        if plan.chapter is not None
        and (plan.novel, int(plan.chapter)) not in result.tiktok_stills
        and can_native_tiktok
        and "tiktok" in _platforms_for(plan)
    ]
    must_use_gpu = (not dry_run) and (
        bool(needs_generation) or bool(needs_tiktok) or (
            produce_clip is not None and bool(needs_clips)
        )
    )

    if dry_run or not must_use_gpu:
        result.preflight_ok, result.preflight_reason = True, "DRY_RUN" if dry_run else ""
        return result

    busy_rows = research_processes(processes, lister=lister)
    if busy_rows:
        reason = research_busy_reason(busy_rows)
        result.preflight_ok = False
        result.preflight_reason = reason
        _hold_all_plans(result, plans, reason)
        return result

    comfy = None
    if ensure_comfy is not None:
        comfy = ensure_comfy()
        if not getattr(comfy, "ok", False):
            detail = str(getattr(comfy, "reason", "") or "UNAVAILABLE")
            reason = f"GPU_PREFLIGHT:COMFY_NOT_READY:{detail}"
            result.preflight_ok = False
            result.preflight_reason = reason
            _hold_all_plans(result, plans, reason)
            return result
        result.preflight_ok = True
        result.preflight_reason = str(getattr(comfy, "reason", "") or "")
    else:
        ok, reason = gpu_preflight(
            port=port, processes=processes, port_free=port_free, lister=lister,
            port_owner=port_owner,
        )
        result.preflight_ok = ok
        result.preflight_reason = reason
        if not ok:
            _hold_all_plans(result, plans, reason)
            return result

    lease = gpu_lease if gpu_lease is not None else (lease_factory() if lease_factory else None)
    acquired = False
    try:
        if lease is not None and acquire_lease:
            _acquire_lease(lease, job_id)
            acquired = True
            result.lease_acquired = True
        if generate_still is not None:
            from tools.weekday_cadence_stills import STILL_SIZE_TIKTOK, StillGenerationBlocked

            def _record_hold(plan, reason: str) -> None:
                if plan.chapter is not None:
                    result.generation_holds[(plan.novel, int(plan.chapter))] = reason

            def _run_generate(plan, size=None):
                try:
                    if size is None:
                        return _call_generate_still(generate_still, plan.novel, plan.chapter)
                    return _call_generate_still(
                        generate_still, plan.novel, plan.chapter, size=size
                    )
                except StillGenerationBlocked as exc:
                    _record_hold(plan, str(exc))
                    return None
                except Exception as exc:
                    _record_hold(plan, f"STILL_GENERATION_BLOCKED:{type(exc).__name__}")
                    return None

            for plan in needs_generation:
                generated = _run_generate(plan)
                if generated is not None and Path(generated).is_file():
                    plan.path = Path(generated)
                    plan.origin = "generate"
                    result.stills[plan.novel] = plan.path
                    if plan.chapter is not None:
                        result.stills_by_chapter[(plan.novel, int(plan.chapter))] = plan.path
                    result.generated.append(plan.novel)
                    if _still_pixel_size(plan.path) == STILL_SIZE_TIKTOK:
                        result.tiktok_stills[(plan.novel, int(plan.chapter))] = plan.path
                elif plan.chapter is not None and (plan.novel, int(plan.chapter)) not in result.generation_holds:
                    _record_hold(plan, "STILL_GENERATION_MISSING_ARTIFACT")

            for plan in needs_tiktok:
                if plan.chapter is None or not _accepts_size(generate_still):
                    continue
                key = (plan.novel, int(plan.chapter))
                if key in result.tiktok_stills:
                    continue
                if key in result.generation_holds and plan.path is None:
                    # Square generation already blocked; do not invent a TikTok still.
                    continue
                try:
                    generated = _call_generate_still(
                        generate_still, plan.novel, plan.chapter, size=STILL_SIZE_TIKTOK
                    )
                except Exception as exc:
                    generated = None
                    result.tiktok_holds[key] = (
                        f"TIKTOK_STILL_BLOCKED:{type(exc).__name__}:{redact_command_snippet(exc, 90)}"
                    )
                if generated is not None and Path(generated).is_file():
                    if _still_pixel_size(generated) == STILL_SIZE_TIKTOK:
                        result.tiktok_stills[key] = Path(generated)
                        if plan.novel not in result.generated:
                            result.generated.append(plan.novel)
                    else:
                        result.tiktok_holds[key] = "TIKTOK_STILL_NOT_NATIVE_720X1280"
                    # Non-native artifacts are discarded. Never letterbox or pad.
                elif generated is None and key not in result.tiktok_holds:
                    result.tiktok_holds[key] = "TIKTOK_STILL_NOT_PRODUCED"
                # TikTok-only failures do not write generation_holds (that map
                # also flags the FB/IG square). Missing TikTok media is held later.

        if produce_clip is not None and needs_clips and wait_comfy is not None:
            if not wait_comfy():
                # ComfyUI never answered /system_stats: no clip can render. The TikTok items are held with a clear reason and keep their
                # 720x1280 still (Social can post the still); nothing falls back to another backend.
                for plan in needs_clips:
                    if plan.chapter is not None:
                        result.clip_holds[(plan.novel, int(plan.chapter))] = (
                            f"{HOLD_CLIP_MISSING}:COMFY_UNREACHABLE:/system_stats did not answer within {COMFY_STATS_WAIT_S:g}s"
                        )
                needs_clips = []
        if produce_clip is not None:
            for plan in needs_clips:
                chapter = plan.chapter
                still = None
                if chapter is not None:
                    still = result.tiktok_stills.get((plan.novel, int(chapter)))
                if still is None:
                    continue
                try:
                    clip = produce_clip(still, novel=plan.novel, chapter=plan.chapter)
                except Exception as exc:  # noqa: BLE001 - one failed clip must not lose the manifest for the whole day
                    result.clip_holds[(plan.novel, int(chapter))] = f"CLIP_PRODUCE_ERROR:{type(exc).__name__}:{redact_command_snippet(exc, 120)}"
                    continue
                path = getattr(clip, "path", clip)
                if isinstance(path, Path) and path.is_file():
                    result.clips[plan.novel] = path
                    if chapter is not None:
                        result.clips_by_chapter[(plan.novel, int(chapter))] = path
    finally:
        if acquired:
            _release_lease(lease, job_id)
        if comfy is not None and getattr(comfy, "started_by_us", False):
            if stop_comfy is not None:
                stop_comfy(comfy)
            else:
                stop_cadence_comfy_if_started(comfy)
    return result
