#!/usr/bin/env python3
"""GPU gate and pluggable stage backends for tools/build_comic_episode.py.

Nothing in this module touches the GPU at import time. The gate refuses unless --allow-gpu was passed AND
assert_gpu_clear() passes (spec windows, scheduled-task state, Research's processes). Backends are looked up by
name from the config (panel_backends / motion_backends / music_backends); no model is hard-coded as a default.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from tools.comic_episode_script import ComicError

GPU_STAGES = ("panels", "motion", "music")


# ---------------------------------------------------------------- guard

def _minutes(text: str) -> int:
    hh, mm = text.split(":")
    return int(hh) * 60 + int(mm)


def default_task_state(task: str) -> str:
    """Scheduled-task state via PowerShell (read-only query, same as Research's assert_gpu_clear)."""
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"(Get-ScheduledTask -TaskName {task} -ErrorAction Stop).State"],
        capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout or "task state unreadable").strip()[:200])
    return out.stdout.strip()


def default_research_busy() -> list[dict[str, Any]]:
    """Research's ComfyUI/GPU processes via the repo's existing preflight (read-only process listing)."""
    from tools import weekday_cadence_media as cadence  # lazy: only when a GPU stage is really attempted
    return cadence.research_processes()


def assert_gpu_clear(config: Mapping[str, Any], *, now: dt.datetime | None = None,
                     task_state: Callable[[str], str] | None = None,
                     research_busy: Callable[[], Sequence[Any]] | None = None) -> None:
    """Raise ComicError(GPU_NOT_CLEAR:...) unless it is safe to start or continue a GPU stage."""
    now = now or dt.datetime.now()
    minute = now.hour * 60 + now.minute
    for start, end in config.get("no_gpu_windows") or []:
        if _minutes(start) <= minute < _minutes(end):
            raise ComicError("GPU_NOT_CLEAR", f"NO_GPU_WINDOW:{now:%H:%M} is inside {start}-{end}")
    query = task_state or default_task_state
    for task in config.get("gpu_tasks") or []:
        try:
            state = query(task)
        except Exception as exc:  # noqa: BLE001 - an unreadable task state is BUSY, not clear
            raise ComicError("GPU_NOT_CLEAR", f"TASK_STATE_UNAVAILABLE:{task}:{type(exc).__name__}") from exc
        if state not in ("Ready", "Disabled"):
            raise ComicError("GPU_NOT_CLEAR", f"TASK_BUSY:{task}:state={state}")
    probe = research_busy or default_research_busy
    try:
        busy = list(probe())
    except Exception as exc:  # noqa: BLE001
        raise ComicError("GPU_NOT_CLEAR", f"RESEARCH_PROCESS_LIST_UNAVAILABLE:{type(exc).__name__}") from exc
    if busy:
        raise ComicError("GPU_NOT_CLEAR", f"RESEARCH_PROCESS_RUNNING:{len(busy)}")


class GpuGate:
    """check(stage) is called before every GPU stage and before every GPU item."""

    def __init__(self, allow_gpu: bool, config: Mapping[str, Any],
                 guard: Callable[[], None] | None = None) -> None:
        self.allow_gpu = bool(allow_gpu)
        self.config = config
        self._guard = guard
        self.checks = 0

    def check(self, stage: str) -> None:
        if stage not in GPU_STAGES:
            return
        if not self.allow_gpu:
            raise ComicError("GPU_NOT_ALLOWED", f"stage '{stage}' needs --allow-gpu")
        self.checks += 1
        if self._guard is not None:
            self._guard()
        else:
            assert_gpu_clear(self.config)


# ---------------------------------------------------------------- backends

class Backend:
    """generate(job) writes job['out_path'] and returns small metadata. Never called without the gate."""

    name = "backend"
    type = "base"

    def generate(self, job: Mapping[str, Any]) -> dict[str, Any]:  # pragma: no cover - interface
        raise NotImplementedError

    def fingerprint(self) -> dict[str, Any]:
        return {"name": self.name, "type": self.type}


def _fmt(value: Any, job: Mapping[str, Any]) -> str:
    try:
        return str(value).format(**job)
    except (KeyError, IndexError) as exc:
        raise ComicError("BACKEND_TEMPLATE", f"unknown placeholder {exc} in {value!r}") from exc


class CommandBackend(Backend):
    """argv template run as a subprocess: placeholders {prompt} {negative} {seed} {width} {height} {frames}
    {fps} {image} {seconds} {out}. ref_flag adds [ref_flag, path] for each identity ref."""

    type = "command"

    def __init__(self, name: str, cfg: Mapping[str, Any], runner: Callable[..., Any] | None = None) -> None:
        argv = cfg.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ComicError("BACKEND_CONFIG", f"{name}: argv must be a non-empty list of strings")
        self.name, self.cfg, self._runner = name, dict(cfg), runner or subprocess.run

    def fingerprint(self) -> dict[str, Any]:
        return {"name": self.name, "type": self.type, "argv": self.cfg["argv"], "ref_flag": self.cfg.get("ref_flag")}

    def generate(self, job: Mapping[str, Any]) -> dict[str, Any]:
        out = Path(job["out_path"])
        out.parent.mkdir(parents=True, exist_ok=True)
        values = {**job, "out": job["out_path"]}
        argv = [_fmt(a, values) for a in self.cfg["argv"]]
        flag = self.cfg.get("ref_flag")
        if flag:
            for ref in job.get("refs") or []:
                argv += [str(flag), str(ref)]
        started = time.perf_counter()
        done = self._runner(argv, capture_output=True, text=True, timeout=float(self.cfg.get("timeout_s", 3600)))
        if getattr(done, "returncode", 1) != 0:
            tail = (getattr(done, "stderr", "") or getattr(done, "stdout", "") or "")[-400:]
            raise ComicError("BACKEND_FAILED", f"{self.name}:exit={done.returncode}:{tail}")
        if not out.is_file() or out.stat().st_size == 0:
            raise ComicError("BACKEND_NO_OUTPUT", f"{self.name}:{out}")
        return {"backend": self.name, "wall_s": round(time.perf_counter() - started, 2)}


Http = Callable[[str, str, bytes | None], bytes]


def _urllib_http(method: str, url: str, body: bytes | None) -> bytes:
    req = urllib.request.Request(url, data=body, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310 - local ComfyUI only
        return resp.read()


class ComfyUiBackend(Backend):
    """Submits a ComfyUI workflow JSON (one per model) with {{placeholders}} replaced; it NEVER starts ComfyUI.

    Placeholders in string values: {{prompt}} {{negative}} {{seed}} {{width}} {{height}} {{frames}} {{fps}}
    {{image}} {{ref1}}..{{ref4}} {{out_prefix}}. A string that is exactly one placeholder keeps its JSON type.
    """

    type = "comfyui"

    def __init__(self, name: str, cfg: Mapping[str, Any], http: Http | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        workflow = cfg.get("workflow")
        if not workflow:
            raise ComicError("BACKEND_CONFIG", f"{name}: workflow path required")
        self.name, self.cfg, self._http, self._sleep = name, dict(cfg), http or _urllib_http, sleep
        self.server = str(cfg.get("server", "http://127.0.0.1:8188")).rstrip("/")

    def fingerprint(self) -> dict[str, Any]:
        wf = Path(self.cfg["workflow"])
        from tools.comic_episode_script import sha256_file
        return {"name": self.name, "type": self.type, "server": self.server, "workflow": str(wf),
                "workflow_sha256": sha256_file(wf) if wf.is_file() else None}

    @staticmethod
    def fill(node: Any, values: Mapping[str, Any]) -> Any:
        if isinstance(node, str):
            whole = re.fullmatch(r"\{\{(\w+)\}\}", node)
            if whole and whole.group(1) in values:
                return values[whole.group(1)]
            return re.sub(r"\{\{(\w+)\}\}", lambda m: str(values.get(m.group(1), m.group(0))), node)
        if isinstance(node, list):
            return [ComfyUiBackend.fill(n, values) for n in node]
        if isinstance(node, dict):
            return {k: ComfyUiBackend.fill(v, values) for k, v in node.items()}
        return node

    def generate(self, job: Mapping[str, Any]) -> dict[str, Any]:
        wf_path = Path(self.cfg["workflow"])
        if not wf_path.is_file():
            raise ComicError("BACKEND_CONFIG", f"{self.name}: workflow missing {wf_path}")
        values: dict[str, Any] = {k: job[k] for k in ("prompt", "negative", "seed", "width", "height", "frames", "fps", "image")
                                  if k in job}
        for index, ref in enumerate(job.get("refs") or [], start=1):
            values[f"ref{index}"] = str(ref)
        values["out_prefix"] = f"comic_{Path(job['out_path']).stem}_{uuid.uuid4().hex[:6]}"
        workflow = self.fill(json.loads(wf_path.read_text(encoding="utf-8")), values)
        started = time.perf_counter()
        sub = json.loads(self._http("POST", self.server + "/prompt",
                                    json.dumps({"prompt": workflow, "client_id": uuid.uuid4().hex}).encode()))
        prompt_id = sub.get("prompt_id")
        if not prompt_id:
            raise ComicError("BACKEND_FAILED", f"{self.name}:no prompt_id:{str(sub)[:200]}")
        deadline = time.monotonic() + float(self.cfg.get("timeout_s", 3600))
        outputs: dict[str, Any] = {}
        while time.monotonic() < deadline:
            hist = json.loads(self._http("GET", f"{self.server}/history/{prompt_id}", None))
            entry = hist.get(prompt_id)
            if entry and (entry.get("outputs") or (entry.get("status") or {}).get("completed")):
                outputs = entry.get("outputs") or {}
                break
            self._sleep(float(self.cfg.get("poll_s", 2.0)))
        else:
            raise ComicError("BACKEND_TIMEOUT", f"{self.name}:{prompt_id}")
        files = [f for node in outputs.values() for key in ("images", "gifs", "videos", "audio")
                 for f in (node.get(key) or [])]
        wanted = self.cfg.get("output_node")
        if wanted and str(wanted) in outputs:
            node = outputs[str(wanted)]
            files = [f for key in ("images", "gifs", "videos", "audio") for f in (node.get(key) or [])]
        if not files:
            raise ComicError("BACKEND_NO_OUTPUT", f"{self.name}:{prompt_id}")
        f = files[0]
        query = urllib.parse.urlencode({"filename": f["filename"], "subfolder": f.get("subfolder", ""), "type": f.get("type", "output")})
        data = self._http("GET", f"{self.server}/view?{query}", None)
        out = Path(job["out_path"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        if not data:
            raise ComicError("BACKEND_NO_OUTPUT", f"{self.name}:empty")
        return {"backend": self.name, "prompt_id": prompt_id, "wall_s": round(time.perf_counter() - started, 2)}


BACKEND_TYPES: dict[str, Callable[..., Backend]] = {"command": CommandBackend, "comfyui": ComfyUiBackend}
CONFIG_KEY = {"panels": "panel_backends", "motion": "motion_backends", "music": "music_backends"}
DEFAULT_KEY = {"panels": "default_panel_backend", "motion": "default_motion_backend", "music": "default_music_backend"}


def resolve_backend(stage: str, name: str | None, config: Mapping[str, Any],
                    injected: Mapping[str, Backend] | None = None) -> Backend:
    """Backend by name from injected test backends first, then config. No name and no default is an error."""
    name = name or config.get(DEFAULT_KEY[stage])
    if not name:
        raise ComicError(f"{stage.upper()}_BACKEND_UNSET", f"pass --{ {'panels': 'panel', 'motion': 'motion', 'music': 'music'}[stage] }-backend "
                         f"or set {DEFAULT_KEY[stage]} (no model is chosen by default)")
    if injected and name in injected:
        return injected[name]
    entry = (config.get(CONFIG_KEY[stage]) or {}).get(name)
    if not isinstance(entry, Mapping):
        raise ComicError("BACKEND_UNKNOWN", f"{stage}:{name}")
    kind = str(entry.get("type", ""))
    if kind not in BACKEND_TYPES:
        raise ComicError("BACKEND_CONFIG", f"{name}: type must be one of {sorted(BACKEND_TYPES)}")
    return BACKEND_TYPES[kind](name, entry)
