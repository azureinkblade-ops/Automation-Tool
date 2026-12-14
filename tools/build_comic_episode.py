#!/usr/bin/env python3
"""Staged, resumable builder for the Eternal Nexus animated-comic pilot (16:9, 1920x1080, H.264/AAC).

Stages (each writes <work>/manifests/<stage>.json with input hash + output SHAs and is skipped on rerun when valid):
  validate  script.json schema + lexicon (CPU)           panels  (GPU, gated)  panel images
  plan      per-segment plan, 16:9 output (CPU)          motion  (GPU, gated)  Wan clips
  vo        per-line Kokoro VO (CPU, lazy import)         music   (GPU, gated)  music bed (opt-in --music-bed)
  assemble  ffmpeg: zoom holds, crossfades, VO, ducked music, loudnorm -16 LUFS / -1.5 dBTP (CPU)

GPU stages run only with --allow-gpu AND a passing assert_gpu_clear(); backends are pluggable through the config
(panel_backends / motion_backends / music_backends) and no model is chosen by default. This tool never starts ComfyUI,
never writes a DB/ledger, and writes only under --work and --out.

Spec: ComfyUI-Launch/comic-pilot-20261213/COMIC_PILOT_SPEC.md. Script: Writer's EN-pilot-script.json.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from tools import comic_episode_gpu as gpu
from tools import reel_kokoro_vo as vo
from tools.comic_episode_script import (
    ComicError, build_plan, canonical_json, frame_ceil, json_sha, layout, load_config, load_pronunciation_file,
    load_script, merge_config, normalize_pronunciation, normalize_script, panel_duration, card_duration, place_lines,
    sha256_bytes, sha256_file, validate_script, XFADE_S,
)

EXIT_OK, EXIT_FAILED, EXIT_INVALID, EXIT_GPU = 0, 1, 3, 4
STAGES = ("validate", "plan", "panels", "motion", "vo", "music", "assemble")
CHOICES = STAGES + ("all",)
CPU_AUTO = ("validate", "plan", "vo")          # prerequisites that are run automatically when missing
MANIFEST_VERSION = 1
CRF = 18
AUDIO_BITRATE = "192k"
AUDIO_RATE = 48000
CARD_BG = "0x07080f"
LOUDNESS_TARGET, TRUEPEAK_LIMIT = -16.0, -1.0   # single-pass loudnorm: allow +-1.5 LU, TP up to -1.0 after AAC


# ---------------------------------------------------------------- context + manifests

class Ctx:
    def __init__(self, *, script: Path, work: Path, out: Path | None = None, config: Mapping[str, Any] | None = None,
                 refs: Path | None = None, pronunciation: Path | None = None, voices: Path | None = None,
                 allow_gpu: bool = False, resume: bool = True, force: bool = False, dry_run: bool = False,
                 panel_backend: str | None = None, motion_backend: str | None = None, music_backend: str | None = None,
                 music_bed: bool = False, still_fallback: bool = False, ffmpeg: str | None = None, ffprobe: str | None = None,
                 model_dir: str | None = None, voice: str = vo.DEFAULT_VOICE, speed: float = vo.DEFAULT_SPEED,
                 title_card_image: Path | None = None, cta_card_image: Path | None = None,
                 gate: gpu.GpuGate | None = None, backends: Mapping[str, gpu.Backend] | None = None,
                 synth_factory: Callable[[str], tuple[Callable[[str, float], Any], dict[str, Any]]] | None = None,
                 log: Callable[[str], None] | None = None) -> None:
        self.script, self.work = Path(script), Path(work)
        self.out = Path(out) if out else None
        self.config = dict(config) if config is not None else merge_config(None)
        self.refs = Path(refs) if refs else None
        self.pronunciation, self.voices = (Path(pronunciation) if pronunciation else None), (Path(voices) if voices else None)
        self.allow_gpu, self.resume, self.force, self.dry_run = allow_gpu, resume, force, dry_run
        self.panel_backend, self.motion_backend, self.music_backend = panel_backend, motion_backend, music_backend
        self.music_bed, self.still_fallback = music_bed, still_fallback
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe
        self.model_dir, self.voice, self.speed = model_dir, voice, speed
        self.title_card_image = Path(title_card_image) if title_card_image else None
        self.cta_card_image = Path(cta_card_image) if cta_card_image else None
        self.gate = gate or gpu.GpuGate(allow_gpu, self.config)
        self.backends = dict(backends or {})
        self.synth_factory = synth_factory
        self.log = log or (lambda msg: print(msg, file=sys.stderr))
        self.digests: dict[str, str] = {}
        self.timings: dict[str, float] = {}
        self._synths: dict[str, Any] = {}

    def path(self, *parts: str) -> Path:
        return self.work.joinpath(*parts)


def _rel(ctx: Ctx, path: Path) -> str:
    try:
        return path.resolve().relative_to(ctx.work.resolve()).as_posix()
    except ValueError:
        return str(path)


def manifest_file(ctx: Ctx, stage: str) -> Path:
    return ctx.path("manifests", f"{stage}.json")


def outputs_digest(entries: Sequence[Mapping[str, Any]]) -> str:
    return json_sha(sorted((e["path"], e["sha256"]) for e in entries))


def describe_outputs(ctx: Ctx, paths: Sequence[Path]) -> list[dict[str, Any]]:
    return [{"path": _rel(ctx, p), "sha256": sha256_file(p), "bytes": p.stat().st_size} for p in sorted(set(paths))]


def read_valid(ctx: Ctx, stage: str, input_hash: str) -> dict[str, Any] | None:
    """The stage manifest when it is complete, built from the same inputs, and every output still has its SHA."""
    path = manifest_file(ctx, stage)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if data.get("status") != "complete" or data.get("version") != MANIFEST_VERSION or data.get("input_hash") != input_hash:
        return None
    for entry in data.get("outputs") or []:
        target = ctx.work / entry["path"]
        if not target.is_file() or sha256_file(target) != entry["sha256"]:
            return None
    return data


def write_manifest(ctx: Ctx, stage: str, input_hash: str, status: str, outputs: Sequence[Mapping[str, Any]],
                   details: Mapping[str, Any], wall_s: float, error: str | None = None) -> dict[str, Any]:
    data = {"version": MANIFEST_VERSION, "stage": stage, "status": status, "input_hash": input_hash,
            "outputs": list(outputs), "output_digest": outputs_digest(outputs), "details": dict(details),
            "wall_s": round(wall_s, 3), "error": error, "written": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    path = manifest_file(ctx, stage)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data


def write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _file_sha_or_none(path: Path | str | None) -> str | None:
    return sha256_file(Path(path)) if path and Path(path).is_file() else None


# ---------------------------------------------------------------- pure stage computations

def compute_validate(ctx: Ctx, *, advisory: bool = False) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """(report, normalized script or None). Pure; writes nothing. advisory=True (dry-run only) still normalizes a script
    that has validation errors so the plan can be previewed; real stages never do."""
    data = load_script(ctx.script)
    extra = load_pronunciation_file(ctx.pronunciation)
    entries = normalize_pronunciation(data.get("pronunciation")) + extra
    report = validate_script(data, ctx.config, script_pronunciation=entries)
    normalized = None
    if report["ok"] or advisory:
        try:
            normalized = normalize_script(data, ctx.config, pronunciation_file=extra, strict=report["ok"])
        except (KeyError, TypeError, AttributeError):
            normalized = None            # structurally broken script: no advisory plan
    return report, normalized


def compute_plan(ctx: Ctx, normalized: Mapping[str, Any]) -> dict[str, Any]:
    return build_plan(normalized, ctx.config, ctx.refs)


def refs_snapshot(ctx: Ctx) -> list[str]:
    if not ctx.refs or not ctx.refs.is_dir():
        return []
    return sorted(f"{p.name}:{p.stat().st_size}" for p in ctx.refs.glob("*.png"))


# ---------------------------------------------------------------- stage: validate / plan

def stage_input_hash(ctx: Ctx, stage: str) -> str:
    cfg = ctx.config
    if stage == "validate":
        return json_sha({"script": sha256_file(ctx.script) if ctx.script.is_file() else None, "cfg": json_sha(cfg),
                         "pron": _file_sha_or_none(ctx.pronunciation)})
    if stage == "plan":
        return json_sha({"validate": upstream_digest(ctx, "validate"), "cfg": json_sha(cfg), "refs": refs_snapshot(ctx)})
    if stage == "panels":
        return json_sha({"plan": upstream_digest(ctx, "plan"), "backend": ctx.panel_backend or cfg.get("default_panel_backend")})
    if stage == "motion":
        return json_sha({"plan": upstream_digest(ctx, "plan"), "panels": upstream_digest(ctx, "panels"),
                         "backend": ctx.motion_backend or cfg.get("default_motion_backend")})
    if stage == "vo":
        return json_sha({"plan": upstream_digest(ctx, "plan"), "voices": _file_sha_or_none(ctx.voices), "voice": ctx.voice,
                         "speed": ctx.speed, "synth": synth_identity(ctx)})
    if stage == "music":
        return json_sha({"vo": upstream_digest(ctx, "vo"), "prompt": cfg.get("music_prompt"),
                         "backend": ctx.music_backend or cfg.get("default_music_backend")})
    if stage == "assemble":
        return json_sha({"plan": upstream_digest(ctx, "plan"), "vo": upstream_digest(ctx, "vo"),
                         "music": upstream_digest(ctx, "music") if ctx.music_bed else None,
                         "mix": cfg.get("music_mix"), "files": assemble_input_shas(ctx), "still": ctx.still_fallback,
                         "cards": [_file_sha_or_none(ctx.title_card_image), _file_sha_or_none(ctx.cta_card_image)],
                         "cfg": json_sha({k: cfg.get(k) for k in ("output_size", "fps", "interp", "zoom_end", "xfade_s", "font_file")})})
    raise ComicError("STAGE_UNKNOWN", stage)


def upstream_digest(ctx: Ctx, stage: str) -> str:
    """output_digest of a valid upstream stage (CPU prerequisites run automatically; GPU ones must already exist)."""
    if stage in ctx.digests:
        return ctx.digests[stage]
    if stage in CPU_AUTO:
        result = run_stage(ctx, stage)
        return result["output_digest"]
    path = manifest_file(ctx, stage)
    if not path.is_file():
        raise ComicError("UPSTREAM_STAGE_MISSING", stage)
    data = read_json(path)
    if data.get("status") != "complete":
        raise ComicError("UPSTREAM_STAGE_MISSING", f"{stage}:status={data.get('status')}")
    for entry in data.get("outputs") or []:
        if not (ctx.work / entry["path"]).is_file() or sha256_file(ctx.work / entry["path"]) != entry["sha256"]:
            raise ComicError("UPSTREAM_STAGE_STALE", f"{stage}:{entry['path']}")
    ctx.digests[stage] = data["output_digest"]
    return data["output_digest"]


def impl_validate(ctx: Ctx) -> tuple[list[Path], dict[str, Any]]:
    report, normalized = compute_validate(ctx)
    rp = write_json(ctx.path("validate", "report.json"), report)
    if normalized is None:
        first = report["errors"][:6]
        raise ComicError("SCRIPT_INVALID", f"{len(report['errors'])} errors (see {rp}): " + "; ".join(
            f"{e['code']}[{e['panel']}]{(':' + e['detail']) if e['detail'] else ''}" for e in first))
    npth = write_json(ctx.path("validate", "script.normalized.json"), normalized)
    return [rp, npth], {"panels": report["panel_count"], "warnings": report["warnings"], "lexicon_entries": normalized["lexicon_entries"]}


def load_normalized(ctx: Ctx) -> dict[str, Any]:
    upstream_digest(ctx, "validate")
    return read_json(ctx.path("validate", "script.normalized.json"))


def load_plan(ctx: Ctx) -> dict[str, Any]:
    upstream_digest(ctx, "plan")
    return read_json(ctx.path("plan", "plan.json"))


def impl_plan(ctx: Ctx) -> tuple[list[Path], dict[str, Any]]:
    plan = compute_plan(ctx, load_normalized(ctx))
    return [write_json(ctx.path("plan", "plan.json"), plan)], {"totals": plan["totals"]}


# ---------------------------------------------------------------- GPU stages (backends are pluggable; gate first)

def _ref_paths(seg: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for ref in seg.get("identity_refs") or []:
        if Path(ref["ref_full"]).is_file() and Path(ref["ref_face"]).is_file():
            paths += [ref["ref_full"], ref["ref_face"]]
    return paths


def _check_refs(plan: Mapping[str, Any], ctx: Ctx) -> None:
    missing = []
    for seg in plan["segments"]:
        if seg["kind"] != "panel":
            continue
        for ref in seg["identity_refs"]:
            full, face = Path(ref["ref_full"]), Path(ref["ref_face"])
            if ref["requirement"] == "required" and not (full.is_file() and face.is_file()):
                missing.append(f"p{seg['panel']:02d}:{ref['slug']}")
    if missing:
        raise ComicError("REFS_MISSING", ",".join(missing) + ("" if ctx.refs else " (pass --refs DIR with <name>_full.png/_face.png)"))


def _item_valid(sidecar: Path, out: Path, item_hash: str) -> bool:
    if not (sidecar.is_file() and out.is_file()):
        return False
    try:
        meta = read_json(sidecar)
    except (OSError, json.JSONDecodeError):
        return False
    return meta.get("item_hash") == item_hash and meta.get("sha256") == sha256_file(out)


def _run_gpu_items(ctx: Ctx, stage: str, backend: gpu.Backend, items: Sequence[tuple[str, Path, dict[str, Any], dict[str, Any]]]
                   ) -> tuple[list[Path], dict[str, Any]]:
    """items: (key, out_path, job, sidecar_extra). Each item resumes on its own (sidecar hash + output SHA)."""
    outputs: list[Path] = []
    done, skipped = [], []
    fp = backend.fingerprint()
    for key, out, job, extra in items:
        sidecar = out.with_suffix(".json")
        item_hash = json_sha({"job": {k: v for k, v in job.items() if k != "out_path"}, "backend": fp, "extra": extra})
        outputs += [out, sidecar]
        if ctx.resume and not ctx.force and _item_valid(sidecar, out, item_hash):
            skipped.append(key)
            continue
        ctx.gate.check(stage)                        # before every item: windows / tasks / Research can change mid-run
        meta = backend.generate({**job, "out_path": str(out)})
        if not out.is_file() or out.stat().st_size == 0:
            raise ComicError("BACKEND_NO_OUTPUT", f"{stage}:{key}")
        write_json(sidecar, {**{k: v for k, v in job.items() if k != "out_path"}, **extra, "item_hash": item_hash,
                             "sha256": sha256_file(out), "backend": fp, "meta": meta})
        done.append(key)
    return outputs, {"backend": fp, "generated": done, "skipped_valid": skipped}


def impl_panels(ctx: Ctx) -> tuple[list[Path], dict[str, Any]]:
    plan = load_plan(ctx)
    ctx.gate.check("panels")
    backend = gpu.resolve_backend("panels", ctx.panel_backend, ctx.config, ctx.backends)
    _check_refs(plan, ctx)
    w, h = plan["panel_gen_size"]
    items = []
    for seg in plan["segments"]:
        if seg["kind"] != "panel":
            continue
        refs = _ref_paths(seg)
        job = {"panel": seg["panel"], "prompt": seg["image_prompt"], "negative": "", "seed": seg["seed"], "width": w, "height": h,
               "refs": refs}
        items.append((seg["key"], ctx.path("panels", f"{seg['key']}.png"), job, {"ref_shas": [sha256_file(Path(r)) for r in refs]}))
    return _run_gpu_items(ctx, "panels", backend, items)


def impl_motion(ctx: Ctx) -> tuple[list[Path], dict[str, Any]]:
    plan = load_plan(ctx)
    upstream_digest(ctx, "panels")
    ctx.gate.check("motion")
    backend = gpu.resolve_backend("motion", ctx.motion_backend, ctx.config, ctx.backends)
    w, h = plan["panel_gen_size"]
    items = []
    for seg in plan["segments"]:
        if seg["kind"] != "panel":
            continue
        image = ctx.path("panels", f"{seg['key']}.png")
        job = {"panel": seg["panel"], "prompt": seg["motion_prompt"], "negative": seg["motion_negative"], "seed": seg["seed"],
               "width": w, "height": h, "frames": seg["frames"], "fps": int(ctx.config["wan_fps"]), "image": str(image)}
        items.append((seg["key"], ctx.path("motion", f"{seg['key']}.mp4"), job, {"image_sha": sha256_file(image)}))
    return _run_gpu_items(ctx, "motion", backend, items)


def impl_music(ctx: Ctx) -> tuple[list[Path], dict[str, Any]]:
    vo_data = load_vo(ctx)
    ctx.gate.check("music")
    backend = gpu.resolve_backend("music", ctx.music_backend, ctx.config, ctx.backends)
    seconds = round(float(vo_data["total_s"]) + 2.0, 3)        # spec: total length + 2 s
    job = {"prompt": ctx.config["music_prompt"], "seconds": seconds, "seed": int(ctx.config["style_seed"])}
    return _run_gpu_items(ctx, "music", backend, [("bed", ctx.path("music", "bed.wav"), job, {})])


# ---------------------------------------------------------------- stage: vo (Kokoro, lazy import; fake synth in tests)

def synth_identity(ctx: Ctx) -> str:
    if ctx.synth_factory is not None:
        return str(getattr(ctx.synth_factory, "identity", "injected"))
    try:
        folder = vo.resolve_model_dir(ctx.model_dir)
        model = folder / vo.MODEL_FILE
        return f"kokoro|{folder}|{model.stat().st_size}|{int(model.stat().st_mtime)}"
    except vo.VoError:
        return "kokoro:unresolved"


def synth_for(ctx: Ctx, voice: str) -> Callable[[str, float], Any]:
    if voice not in ctx._synths:
        if ctx.synth_factory is not None:
            ctx._synths[voice] = ctx.synth_factory(voice)[0]
        else:
            ctx._synths[voice] = vo.load_kokoro_synth(ctx.model_dir, voice)[0]   # lazy kokoro_onnx import
    return ctx._synths[voice]


def load_voices(ctx: Ctx) -> dict[str, Any]:
    if ctx.voices is None:
        return {}
    try:
        data = read_json(ctx.voices)
    except (OSError, json.JSONDecodeError) as exc:
        raise ComicError("VOICES_UNREADABLE", f"{ctx.voices}:{exc}") from exc
    if not isinstance(data, dict):
        raise ComicError("VOICES_UNREADABLE", "voices.json must be an object speaker -> voice | {voice, speed}")
    return data


def voice_for(ctx: Ctx, voices: Mapping[str, Any], speaker: str) -> tuple[str, float]:
    entry = voices.get(speaker)
    if isinstance(entry, str):
        return entry, ctx.speed
    if isinstance(entry, Mapping):
        return str(entry.get("voice", ctx.voice)), float(entry.get("speed", ctx.speed))
    return ctx.voice, ctx.speed


def impl_vo(ctx: Ctx) -> tuple[list[Path], dict[str, Any]]:
    plan = load_plan(ctx)
    voices = load_voices(ctx)
    cfg = ctx.config
    xfade = float(cfg.get("xfade_s", XFADE_S))
    outputs: list[Path] = []
    rows: list[dict[str, Any]] = []
    durations: list[float] = []
    problems: list[str] = []
    for seg in plan["segments"]:
        lines, line_durs = [], []
        for index, line in enumerate(seg["lines"]):
            voice, speed = voice_for(ctx, voices, line["speaker"])
            samples = synth_for(ctx, voice)(line["spoken"], speed)
            dur = len(samples) / vo.VO_SAMPLE_RATE
            if dur <= 0:
                raise ComicError("VO_EMPTY", f"{seg['key']}[{index}]")
            wav = ctx.path("vo", f"{seg['key']}_{index}.wav")
            wav.parent.mkdir(parents=True, exist_ok=True)
            vo.write_wav(wav, samples)
            outputs.append(wav)
            line_durs.append(dur)
            lines.append({"wav": _rel(ctx, wav), "dur_s": round(dur, 4), "speaker": line["speaker"], "role": line["role"],
                          "qualifier": line.get("qualifier"), "text": line["text"], "spoken": line["spoken"],
                          "voice": voice, "speed": speed})
        starts, vo_s = place_lines(line_durs)
        for line, start in zip(lines, starts):
            line["start_s"] = start
        try:
            if seg["kind"] == "panel":
                dur = panel_duration(seg["writer_duration_s"], vo_s, seg["clip_s"], cfg, label=seg["key"])
            else:
                dur = card_duration(seg["writer_duration_s"], vo_s, cfg, label=seg["key"])
        except ComicError as exc:
            problems.append(str(exc))
            dur = 0.0
        durations.append(dur)
        rows.append({"key": seg["key"], "kind": seg["kind"], "vo_s": vo_s, "dur_s": dur, "hold_s": None,
                     "clip_s": seg.get("clip_s"), "lines": lines})
    if problems:
        raise ComicError("VO_TIMING", "; ".join(problems))
    starts, total = layout(durations, xfade)
    for row, start in zip(rows, starts):
        row["start_s"] = start
        row["hold_s"] = round(max(row["dur_s"] - (row["clip_s"] or 0.0), 0.0), 4)
    vo_json = write_json(ctx.path("vo", "vo.json"), {"total_s": total, "xfade_s": xfade, "segments": rows})
    outputs.append(vo_json)
    speech = sum(r["vo_s"] for r in rows)
    return outputs, {"total_s": total, "speech_s": round(speech, 3), "segments": len(rows),
                     "max_hold_s": max(r["hold_s"] for r in rows)}


def load_vo(ctx: Ctx) -> dict[str, Any]:
    upstream_digest(ctx, "vo")
    return read_json(ctx.path("vo", "vo.json"))


# ---------------------------------------------------------------- ffmpeg helpers (CPU only: libx264 + native filters)

def resolve_bins(ctx: Ctx) -> tuple[str, str]:
    from tools import build_rotating_reel as reel        # lazy: heavy imports only for assemble/check
    try:
        return reel.resolve_bins(ctx.ffmpeg, ctx.ffprobe)
    except reel.ReelError as exc:
        raise ComicError("FFMPEG_MISSING", str(exc)) from exc


def run_cmd(cmd: Sequence[str], *, what: str, timeout: float = 3600) -> subprocess.CompletedProcess[str]:
    try:
        done = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ComicError("FFMPEG_MISSING", cmd[0]) from exc
    except subprocess.TimeoutExpired as exc:
        raise ComicError("FFMPEG_TIMEOUT", what) from exc
    if done.returncode != 0:
        raise ComicError("FFMPEG_FAILED", f"{what}:exit={done.returncode}:{(done.stderr or '')[-1500:]}")
    return done


def probe_duration(ffprobe: str, path: Path) -> float:
    done = run_cmd([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)], what="ffprobe")
    try:
        return float(done.stdout.strip())
    except ValueError as exc:
        raise ComicError("DURATION_UNREADABLE", str(path)) from exc


def escape_drawtext(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\u2019").replace("%", "\\%")
            .replace(",", "\\,"))


def font_path_filter(path: str) -> str:
    return path.replace("\\", "/").replace(":", "\\:")


def interp_filter(mode: str, fps: int) -> str:
    if mode == "fps":
        return f"fps={fps}"
    if mode == "minterpolate":
        return f"minterpolate=fps={fps}:mi_mode=blend"
    if mode == "blend":
        return f"framerate=fps={fps}"
    raise ComicError("CONFIG_INVALID", f"interp={mode}")


def _cover(w: int, h: int) -> str:
    return f"scale={w}:{h}:flags=lanczos:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"


def _zoom_chain(w: int, h: int, fps: int, zoom_end: float, frames: int, darken: bool) -> str:
    """Slow zoom on a still frame (zoompan d=1 over a looped, finite input), 2x oversampled to avoid jitter."""
    step = (zoom_end - 1.0) / max(frames - 1, 1)
    chain = (f"scale={w * 2}:{h * 2}:flags=lanczos:force_original_aspect_ratio=increase,crop={w * 2}:{h * 2},"
             f"zoompan=z='min(1+{step:.6f}*on,{zoom_end})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={w}x{h}:fps={fps},setsar=1")
    if darken:
        chain += ",eq=brightness=-0.3:saturation=0.8"
    return chain + ",format=yuv420p"


SHOT_ENC = ["-c:v", "libx264", "-preset", "medium", "-crf", str(CRF), "-pix_fmt", "yuv420p", "-an"]


def build_hold_extract_cmd(ffmpeg: str, clip: Path, out_png: Path) -> list[str]:
    return [ffmpeg, "-y", "-sseof", "-0.5", "-i", str(clip), "-an", "-update", "1", "-frames:v", "30", str(out_png)]


def build_segment_cmd(ffmpeg: str, spec: Mapping[str, Any]) -> list[str]:
    """One segment mp4 (video only). mode clip: motion clip then a slow-zoom hold of its last frame (never a loop);
    mode still: slow zoom on an image for the whole segment; mode color: card background (+ optional drawtext)."""
    w, h = spec["size"]
    fps = int(spec["fps"])
    total = int(spec["total_frames"])
    mode = spec["mode"]
    zoom_end = float(spec.get("zoom_end", 1.12))
    darken = bool(spec.get("darken"))
    if mode == "clip":
        clip_n = int(spec["clip_frames"])
        hold_n = total - clip_n
        a = (f"[0:v]{_cover(w, h)},{interp_filter(spec.get('interp', 'blend'), fps)},trim=end_frame={clip_n},"
             f"setpts=PTS-STARTPTS,format=yuv420p")
        cmd = [ffmpeg, "-y", "-i", str(spec["clip"])]
        if hold_n > 0:
            cmd += ["-loop", "1", "-framerate", str(fps), "-t", f"{hold_n / fps:.6f}", "-i", str(spec["image"])]
            fc = (f"{a}[a];[1:v]{_zoom_chain(w, h, fps, zoom_end, hold_n, darken)}[b];"
                  f"[a][b]concat=n=2:v=1:a=0[v]")
        else:
            fc = a + "[v]"
        cmd += ["-filter_complex", fc, "-map", "[v]", "-frames:v", str(total), "-r", str(fps)]
    elif mode == "still":
        cmd = [ffmpeg, "-y", "-loop", "1", "-framerate", str(fps), "-t", f"{total / fps:.6f}", "-i", str(spec["image"]),
               "-vf", _zoom_chain(w, h, fps, zoom_end, total, darken), "-frames:v", str(total), "-r", str(fps)]
    elif mode == "color":
        vf = "format=yuv420p"
        if spec.get("text") and spec.get("font_file"):
            vf = (f"drawtext=fontfile='{font_path_filter(str(spec['font_file']))}':text='{escape_drawtext(str(spec['text']))}':"
                  f"fontcolor=white:fontsize={max(h // 14, 12)}:x=(w-text_w)/2:y=(h-text_h)/2,format=yuv420p")
        cmd = [ffmpeg, "-y", "-f", "lavfi", "-i", f"color=c={CARD_BG}:s={w}x{h}:r={fps}", "-vf", vf,
               "-frames:v", str(total), "-r", str(fps)]
    else:
        raise ComicError("SEGMENT_MODE", str(mode))
    return cmd + SHOT_ENC + [str(spec["out"])]


def build_join_cmd(ffmpeg: str, segs: Sequence[Path], durs: Sequence[float], xfade: float, fps: int, out: Path) -> list[str]:
    """Crossfade (xfade) chain over the segment videos; video only."""
    if not segs:
        raise ComicError("ASSEMBLE_EMPTY")
    cmd = [ffmpeg, "-y"]
    for seg in segs:
        cmd += ["-i", str(seg)]
    if len(segs) == 1:
        fc, last = "[0:v]format=yuv420p[v]", "[v]"
    else:
        parts, prev, offset = [], "0:v", 0.0
        for index in range(1, len(segs)):
            offset += durs[index - 1] - xfade
            parts.append(f"[{prev}][{index}:v]xfade=transition=fade:duration={xfade}:offset={offset:.3f}[x{index}]")
            prev = f"x{index}"
        parts.append(f"[{prev}]format=yuv420p[v]")
        fc, last = ";".join(parts), "[v]"
    return cmd + ["-filter_complex", fc, "-map", last, "-r", str(fps), "-c:v", "libx264", "-preset", "medium",
                  "-crf", str(CRF), "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.1", "-an", str(out)]


def vo_events(vo_data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Absolute output-timeline start/end of every spoken line (segment start + xfade lead + line start)."""
    xfade = float(vo_data["xfade_s"])
    events = []
    for seg in vo_data["segments"]:
        for line in seg["lines"]:
            start = float(seg["start_s"]) + xfade + float(line["start_s"])
            events.append({"key": seg["key"], "wav": line["wav"], "start_s": round(start, 4),
                           "end_s": round(start + float(line["dur_s"]), 4), "speaker": line["speaker"], "role": line["role"],
                           "text": line["text"]})
    return events


def build_audio_cmd(ffmpeg: str, wavs: Sequence[tuple[Path, float]], total_s: float, out: Path, *,
                    music: Path | None = None, mix: Mapping[str, Any] | None = None) -> list[str]:
    """Silence base + each VO line placed with adelay (amix normalize=0), optional ducked music bed, then the
    shared loudnorm chain (-16 LUFS / -1.5 dBTP). Music is off unless a bed path is passed."""
    mix = dict(mix or {})
    cmd = [ffmpeg, "-y", "-f", "lavfi", "-t", f"{total_s:.3f}", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo"]
    for wav, _ in wavs:
        cmd += ["-i", str(wav)]
    parts, labels = [], ["[0:a]"]
    for index, (_, start) in enumerate(wavs, start=1):
        ms = int(round(start * 1000))
        parts.append(f"[{index}:a]aresample={AUDIO_RATE},aformat=channel_layouts=stereo,adelay={ms}|{ms}[v{index}]")
        labels.append(f"[v{index}]")
    parts.append("".join(labels) + f"amix=inputs={len(labels)}:duration=first:normalize=0:dropout_transition=0[vo]")
    if music is not None:
        m = len(wavs) + 1
        cmd += ["-i", str(music)]
        fade_out = float(mix.get("fade_out_s", 1.8))
        parts += [
            "[vo]asplit=2[vo_a][vo_k]",
            f"[{m}:a]aresample={AUDIO_RATE},aformat=channel_layouts=stereo,atrim=0:{total_s:.3f},apad=whole_dur={total_s:.3f},"
            f"volume={float(mix.get('gain_db', -16.0))}dB,afade=t=in:d={float(mix.get('fade_in_s', 1.0))},"
            f"afade=t=out:st={max(total_s - fade_out, 0):.3f}:d={fade_out}[bed]",
            f"[bed][vo_k]sidechaincompress=threshold={float(mix.get('threshold', 0.03))}:ratio={float(mix.get('ratio', 3.0))}:"
            f"attack={float(mix.get('attack_ms', 30.0))}:release={float(mix.get('release_ms', 400.0))}[duck]",
            "[vo_a][duck]amix=inputs=2:duration=first:normalize=0[mixed]",
            f"[mixed]{vo.VO_AUDIO_FILTER}[a]",
        ]
    else:
        parts.append(f"[vo]{vo.VO_AUDIO_FILTER}[a]")
    return cmd + ["-filter_complex", ";".join(parts), "-map", "[a]", "-t", f"{total_s:.3f}", "-c:a", "pcm_s16le",
                  "-ar", str(AUDIO_RATE), "-ac", "2", str(out)]


def build_mux_cmd(ffmpeg: str, video: Path, audio: Path, total_s: float, out: Path) -> list[str]:
    return [ffmpeg, "-y", "-i", str(video), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
            "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", str(AUDIO_RATE), "-ac", "2", "-t", f"{total_s:.3f}",
            "-movflags", "+faststart", str(out)]


def srt_time(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def build_srt(events: Sequence[Mapping[str, Any]]) -> str:
    blocks = []
    for index, ev in enumerate(events, start=1):
        label = f"{ev['speaker']}: " if ev["role"] == "dialogue" else ""
        blocks.append(f"{index}\n{srt_time(ev['start_s'])} --> {srt_time(ev['end_s'])}\n{label}{ev['text']}\n")
    return "\n".join(blocks)


# ---------------------------------------------------------------- stage: assemble

def assemble_input_shas(ctx: Ctx) -> list[list[str]]:
    shas = []
    for sub, pattern in (("motion", "*.mp4"), ("panels", "*.png")):
        folder = ctx.path(sub)
        if folder.is_dir():
            shas += [[f"{sub}/{p.name}", sha256_file(p)] for p in sorted(folder.glob(pattern))]
    return shas


def impl_assemble(ctx: Ctx) -> tuple[list[Path], dict[str, Any]]:
    if ctx.out is None:
        raise ComicError("OUT_REQUIRED", "--out is required for assemble")
    ffmpeg, ffprobe = resolve_bins(ctx)
    plan, vo_data = load_plan(ctx), load_vo(ctx)
    cfg = ctx.config
    w, h = (int(v) for v in cfg["output_size"])
    fps, xfade = int(cfg["fps"]), float(vo_data["xfade_s"])
    asm = ctx.path("assemble")
    asm.mkdir(parents=True, exist_ok=True)
    seg_paths: list[Path] = []
    durs: list[float] = []
    warnings: list[str] = []
    last_hold: Path | None = None
    for pseg, vseg in zip(plan["segments"], vo_data["segments"]):
        key, dur = pseg["key"], float(vseg["dur_s"])
        total_frames = int(round(dur * fps))
        out = asm / f"seg_{key}.mp4"
        spec: dict[str, Any] = {"size": [w, h], "fps": fps, "total_frames": total_frames, "out": out,
                                "interp": cfg.get("interp", "blend"), "zoom_end": cfg.get("zoom_end", 1.12)}
        pre: list[list[str]] = []
        if pseg["kind"] == "panel":
            clip, still = ctx.path("motion", f"{key}.mp4"), ctx.path("panels", f"{key}.png")
            if clip.is_file():
                clip_dur = probe_duration(ffprobe, clip)
                clip_frames = int(round(clip_dur * fps))
                if clip_frames > total_frames:
                    warnings.append(f"{key}: motion clip {clip_dur:.2f}s longer than panel {dur:.2f}s (trimmed)")
                    clip_frames = total_frames
                hold = asm / f"hold_{key}.png"
                pre.append(build_hold_extract_cmd(ffmpeg, clip, hold))   # also feeds the CTA card's darkened still
                spec.update(mode="clip", clip=clip, clip_frames=clip_frames, image=hold)
                last_hold = hold
            elif ctx.still_fallback and still.is_file():
                spec.update(mode="still", image=still)
                last_hold = still
            else:
                raise ComicError("ASSEMBLE_INPUT_MISSING", f"{key}: no motion clip {clip.name}" +
                                 (" and no panel image" if ctx.still_fallback else " (use --still-fallback for a CPU preview)"))
        else:
            image = ctx.title_card_image if pseg["kind"] == "title" else ctx.cta_card_image
            if image is not None:
                spec.update(mode="still", image=image)
            elif pseg["kind"] == "cta" and last_hold is not None:
                spec.update(mode="still", image=last_hold, darken=True)
            else:
                spec.update(mode="color", text=pseg.get("line"), font_file=cfg.get("font_file"))
        sidecar = out.with_suffix(".json")
        last_hold_sha = _file_sha_or_none(spec["image"]) if pseg["kind"] == "cta" and spec.get("mode") == "still" else None
        cmd = build_segment_cmd(ffmpeg, spec)
        item_hash = json_sha({"cmd": cmd, "pre": pre, "clip": _file_sha_or_none(spec.get("clip")),
                              "still": _file_sha_or_none(spec["image"]) if spec["mode"] == "still" and pseg["kind"] != "cta" else None,
                              "cta_src": last_hold_sha if pseg["kind"] == "cta" else None})
        if not (ctx.resume and not ctx.force and _item_valid(sidecar, out, item_hash)):
            for extra in pre:
                run_cmd(extra, what=f"hold {key}")
            run_cmd(cmd, what=f"segment {key}")
            write_json(sidecar, {"item_hash": item_hash, "sha256": sha256_file(out), "mode": spec["mode"]})
        seg_paths.append(out)
        durs.append(dur)
    video = asm / "video.mp4"
    run_cmd(build_join_cmd(ffmpeg, seg_paths, durs, xfade, fps, video), what="join")
    total = float(vo_data["total_s"])
    events = vo_events(vo_data)
    music = ctx.path("music", "bed.wav") if ctx.music_bed else None
    if music is not None and not music.is_file():
        raise ComicError("MUSIC_MISSING", "run --stage music (needs --allow-gpu) before assembling with --music-bed")
    mix_wav = asm / "mix.wav"
    run_cmd(build_audio_cmd(ffmpeg, [(ctx.work / ev["wav"], ev["start_s"]) for ev in events], total, mix_wav,
                            music=music, mix=cfg.get("music_mix")), what="audio mix")
    ctx.out.mkdir(parents=True, exist_ok=True)
    final = ctx.out / "pilot.mp4"
    run_cmd(build_mux_cmd(ffmpeg, video, mix_wav, total, final), what="mux")
    srt = ctx.out / "pilot.srt"
    srt.write_text(build_srt(events), encoding="utf-8")
    report = check_episode(final, cfg, total, ffmpeg=ffmpeg, ffprobe=ffprobe)
    write_json(ctx.out / "report.json", {"final": str(final), "sha256": sha256_file(final), "check": report,
                                         "total_s": total, "warnings": warnings, "music_bed": bool(music),
                                         "timings": ctx.timings})
    if not report["ok"]:
        raise ComicError("CHECK_FAILED", ",".join(report["reasons"]))
    return [video, mix_wav, final, srt], {"final": str(final), "check": report, "warnings": warnings}


# ---------------------------------------------------------------- check

def measure_loudness(ffmpeg: str, path: Path) -> tuple[float | None, float | None]:
    done = subprocess.run([ffmpeg, "-nostats", "-i", str(path), "-vn", "-af", "ebur128=peak=true", "-f", "null", "-"],
                          capture_output=True, text=True)
    text = done.stderr or ""
    summary = text[text.rfind("Summary:"):] if "Summary:" in text else text
    lufs = re.findall(r"\bI:\s+(-?[\d.]+)\s+LUFS", summary)
    peak = re.findall(r"\bPeak:\s+(-?[\d.]+)\s+dBFS", summary)
    return (float(lufs[-1]) if lufs else None, float(peak[-1]) if peak else None)


def check_episode(path: Path, cfg: Mapping[str, Any], expected_s: float | None = None, *, ffmpeg: str | None = None,
                  ffprobe: str | None = None, measure: bool = True) -> dict[str, Any]:
    """Verify the output streams: H.264 WxH @ fps yuv420p, AAC 48 kHz stereo, duration, and loudness (reported)."""
    path = Path(path)
    if not path.is_file():
        return {"ok": False, "path": str(path), "reasons": ["OUTPUT_MISSING"]}
    from tools import build_rotating_reel as reel
    ff, fp = reel.resolve_bins(ffmpeg, ffprobe)
    streams = reel.probe_streams(fp, path)
    video, audio, duration = streams["video"], streams["audio"], streams["duration"]
    w, h = (int(v) for v in cfg["output_size"])
    fps = int(cfg["fps"])
    reasons: list[str] = []
    if not video:
        reasons.append("VIDEO_STREAM_MISSING")
    else:
        if (int(video.get("width") or 0), int(video.get("height") or 0)) != (w, h):
            reasons.append(f"RESOLUTION:{video.get('width')}x{video.get('height')}")
        if str(video.get("codec_name", "")).lower() != "h264":
            reasons.append(f"VIDEO_CODEC:{video.get('codec_name')}")
        if str(video.get("r_frame_rate")) not in (f"{fps}/1", str(fps)):
            reasons.append(f"FRAME_RATE:{video.get('r_frame_rate')}")
        if str(video.get("pix_fmt", "")) != "yuv420p":
            reasons.append(f"PIX_FMT:{video.get('pix_fmt')}")
    if not audio:
        reasons.append("AUDIO_STREAM_MISSING")
    else:
        if str(audio.get("codec_name", "")).lower() != "aac":
            reasons.append(f"AUDIO_CODEC:{audio.get('codec_name')}")
        if int(float(audio.get("sample_rate") or 0)) != AUDIO_RATE:
            reasons.append(f"AUDIO_RATE:{audio.get('sample_rate')}")
        if int(audio.get("channels") or 0) != 2:
            reasons.append(f"AUDIO_CHANNELS:{audio.get('channels')}")
    if expected_s is not None and abs(duration - expected_s) > 0.5:
        reasons.append(f"DURATION:{duration:.2f}!={expected_s:.2f}")
    lufs = peak = None
    loud_ok = None
    if measure and audio:
        lufs, peak = measure_loudness(ff, path)
        loud_ok = lufs is not None and peak is not None and abs(lufs - LOUDNESS_TARGET) <= 1.5 and peak <= TRUEPEAK_LIMIT
    return {"ok": not reasons, "path": str(path), "duration": duration, "reasons": reasons,
            "width": (video or {}).get("width"), "height": (video or {}).get("height"),
            "video_codec": (video or {}).get("codec_name"), "audio_codec": (audio or {}).get("codec_name"),
            "audio_rate": (audio or {}).get("sample_rate"), "audio_channels": (audio or {}).get("channels"),
            "loudness_lufs": lufs, "true_peak_dbtp": peak, "loudness_ok": loud_ok}


# ---------------------------------------------------------------- runner

IMPLS: dict[str, Callable[[Ctx], tuple[list[Path], dict[str, Any]]]] = {
    "validate": impl_validate, "plan": impl_plan, "panels": impl_panels, "motion": impl_motion,
    "vo": impl_vo, "music": impl_music, "assemble": impl_assemble,
}


def run_stage(ctx: Ctx, stage: str) -> dict[str, Any]:
    input_hash = stage_input_hash(ctx, stage)
    if ctx.resume and not ctx.force:
        data = read_valid(ctx, stage, input_hash)
        if data is not None:
            ctx.digests[stage] = data["output_digest"]
            return {"stage": stage, "status": "skipped_valid", "output_digest": data["output_digest"],
                    "outputs": len(data["outputs"]), "details": data.get("details", {})}
    started = time.perf_counter()
    try:
        paths, details = IMPLS[stage](ctx)
    except BaseException as exc:
        write_manifest(ctx, stage, input_hash, "failed", [], {}, time.perf_counter() - started, error=str(exc)[:1500])
        raise
    wall = time.perf_counter() - started
    ctx.timings[stage] = round(wall, 3)
    data = write_manifest(ctx, stage, input_hash, "complete", describe_outputs(ctx, paths), details, wall)
    ctx.digests[stage] = data["output_digest"]
    return {"stage": stage, "status": "complete", "output_digest": data["output_digest"], "outputs": len(data["outputs"]),
            "wall_s": data["wall_s"], "details": details}


def stages_for(stage: str, music_bed: bool) -> list[str]:
    if stage == "all":
        return [s for s in STAGES if s != "music" or music_bed]
    return [stage]


def manifest_status(ctx: Ctx, stage: str) -> str:
    path = manifest_file(ctx, stage)
    if not path.is_file():
        return "missing"
    try:
        return str(read_json(path).get("status"))
    except (OSError, json.JSONDecodeError):
        return "unreadable"


def dry_run_summary(ctx: Ctx, stage: str) -> dict[str, Any]:
    """Prints the plan only: validation, per-segment plan and per-stage intent. Writes nothing."""
    report, normalized = compute_validate(ctx, advisory=True)
    summary: dict[str, Any] = {"dry_run": True, "advisory_plan": not report["ok"], "stage": stage, "script": str(ctx.script),
                               "validation": {"ok": report["ok"], "errors": report["errors"], "warnings": report["warnings"]}}
    plan: dict[str, Any] | None = None
    if normalized is not None:
        try:
            plan = compute_plan(ctx, normalized)
        except ComicError as exc:
            summary["plan_error"] = str(exc)
    if plan is not None:
        summary["totals"] = plan["totals"]
        summary["output"] = plan["output"]
        summary["segments"] = [{
            "key": s["key"], "kind": s["kind"], "hero": s.get("hero"), "frames": s.get("frames"),
            "scenery_only": s.get("scenery_only"), "characters": s.get("characters"),
            "identity_refs": [r["slug"] + ":" + r["requirement"] for r in s.get("identity_refs", [])],
            "writer_duration_s": s.get("writer_duration_s"), "est_vo_s": s["est_vo_s"], "est_duration_s": s["est_duration_s"],
            "est_start_s": s["est_start_s"]} for s in plan["segments"]]
    intents = []
    for name in stages_for(stage, ctx.music_bed):
        gated = name in gpu.GPU_STAGES
        intents.append({"stage": name, "manifest": manifest_status(ctx, name),
                        "gpu_gate": ("refused: pass --allow-gpu and clear assert_gpu_clear()" if not ctx.allow_gpu else "assert_gpu_clear() at run time")
                        if gated else "cpu"})
    summary["stages"] = intents
    return summary


def exit_code_for(exc: Exception) -> int:
    code = getattr(exc, "code", "")
    if code in ("SCRIPT_INVALID",):
        return EXIT_INVALID
    if code in ("GPU_NOT_ALLOWED", "GPU_NOT_CLEAR"):
        return EXIT_GPU
    return EXIT_FAILED


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--script", help="Writer's script.json (object with panels, title_card, cta_card)")
    p.add_argument("--work", help="work dir (stage manifests + intermediates)")
    p.add_argument("--out", help="output dir (pilot.mp4, pilot.srt, report.json); a path ending .mp4 uses its folder")
    p.add_argument("--stage", choices=CHOICES, default="all")
    p.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True,
                   help="skip stages whose manifest, input hash and output SHAs are still valid (default on)")
    p.add_argument("--force", action="store_true", help="rerun stages even when valid")
    p.add_argument("--allow-gpu", action="store_true", help="REQUIRED for panels/motion/music; assert_gpu_clear() must also pass")
    p.add_argument("--panel-backend", "--panel-model", dest="panel_backend", default=None,
                   help="panel backend name from config panel_backends (no default model)")
    p.add_argument("--motion-backend", default=None)
    p.add_argument("--music-backend", default=None)
    p.add_argument("--music-bed", action="store_true", help="include the music bed (off until Social approves it)")
    p.add_argument("--dry-run", action="store_true", help="print the plan only; write nothing")
    p.add_argument("--config", default=None, help="JSON overriding defaults (backends, registry, style, windows)")
    p.add_argument("--refs", default=None, help="identity refs dir: <name>_full.png / <name>_face.png")
    p.add_argument("--pronunciation", default=None, help="JSON written->say list merged with the script's own list")
    p.add_argument("--voices", default=None, help="voices.json: speaker -> voice id | {voice, speed}")
    p.add_argument("--voice", default=vo.DEFAULT_VOICE)
    p.add_argument("--speed", type=float, default=vo.DEFAULT_SPEED)
    p.add_argument("--model-dir", default=None)
    p.add_argument("--title-card-image", default=None)
    p.add_argument("--cta-card-image", default=None)
    p.add_argument("--still-fallback", action="store_true", help="assemble from panel PNGs when motion clips are missing (CPU preview)")
    p.add_argument("--ffmpeg", default=None)
    p.add_argument("--ffprobe", default=None)
    p.add_argument("--check", metavar="MP4", help="verify an existing output's streams and exit")
    return p


def main(argv: Sequence[str] | None = None, *, gate: gpu.GpuGate | None = None,
         backends: Mapping[str, gpu.Backend] | None = None, synth_factory: Any = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(Path(args.config) if args.config else None)
        if args.check:
            report = check_episode(Path(args.check), cfg, None, ffmpeg=args.ffmpeg, ffprobe=args.ffprobe)
            print(json.dumps(report, indent=2))
            return EXIT_OK if report["ok"] else EXIT_FAILED
        if not args.script:
            raise ComicError("ARGS", "--script is required")
        if not args.dry_run and not args.work:
            raise ComicError("ARGS", "--work is required (except with --dry-run)")
        out = Path(args.out) if args.out else None
        if out is not None and out.suffix.lower() == ".mp4":
            out = out.parent
        ctx = Ctx(script=Path(args.script), work=Path(args.work or "."), out=out, config=cfg,
                  refs=Path(args.refs) if args.refs else None, pronunciation=Path(args.pronunciation) if args.pronunciation else None,
                  voices=Path(args.voices) if args.voices else None, allow_gpu=args.allow_gpu, resume=args.resume,
                  force=args.force, dry_run=args.dry_run, panel_backend=args.panel_backend, motion_backend=args.motion_backend,
                  music_backend=args.music_backend, music_bed=args.music_bed, still_fallback=args.still_fallback,
                  ffmpeg=args.ffmpeg, ffprobe=args.ffprobe, model_dir=args.model_dir, voice=args.voice, speed=args.speed,
                  title_card_image=Path(args.title_card_image) if args.title_card_image else None,
                  cta_card_image=Path(args.cta_card_image) if args.cta_card_image else None,
                  gate=gate, backends=backends, synth_factory=synth_factory)
        if args.dry_run:
            print(json.dumps(dry_run_summary(ctx, args.stage), indent=2))
            return EXIT_OK
        results = []
        for stage in stages_for(args.stage, args.music_bed):
            results.append(run_stage(ctx, stage))
            ctx.log(f"[{stage}] {results[-1]['status']}")
        print(json.dumps({"stages": results}, indent=2, default=str))
        return EXIT_OK
    except (ComicError, vo.VoError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exit_code_for(exc)


if __name__ == "__main__":
    sys.exit(main())
