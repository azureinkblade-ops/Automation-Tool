#!/usr/bin/env python3
"""Opt-in Kokoro-82M CPU voiceover for tools/build_rotating_reel.py.

Nothing here runs unless `--vo-kokoro` is passed. `kokoro_onnx` (and numpy) are
imported lazily inside the synthesis path, so importing this module never needs them.

Contract: ComfyUI-Launch/video-rnd-20261203/KOKORO_VO_SPEC.md (v1 + v2 fixes + v2 polish).
- Pre-TTS pronunciation lexicon (qi, Jarek, Liang, Kael, Azure Inkblade).
- Canonical on-screen titles come from build_rotating_reel.NOVEL_NAMES.
- Two beats per novel (beat 1 over card + Wan clip, beat 2 over still + comic page).
- Sequential non-overlapping cursor: start = max(target, prev_end + 0.25), slice
  assignment (never additive), SEGMENT_OVERFLOW when a segment passes its block end.
- Outro right-aligned: start = dur - outro_dur - 0.35; TAIL_CLIP if it would end past
  dur - 0.35 (i.e. the tail pad would drop below 0.35s) or dur - 0.15.
- Fail closed with VO_UNAVAILABLE:<reason> when the dependency, model files or script
  are missing/invalid.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import wave
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

VO_SAMPLE_RATE = 24000
MIN_GAP = 0.25
TAIL_PAD = 0.35
TAIL_HARD_LIMIT = 0.15
INTRO_START = 0.20
INTRO_MAX_SECONDS = 2.5
NOVEL_START_PAD = 0.20
BLOCK_END_PAD = 0.30
BEAT2_MIN_AFTER_BEAT1 = 0.90
DEFAULT_VOICE = "am_michael"
DEFAULT_SPEED = 1.02
# v2 prototype per-segment speeds (the signed-off pacing); used when --vo-speed is not given (None).
# An explicit --vo-speed, even 1.02, applies to every segment instead.
V2_SEGMENT_SPEEDS = {"intro": 1.08, "beat1": 1.04, "beat2": 1.04, "outro": 1.05}
MODEL_FILE = "kokoro-v1.0.onnx"
VOICES_FILE = "voices-v1.0.bin"
DEFAULT_MODEL_DIRS = (
    Path(r"C:\Users\David\ComfyUI-Launch\models\kokoro-v1.0"),
    Path(r"C:\Users\David\ComfyUI-Launch\video-rnd-20261203\reel-vo-20261213\models"),
)
VO_AUDIO_FILTER = "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo"
SCRIPT_KEYS = ("intro", "EN", "HP", "HA", "SF", "outro")

PRONUNCIATION_LEXICON: tuple[tuple[str, str], ...] = (
    (r"\bAzure\s+Inkblade\b", "Azure, Ink-blade"),
    (r"\bqi\b", "chee"),
    (r"\bJarek\b", "Jair-ek"),
    (r"\bLiang\b", "Lee-ahng"),
    (r"\bKael\b", "Kale"),
)
# Reel-promo-only overrides, applied on top of the shared base lexicon ONLY by the rotating reel VO path
# (apply_promo_lexicon). "sect" is canon vocabulary in Eternal Nexus, so this must never go into
# PRONUNCIATION_LEXICON / apply_lexicon, which other tools (e.g. the comic builder) may reuse.
# Whole-word and case-aware. Plural first so "sects" is not left as "clans" via the singular rule.
PROMO_LEXICON_OVERRIDES: tuple[tuple[str, str], ...] = (
    (r"\bsects\b", "clans"),
    (r"\bsect\b", "clan"),
)

INTRO_TEXT = "Azure Inkblade. Four new chapters."
OUTRO_TEXT = "Read the next chapter on Patreon and Royal Road. Link in bio."
NOVEL_BEATS: dict[str, tuple[str, str]] = {
    "EN": (
        "A virtual cultivation realm where every patch rewrites the rules of survival.",
        "Kael Veyra steps back into the nexus, where one wrong move costs everything.",
    ),
    "HP": (
        "Beneath a copper sky, Liang fights to master the ancient valley path.",
        "Every breakthrough demands a higher price along the Hundredfold Path.",
    ),
    "HA": (
        "In a modern world of fading qi, Kai uncovers power hidden in plain sight.",
        "As the system awakens, the old hidden clans start to notice.",
    ),
    "SF": (
        "Beyond the black-flame doors, Jarek forges his destiny in fire and ruin.",
        "Past the threshold, just the tempered survive.",
    ),
}

Synth = Callable[[str, float], Any]  # (spoken_text, speed) -> 1-D float samples at VO_SAMPLE_RATE


class VoError(Exception):
    """Fail-closed voiceover error. Message starts with a stable code."""


class VoUnavailable(VoError):
    pass


def apply_lexicon(text: str) -> str:
    """Shared base pronunciation lexicon. Leaves canon words such as "sect"/"sects" unchanged."""
    for pattern, repl in PRONUNCIATION_LEXICON:
        if pattern == r"\bqi\b":
            text = re.sub(pattern, lambda m: repl.capitalize() if m.group(0)[0].isupper() else repl,
                          text, flags=re.IGNORECASE)
        else:
            text = re.sub(pattern, repl, text)
    return text


def _match_case(source: str, repl: str) -> str:
    if source.isupper() and len(source) > 1:
        return repl.upper()
    if source[:1].isupper():
        return repl[:1].upper() + repl[1:]
    return repl


def apply_promo_lexicon(text: str) -> str:
    """Rotating-reel VO lexicon: the shared base lexicon plus PROMO_LEXICON_OVERRIDES (sects->clans, sect->clan)."""
    text = apply_lexicon(text)
    for pattern, repl in PROMO_LEXICON_OVERRIDES:
        text = re.sub(pattern, lambda m, repl=repl: _match_case(m.group(0), repl), text, flags=re.IGNORECASE)
    return text


def load_script_override(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    path = Path(path)
    if not path.is_file():
        raise VoUnavailable(f"VO_UNAVAILABLE:script_missing:{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VoUnavailable(f"VO_UNAVAILABLE:script_unreadable:{path}:{exc}") from exc
    if not isinstance(data, dict):
        raise VoUnavailable(f"VO_UNAVAILABLE:script_invalid:not_an_object:{path}")
    unknown = sorted(set(data) - set(SCRIPT_KEYS))
    if unknown:
        raise VoUnavailable(f"VO_UNAVAILABLE:script_invalid:unknown_keys={','.join(unknown)}")
    for key, value in data.items():
        ok = isinstance(value, str) or (
            key in NOVEL_BEATS and isinstance(value, dict)
            and set(value) <= {"beat1", "beat2"} and all(isinstance(v, str) for v in value.values())
        )
        if not ok:
            raise VoUnavailable(f"VO_UNAVAILABLE:script_invalid:{key}")
    return data


def build_vo_script(order: Sequence[str], chapters: Mapping[str, Any], titles: Mapping[str, str],
                    override: Mapping[str, Any] | None = None, brand: str = "Azure Inkblade") -> list[dict[str, Any]]:
    """Ordered segments: intro, (beat1, beat2) per novel in rotated order, outro. Titles = card titles."""
    override = dict(override or {})
    intro = override.get("intro") or (INTRO_TEXT if brand == "Azure Inkblade" else f"{brand}. Four new chapters.")
    segments: list[dict[str, Any]] = [{"label": "intro", "kind": "intro", "novel": None, "text": str(intro)}]
    for novel in order:
        beat1, beat2 = NOVEL_BEATS.get(novel, ("", ""))
        ov = override.get(novel)
        single = None
        if isinstance(ov, str):
            single = ov
        elif isinstance(ov, dict):
            beat1 = ov.get("beat1", beat1)
            beat2 = ov.get("beat2", beat2)
        if single is not None:
            segments.append({"label": f"{novel}_beat1", "kind": "beat1", "novel": novel, "text": single})
            continue
        title = titles.get(novel, novel)
        ch = chapters.get(novel)
        ch_str = f"Chapter {ch}." if ch not in (None, "") else "New chapter out now."
        segments.append({"label": f"{novel}_beat1", "kind": "beat1", "novel": novel,
                         "text": " ".join(p for p in (f"{title}.", ch_str, beat1) if p)})
        if beat2:
            segments.append({"label": f"{novel}_beat2", "kind": "beat2", "novel": novel, "text": beat2})
    segments.append({"label": "outro", "kind": "outro", "novel": None, "text": str(override.get("outro") or OUTRO_TEXT)})
    return segments


def shot_offsets(durs: Sequence[float], xfade: float) -> list[float]:
    """Output-timeline start of each shot in stitch_shots' xfade chain (shot 0 starts at 0)."""
    offsets = [0.0]
    for index in range(1, len(durs)):
        offsets.append(offsets[-1] + float(durs[index - 1]) - float(xfade))
    return offsets


def planned_duration(durs: Sequence[float], xfade: float) -> float:
    return sum(float(d) for d in durs) - float(xfade) * (len(durs) - 1)


def plan_timeline(segments: Sequence[Mapping[str, Any]], offsets: Sequence[float], duration: float,
                  novel_count: int, xfade: float = 0.5) -> list[dict[str, Any]]:
    """Place synthesized segments on a sequential cursor. Each segment needs `dur_s`.

    Layout: shot 0 intro card; novel k uses shots 1+4k (card), 2+4k (wan), 3+4k (still), 4+4k (tiktok);
    final shot is the end card.
    """
    if len(offsets) != 2 + 4 * novel_count:
        raise VoError(f"VO_LAYOUT:shots={len(offsets)}:expected={2 + 4 * novel_count}")
    placed: list[dict[str, Any]] = []
    prev_end = 0.0

    def cursor(target: float) -> float:
        return max(target, prev_end + MIN_GAP) if placed else target

    def put(seg: Mapping[str, Any], start: float, max_end: float | None) -> None:
        nonlocal prev_end
        dur = float(seg["dur_s"])
        end = start + dur
        label = seg["label"]
        if placed and start < prev_end + MIN_GAP - 1e-6:
            raise VoError(f"VO_OVERLAP:{label}:start={start:.3f}s<prev_end+{MIN_GAP}={prev_end + MIN_GAP:.3f}s")
        if max_end is not None and end > max_end + 1e-9:
            raise VoError(f"SEGMENT_OVERFLOW:{label}:end={end:.2f}s>max_end={max_end:.2f}s")
        if seg["kind"] == "outro":
            if end > duration - TAIL_PAD + 1e-6:
                raise VoError(f"TAIL_CLIP:{label}:end={end:.3f}s>dur-{TAIL_PAD}={duration - TAIL_PAD:.3f}s")
        elif end > duration - TAIL_HARD_LIMIT:
            raise VoError(f"TAIL_CLIP:{label}:end={end:.3f}s>dur-{TAIL_HARD_LIMIT}={duration - TAIL_HARD_LIMIT:.3f}s")
        placed.append({**{k: seg[k] for k in ("label", "kind", "novel", "text", "spoken") if k in seg},
                       **({"speed": seg["speed"]} if "speed" in seg else {}),
                       "start_s": round(start, 3), "end_s": round(end, 3), "dur_s": round(dur, 3),
                       "gap_before_s": round(start - prev_end, 3) if placed else None})
        prev_end = end

    by_novel: dict[str, dict[str, Mapping[str, Any]]] = {}
    intro = outro = None
    order: list[str] = []
    for seg in segments:
        if seg["kind"] == "intro":
            intro = seg
        elif seg["kind"] == "outro":
            outro = seg
        else:
            by_novel.setdefault(seg["novel"], {})[seg["kind"]] = seg
            if seg["novel"] not in order:
                order.append(seg["novel"])
    if intro is None or outro is None:
        raise VoError("VO_SCRIPT:intro_or_outro_missing")
    if len(order) != novel_count:
        raise VoError(f"VO_SCRIPT:novels={len(order)}:expected={novel_count}")

    if float(intro["dur_s"]) > INTRO_MAX_SECONDS:
        raise VoError(f"INTRO_TOO_LONG:{float(intro['dur_s']):.2f}s>{INTRO_MAX_SECONDS}s")
    # The intro card ends at offsets[1] + xfade; allow the short intro to run 0.2s past it (v2: max_end 2.70).
    put(intro, INTRO_START, offsets[1] + float(xfade) + 0.20)

    for k, novel in enumerate(order):
        beats = by_novel[novel]
        b_start = offsets[1 + 4 * k]
        if k < novel_count - 1:
            b_end = offsets[1 + 4 * (k + 1)] - BLOCK_END_PAD
        else:
            b_end = offsets[-1] - BLOCK_END_PAD + 0.05
        b1 = beats.get("beat1")
        if b1 is not None:
            put(b1, cursor(b_start + NOVEL_START_PAD), b_end)
        b2 = beats.get("beat2")
        if b2 is not None:
            still_start = offsets[3 + 4 * k]
            target = max(still_start, prev_end + BEAT2_MIN_AFTER_BEAT1)
            if target + float(b2["dur_s"]) > b_end:
                target = b_end - float(b2["dur_s"])
            put(b2, cursor(target), b_end)

    out_dur = float(outro["dur_s"])
    put(outro, cursor(duration - out_dur - TAIL_PAD), None)
    return placed


def assemble_timeline(placed: Sequence[Mapping[str, Any]], samples: Mapping[str, Any], duration: float,
                      sr: int = VO_SAMPLE_RATE):
    import numpy as np  # lazy
    timeline = np.zeros(int(np.ceil(duration * sr)), dtype=np.float32)
    for seg in placed:
        data = np.asarray(samples[seg["label"]], dtype=np.float32).reshape(-1)
        idx = int(round(seg["start_s"] * sr))
        end_idx = min(idx + len(data), len(timeline))
        timeline[idx:end_idx] = data[: end_idx - idx]  # slice assignment, never additive
    peak = float(np.max(np.abs(timeline))) if len(timeline) else 0.0
    if peak > 0.95:
        timeline = timeline * (0.95 / peak)
    return timeline


def write_wav(path: Path, samples: Any, sr: int = VO_SAMPLE_RATE) -> None:
    import numpy as np  # lazy
    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sr)
        handle.writeframes(pcm.tobytes())


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_model_dir(model_dir: Path | str | None) -> Path:
    candidates: list[Path] = []
    if model_dir:
        candidates.append(Path(model_dir))
    elif os.environ.get("KOKORO_MODEL_DIR"):
        candidates.append(Path(os.environ["KOKORO_MODEL_DIR"]))
    else:
        candidates.extend(DEFAULT_MODEL_DIRS)
    for cand in candidates:
        if (cand / MODEL_FILE).is_file() and (cand / VOICES_FILE).is_file():
            return cand
    raise VoUnavailable("VO_UNAVAILABLE:model_missing:" + "|".join(str(c) for c in candidates))


def load_kokoro_synth(model_dir: Path | str | None, voice: str = DEFAULT_VOICE) -> tuple[Synth, dict[str, Any]]:
    """Lazily import kokoro_onnx and build a CPU synthesizer. Raises VoUnavailable when missing."""
    folder = resolve_model_dir(model_dir)
    try:
        import numpy  # noqa: F401
        from kokoro_onnx import Kokoro  # lazy: only on the opt-in VO path
    except ImportError as exc:
        raise VoUnavailable(f"VO_UNAVAILABLE:dependency_missing:{getattr(exc, 'name', None) or exc}") from exc
    model = folder / MODEL_FILE
    try:
        kokoro = Kokoro(str(model), str(folder / VOICES_FILE))
    except Exception as exc:  # noqa: BLE001
        raise VoUnavailable(f"VO_UNAVAILABLE:model_load_failed:{type(exc).__name__}:{exc}") from exc

    # Validate the voice up front when the model exposes its voice list, so a typo fails with a stable code.
    # Only kokoro.get_voices() is trusted: Kokoro.voices is the raw npz archive, not a list of names.
    available: list[str] = []
    try:
        getter = getattr(kokoro, "get_voices", None)
        if callable(getter):
            available = [str(v) for v in getter()]
    except Exception:  # noqa: BLE001 - unknown voice list: fall back to catching create() errors
        available = []
    if available and voice not in available:
        raise VoUnavailable(f"VO_UNAVAILABLE:VOICE:{voice}")

    def synth(text: str, speed: float):
        try:
            samples, sr = kokoro.create(text, voice=voice, speed=speed, lang="en-us")
        except VoError:
            raise
        except Exception as exc:  # noqa: BLE001 - unknown voice: kokoro_onnx raises ValueError("Voice <id> not found ...")
            # Label VOICE only when a lookup-style error (KeyError/ValueError) names the requested voice id.
            # Any other failure, even one whose message mentions "voice", is a synthesis failure.
            if isinstance(exc, (KeyError, ValueError)) and voice and voice in str(exc):
                raise VoUnavailable(f"VO_UNAVAILABLE:VOICE:{voice}") from exc
            raise VoUnavailable(f"VO_UNAVAILABLE:synthesis_failed:{type(exc).__name__}:{exc}") from exc
        if int(sr) != VO_SAMPLE_RATE:
            raise VoError(f"VO_SAMPLE_RATE:{sr}")
        return samples

    return synth, {"model_dir": str(folder), "model_sha256": _sha256(model)}


def render_voiceover(wav_path: Path, *, durs: Sequence[float], xfade: float, order: Sequence[str],
                     chapters: Mapping[str, Any], titles: Mapping[str, str], brand: str = "Azure Inkblade",
                     voice: str = DEFAULT_VOICE, speed: float | None = None, model_dir: Path | str | None = None,
                     script: Path | None = None, strict: bool = True, synth: Synth | None = None) -> dict[str, Any]:
    """Synthesize + place the VO track and write `wav_path`. Returns VO metadata for reel-result.json."""
    t0 = time.perf_counter()
    override = load_script_override(script)
    segments = build_vo_script(order, chapters, titles, override, brand=brand)
    model_meta: dict[str, Any] = {"model_dir": None, "model_sha256": None}
    if synth is None:
        synth, model_meta = load_kokoro_synth(model_dir, voice)
    samples: dict[str, Any] = {}
    for seg in segments:
        seg["spoken"] = apply_promo_lexicon(seg["text"])
        # speed=None -> v2 per-segment pacing; any explicit speed (including 1.02) is uniform.
        seg_speed = float(V2_SEGMENT_SPEEDS.get(seg["kind"], DEFAULT_SPEED)) if speed is None else float(speed)
        seg["speed"] = seg_speed
        data = synth(seg["spoken"], seg_speed)
        samples[seg["label"]] = data
        seg["dur_s"] = len(data) / VO_SAMPLE_RATE
    offsets = shot_offsets(durs, xfade)
    duration = planned_duration(durs, xfade)
    placed = plan_timeline(segments, offsets, duration, len(order), xfade=xfade)
    timeline = assemble_timeline(placed, samples, duration)
    wav_path = Path(wav_path)
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    write_wav(wav_path, timeline)
    gaps = [p["gap_before_s"] for p in placed[1:] if p["gap_before_s"] is not None]
    return {
        "vo_mode": "kokoro_cpu",
        "vo_enabled": True,
        "vo_voice": voice,
        "vo_speed": speed,
        "vo_speed_mode": "per_segment_v2" if speed is None else "uniform",
        "vo_effective_speeds": {p["label"]: p.get("speed") for p in placed},
        "vo_strict": bool(strict),
        "vo_wav": str(wav_path),
        "vo_script": str(script) if script else None,
        "vo_model_dir": model_meta.get("model_dir"),
        "vo_model_sha256": model_meta.get("model_sha256"),
        "vo_speech_seconds": round(sum(p["dur_s"] for p in placed), 3),
        "vo_min_gap_s": round(min(gaps), 3) if gaps else None,
        "vo_tail_pad_s": round(duration - placed[-1]["end_s"], 3),
        "vo_segments": placed,
        "vo_wall_s": round(time.perf_counter() - t0, 2),
    }
