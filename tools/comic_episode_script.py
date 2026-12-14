#!/usr/bin/env python3
"""Comic episode script schema, lexicon, plan and duration math (pure; no GPU, no ffmpeg, no network).

Used by tools/build_comic_episode.py. Contract: ComfyUI-Launch/comic-pilot-20261213/COMIC_PILOT_SPEC.md (v0.1)
and Writer's script.json shape (top-level object: title_card, panels[], cta_card, total_s).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from tools import reel_kokoro_vo as vo

OUT_SIZE = (1920, 1080)
PANEL_GEN_SIZE = (1344, 768)
FPS = 24
WAN_FPS = 16
FRAMES_STD = 73
FRAMES_HERO = 121
XFADE_S = 0.3
VO_PAD_S = 2 * XFADE_S          # 0.3 s lead + 0.3 s tail so the VO never sits inside a crossfade
LINE_GAP_S = 0.35               # gap between consecutive spoken lines inside one panel
PANEL_MIN_S = 8.0               # spec: about 8-12 s per panel
PANEL_MAX_S = 12.0
CARD_MAX_S = 8.0
PANEL_COUNT_MIN, PANEL_COUNT_MAX = 12, 18
TOTAL_TARGET_S = (120.0, 180.0)
EST_WORDS_PER_S = 2.5           # Writer's timing model (150 wpm), +0.5 s per extra speaker
EST_EXTRA_SPEAKER_S = 0.5
MAX_NARRATION_SENTENCES = 2

PANEL_REQUIRED = ("panel", "shot", "characters", "action", "narration", "dialogue", "hero")

DEFAULT_CONFIG: dict[str, Any] = {
    "style_suffix": "comic book panel, bold ink linework, painterly cel shading, cinematic lighting, no text, no watermark",
    "negative_motion": "warping faces, extra limbs, text",
    "style_seed": 20261213,                 # fixed per-episode style seed (spec): every panel uses it
    "panel_size": list(PANEL_GEN_SIZE),
    "output_size": list(OUT_SIZE),
    "fps": FPS,
    "wan_fps": WAN_FPS,
    "xfade_s": XFADE_S,
    "panel_min_s": PANEL_MIN_S,
    "panel_max_s": PANEL_MAX_S,
    "panel_count_min": PANEL_COUNT_MIN,
    "panel_count_max": PANEL_COUNT_MAX,
    "interp": "blend",                      # Wan 16 fps -> 24 fps: fps | blend (framerate filter) | minterpolate
    "zoom_end": 1.12,                       # slow zoom on the hold frame
    # Identity registry: only structured "characters" names are looked up here, never prompt wording.
    "characters": {
        "Kael Veyra": {"identity": "required"},
        "Aren Valis": {"identity": "required"},
        "Nightshade Beast": {"identity": "optional"},
    },
    "voice_roles": ["Narrator", "NexusPod AI", "Shadow Anvil"],
    # Pluggable backends. No default model: monday's rerun picks it, then set default_*_backend in a config file.
    "default_panel_backend": None,
    "default_motion_backend": None,
    "default_music_backend": None,
    "panel_backends": {},
    "motion_backends": {},
    "music_backends": {},
    "music_prompt": "epic cinematic xianxia orchestral instrumental, guzheng and erhu melody, taiko drums, "
                    "sweeping strings, steady pulse, no vocals",
    "music_mix": {"gain_db": -16.0, "fade_in_s": 1.0, "fade_out_s": 1.8, "threshold": 0.03, "ratio": 3.0,
                  "attack_ms": 30.0, "release_ms": 400.0},
    "font_file": None,
    "no_gpu_windows": [["08:10", "09:00"], ["14:00", "14:30"], ["22:30", "24:00"]],
    "gpu_tasks": ["AzureInkbladeReleaseWorker", "AzureInkbladeDailyPack"],
}


class ComicError(Exception):
    """Fail-closed error. str(exc) is 'CODE:detail'."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}:{detail}" if detail else code)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def json_sha(obj: Any) -> str:
    return sha256_bytes(canonical_json(obj).encode("utf-8"))


def merge_config(user: Mapping[str, Any] | None) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    for key, value in (user or {}).items():
        if key not in cfg:
            raise ComicError("CONFIG_UNKNOWN_KEY", str(key))
        if isinstance(cfg[key], dict) and isinstance(value, dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    return cfg


def load_config(path: Path | None) -> dict[str, Any]:
    if path is None:
        return merge_config(None)
    try:
        return merge_config(json.loads(Path(path).read_text(encoding="utf-8-sig")))
    except (OSError, json.JSONDecodeError) as exc:
        raise ComicError("CONFIG_UNREADABLE", f"{path}:{exc}") from exc


def load_script(path: Path) -> dict[str, Any]:
    path = Path(path)
    if not path.is_file():
        raise ComicError("SCRIPT_MISSING", str(path))
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ComicError("SCRIPT_UNREADABLE", f"{path}:{exc}") from exc
    if isinstance(data, list):               # the spec's bare-list shape: panels only, no cards
        data = {"panels": data}
    if not isinstance(data, dict):
        raise ComicError("SCRIPT_SHAPE", "top level must be an object (or a bare panel list)")
    return data


# ---------------------------------------------------------------- lexicon

def comic_base_lexicon() -> tuple[tuple[str, str], ...]:
    """The shared reel lexicon WITHOUT any promo-only sect->clan style entry (sect is canon in Eternal Nexus)."""
    kept = []
    for pattern, repl in vo.PRONUNCIATION_LEXICON:
        if re.search(pattern, "sect sects Sect Sects", flags=re.IGNORECASE):
            continue
        kept.append((pattern, repl))
    return tuple(kept)


def normalize_pronunciation(raw: Any) -> list[tuple[str, str]]:
    """Accept {"written": "say"} or [{"written": .., "say": ..}] -> [(written, say)].

    List entries may use "word" as an alias for "written" (Writer's script shape). If an entry has both
    "written" and "word" and they differ, it is PRONUNCIATION_INVALID.
    """
    items: list[tuple[str, str]] = []
    if raw in (None, {}, []):
        return items
    if isinstance(raw, Mapping):
        pairs = list(raw.items())
    elif isinstance(raw, Sequence) and not isinstance(raw, str):
        pairs = []
        for entry in raw:
            if not isinstance(entry, Mapping) or "say" not in entry:
                raise ComicError("PRONUNCIATION_INVALID", f"entry={entry!r}")
            if "written" in entry and "word" in entry and entry["written"] != entry["word"]:
                raise ComicError("PRONUNCIATION_INVALID", f"written/word conflict: entry={entry!r}")
            written = entry["written"] if "written" in entry else entry.get("word")
            if not written:
                raise ComicError("PRONUNCIATION_INVALID", f"entry={entry!r}")
            pairs.append((written, entry["say"]))
    else:
        raise ComicError("PRONUNCIATION_INVALID", type(raw).__name__)
    for written, say in pairs:
        if not isinstance(written, str) or not isinstance(say, str) or not written.strip():
            raise ComicError("PRONUNCIATION_INVALID", f"{written!r}")
        items.append((written.strip(), say))
    return items


def load_pronunciation_file(path: Path | None) -> list[tuple[str, str]]:
    if path is None:
        return []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ComicError("PRONUNCIATION_UNREADABLE", f"{path}:{exc}") from exc
    return normalize_pronunciation(data.get("pronunciation", data) if isinstance(data, Mapping) and "pronunciation" in data else data)


def build_lexicon(script_entries: Sequence[tuple[str, str]] = ()) -> tuple[tuple[str, str], ...]:
    """Script entries first (longest written form first, literal match), then the base lexicon."""
    mine = []
    for written, say in sorted(script_entries, key=lambda e: -len(e[0])):
        mine.append((r"(?<![A-Za-z0-9])" + re.escape(written) + r"(?![A-Za-z0-9])", say))
    return tuple(mine) + comic_base_lexicon()


def apply_lexicon(text: str, lexicon: Sequence[tuple[str, str]]) -> str:
    for pattern, repl in lexicon:
        if pattern == r"\bqi\b":
            text = re.sub(pattern, lambda m: repl.capitalize() if m.group(0)[0].isupper() else repl,
                          text, flags=re.IGNORECASE)
        else:
            text = re.sub(pattern, lambda m, r=repl: r, text)
    return text


# ---------------------------------------------------------------- text helpers

def count_sentences(text: str) -> int:
    parts = re.split(r"(?<=[.!?])[\"')]*\s+", text.strip())
    return len([p for p in parts if re.search(r"[A-Za-z0-9]", p)])


def count_words(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9]+(?:['\-.][A-Za-z0-9]+)*", text))


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def normalize_speaker(raw: str, cfg: Mapping[str, Any]) -> tuple[str, str | None]:
    """'ArenValis (whisper)' -> ('Aren Valis', 'whisper'). Unknown names are kept as written."""
    qualifier = None
    match = re.search(r"\(([^)]*)\)", raw)
    if match:
        qualifier = match.group(1).strip() or None
    base = re.sub(r"\([^)]*\)", "", raw).strip()
    known = list((cfg.get("characters") or {}).keys()) + list(cfg.get("voice_roles") or [])
    compact = {re.sub(r"\s+", "", k).lower(): k for k in known}
    return compact.get(re.sub(r"\s+", "", base).lower(), base), qualifier


def panel_lines(panel: Mapping[str, Any], cfg: Mapping[str, Any], lexicon: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    narration = str(panel.get("narration") or "").strip()
    if narration:
        lines.append({"role": "narration", "speaker": "Narrator", "qualifier": None, "text": narration,
                      "spoken": apply_lexicon(narration, lexicon)})
    for item in panel.get("dialogue") or []:
        speaker, qualifier = normalize_speaker(str(item.get("speaker", "")), cfg)
        text = str(item.get("line", "")).strip()
        lines.append({"role": "dialogue", "speaker": speaker, "qualifier": qualifier, "raw_speaker": item.get("speaker"),
                      "text": text, "spoken": apply_lexicon(text, lexicon)})
    return lines


def estimate_vo_s(lines: Sequence[Mapping[str, Any]]) -> float:
    words = sum(count_words(str(l["text"])) for l in lines)
    speakers = {l["speaker"] for l in lines}
    return words / EST_WORDS_PER_S + EST_EXTRA_SPEAKER_S * max(len(speakers) - 1, 0)


# ---------------------------------------------------------------- duration math

def frame_ceil(seconds: float, fps: int = FPS) -> float:
    """Round up to a whole frame at fps (so xfade offsets and frame counts agree)."""
    return math.ceil(round(seconds * fps, 6)) / fps


def panel_duration(writer_s: float | None, vo_s: float, clip_s: float, cfg: Mapping[str, Any], *, label: str = "") -> float:
    """On-screen seconds = max(Writer's target (or the min), VO + 2*xfade pad, clip length), capped at panel_max.

    A VO that cannot fit under panel_max is an error (never truncate speech).
    """
    pad = 2 * float(cfg.get("xfade_s", XFADE_S))
    lo, hi = float(cfg.get("panel_min_s", PANEL_MIN_S)), float(cfg.get("panel_max_s", PANEL_MAX_S))
    base = float(writer_s) if writer_s else lo
    need = vo_s + pad
    if need > hi + 1e-9:
        raise ComicError("PANEL_VO_TOO_LONG", f"{label} vo+pad={need:.2f}s>max={hi:.2f}s")
    dur = max(base, need, clip_s, lo)
    return min(frame_ceil(dur, int(cfg.get("fps", FPS))), hi) if dur <= hi else frame_ceil(hi, int(cfg.get("fps", FPS)))


def card_duration(writer_s: float | None, vo_s: float, cfg: Mapping[str, Any], *, label: str = "") -> float:
    pad = 2 * float(cfg.get("xfade_s", XFADE_S))
    dur = frame_ceil(max(float(writer_s or 0.0), vo_s + pad), int(cfg.get("fps", FPS)))
    if dur > CARD_MAX_S + 1e-9:
        raise ComicError("CARD_TOO_LONG", f"{label} {dur:.2f}s>{CARD_MAX_S}s")
    return dur


def layout(durations: Sequence[float], xfade: float) -> tuple[list[float], float]:
    """Output-timeline start of each segment in an xfade chain, and the total length."""
    starts = [0.0]
    for index in range(1, len(durations)):
        starts.append(starts[-1] + float(durations[index - 1]) - xfade)
    total = sum(float(d) for d in durations) - xfade * max(len(durations) - 1, 0)
    return [round(s, 6) for s in starts], round(total, 6)


def place_lines(lines_dur: Sequence[float]) -> tuple[list[float], float]:
    """Relative start of each spoken line inside a segment (sequential, LINE_GAP_S apart) and the VO length."""
    starts: list[float] = []
    cursor = 0.0
    for index, dur in enumerate(lines_dur):
        if index:
            cursor += LINE_GAP_S
        starts.append(round(cursor, 6))
        cursor += float(dur)
    return starts, round(cursor, 6)


# ---------------------------------------------------------------- validation

def _issue(code: str, panel: Any = None, detail: str = "") -> dict[str, Any]:
    return {"code": code, "panel": panel, "detail": detail}


def _non_ascii(text: str) -> bool:
    return any(ord(ch) > 127 for ch in text)


def validate_script(data: Mapping[str, Any], cfg: Mapping[str, Any], *,
                    script_pronunciation: Sequence[tuple[str, str]] = ()) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    err = lambda *a: errors.append(_issue(*a))   # noqa: E731
    warn = lambda *a: warnings.append(_issue(*a))  # noqa: E731
    registry = cfg.get("characters") or {}
    known_speakers = {re.sub(r"\s+", "", k).lower() for k in list(registry) + list(cfg.get("voice_roles") or [])}
    panels = data.get("panels")
    if not isinstance(panels, list) or not panels:
        err("PANELS_MISSING", None, "panels must be a non-empty list")
        panels = []
    lo, hi = int(cfg.get("panel_count_min", PANEL_COUNT_MIN)), int(cfg.get("panel_count_max", PANEL_COUNT_MAX))
    if panels and not (lo <= len(panels) <= hi):
        err("PANEL_COUNT", None, f"{len(panels)} not in {lo}-{hi}")
    pmin, pmax = float(cfg.get("panel_min_s", PANEL_MIN_S)), float(cfg.get("panel_max_s", PANEL_MAX_S))
    expected_start = None
    total_panels_s = 0.0
    for index, panel in enumerate(panels, start=1):
        if not isinstance(panel, Mapping):
            err("PANEL_NOT_OBJECT", index)
            continue
        pid = panel.get("panel", index)
        for field in PANEL_REQUIRED:
            if field not in panel:
                err("PANEL_FIELD_MISSING", pid, field)
        if panel.get("panel") != index:
            err("PANEL_NUMBER", pid, f"expected {index}")
        for field in ("shot", "action"):
            if field in panel and (not isinstance(panel[field], str) or not panel[field].strip()):
                err("PANEL_FIELD_TYPE", pid, f"{field} must be a non-empty string")
        chars = panel.get("characters")
        if "characters" in panel and (not isinstance(chars, list) or not all(isinstance(c, str) and c.strip() for c in chars)):
            err("PANEL_FIELD_TYPE", pid, "characters must be a list of names")
            chars = []
        chars = chars or []
        if "hero" in panel and not isinstance(panel["hero"], bool):
            err("HERO_TYPE", pid, "hero must be true/false")
        hero = panel.get("hero") is True
        if "scenery" in panel:
            if not isinstance(panel["scenery"], bool):
                err("SCENERY_TYPE", pid, "scenery must be true/false")
            elif panel["scenery"] and chars:
                err("SCENERY_HAS_CHARACTER", pid, "scenery-only panel lists characters: " + ", ".join(chars))
            elif not panel["scenery"] and not chars:
                err("SCENERY_FLAG_MISMATCH", pid, "no characters but scenery=false")
        for name in chars:
            if name not in registry:
                err("CHARACTER_UNREGISTERED", pid, f"{name!r} is not in the identity registry (config 'characters')")
        if "frames" in panel:
            want = FRAMES_HERO if hero else FRAMES_STD
            if panel["frames"] not in (FRAMES_STD, FRAMES_HERO):
                err("FRAMES_INVALID", pid, f"{panel['frames']!r} not in ({FRAMES_STD}, {FRAMES_HERO})")
            elif panel["frames"] != want:
                err("FRAMES_HERO_MISMATCH", pid, f"frames={panel['frames']} but hero={hero}")
        narration = panel.get("narration")
        dialogue = panel.get("dialogue")
        if "narration" in panel and not isinstance(narration, str):
            err("PANEL_FIELD_TYPE", pid, "narration must be a string")
            narration = ""
        dlist: list[Mapping[str, Any]] = []
        if "dialogue" in panel:
            if not isinstance(dialogue, list):
                err("PANEL_FIELD_TYPE", pid, "dialogue must be a list")
            else:
                for item in dialogue:
                    if (not isinstance(item, Mapping) or not isinstance(item.get("speaker"), str) or not item["speaker"].strip()
                            or not isinstance(item.get("line"), str) or not item["line"].strip()):
                        err("DIALOGUE_ITEM", pid, f"bad item {item!r}")
                    else:
                        dlist.append(item)
        narr = (narration or "").strip() if isinstance(narration, str) else ""
        if narr:
            sentences = count_sentences(narr)
            if sentences > MAX_NARRATION_SENTENCES:
                err("NARRATION_SENTENCES", pid, f"{sentences} sentences (max {MAX_NARRATION_SENTENCES})")
        if not narr and not dlist and "narration" in panel and "dialogue" in panel:
            err("PANEL_NO_VO", pid, "needs narration or dialogue")
        spoken_sentences = count_sentences(narr) + sum(count_sentences(str(d["line"])) for d in dlist)
        if spoken_sentences > 3:
            warn("PANEL_VO_LONG", pid, f"{spoken_sentences} spoken sentences (spec: keep each panel to 1-2)")
        for item in dlist:
            raw = str(item["speaker"])
            canon, qual = normalize_speaker(raw, cfg)
            if qual or raw != canon:
                warn("SPEAKER_LABEL", pid, f"{raw!r} -> {canon!r}" + (f" ({qual})" if qual else ""))
            if re.sub(r"\s+", "", canon).lower() not in known_speakers:
                warn("SPEAKER_UNMAPPED", pid, f"{canon!r} has no registered voice role")
        dur = panel.get("duration_s")
        if dur is not None:
            if not isinstance(dur, (int, float)) or isinstance(dur, bool):
                err("DURATION_TYPE", pid, repr(dur))
            elif not (pmin - 1e-9 <= dur <= pmax + 1e-9):
                err("DURATION_RANGE", pid, f"{dur}s not in {pmin}-{pmax}s")
            else:
                total_panels_s += float(dur)
        start = panel.get("start_s")
        if isinstance(start, (int, float)) and isinstance(dur, (int, float)):
            if expected_start is not None and abs(start - expected_start) > 0.01:
                warn("START_S_MISMATCH", pid, f"start_s={start} expected {expected_start}")
            expected_start = start + dur
        vw = panel.get("vo_words")
        if isinstance(vw, int) and narr + "".join(str(d["line"]) for d in dlist):
            actual = count_words(narr) + sum(count_words(str(d["line"])) for d in dlist)
            if abs(actual - vw) > 1:
                warn("VO_WORDS_MISMATCH", pid, f"vo_words={vw} counted={actual}")
        for field in ("shot", "action", "setting", "motion", "narration"):
            if isinstance(panel.get(field), str) and _non_ascii(panel[field]):
                warn("NON_ASCII_TEXT", pid, field)
        for item in dlist:
            if _non_ascii(str(item["line"])):
                warn("NON_ASCII_TEXT", pid, "dialogue")
    for key in ("title_card", "cta_card"):
        card = data.get(key)
        if card is None:
            warn("CARD_MISSING", None, key)
            continue
        if not isinstance(card, Mapping):
            err("CARD_INVALID", None, f"{key} must be an object")
            continue
        if not isinstance(card.get("line"), str) or not card["line"].strip():
            err("CARD_INVALID", None, f"{key}.line missing")
        if not isinstance(card.get("duration_s"), (int, float)) or isinstance(card.get("duration_s"), bool) or card["duration_s"] <= 0:
            err("CARD_INVALID", None, f"{key}.duration_s must be a positive number")
        if "vo" in card and not isinstance(card["vo"], str):
            err("CARD_INVALID", None, f"{key}.vo must be a string")
    total = data.get("total_s")
    cards_s = sum(float(data[k]["duration_s"]) for k in ("title_card", "cta_card")
                  if isinstance(data.get(k), Mapping) and isinstance(data[k].get("duration_s"), (int, float)))
    if isinstance(total, (int, float)) and abs(total - (total_panels_s + cards_s)) > 0.5 and total_panels_s:
        warn("TOTAL_S_MISMATCH", None, f"total_s={total} but durations sum to {total_panels_s + cards_s}")
    sum_est = total_panels_s + cards_s
    if sum_est and not (TOTAL_TARGET_S[0] <= sum_est <= TOTAL_TARGET_S[1]):
        warn("TOTAL_DURATION_RANGE", None, f"{sum_est:.1f}s outside {TOTAL_TARGET_S[0]:.0f}-{TOTAL_TARGET_S[1]:.0f}s")
    if not script_pronunciation and not data.get("pronunciation"):
        warn("PRONUNCIATION_MISSING", None, "script has no 'pronunciation' list (and no --pronunciation file); only the base lexicon applies")
    return {"ok": not errors, "errors": errors, "warnings": warnings, "panel_count": len(panels)}


def normalize_script(data: Mapping[str, Any], cfg: Mapping[str, Any], *,
                     pronunciation_file: Sequence[tuple[str, str]] = (), strict: bool = True) -> dict[str, Any]:
    """Validated script + spoken (lexicon-applied) text per line. Raises ComicError(SCRIPT_INVALID) on any error."""
    entries = normalize_pronunciation(data.get("pronunciation")) + list(pronunciation_file)
    report = validate_script(data, cfg, script_pronunciation=entries)
    if strict and not report["ok"]:
        first = report["errors"][:6]
        raise ComicError("SCRIPT_INVALID", f"{len(report['errors'])} errors: " + "; ".join(
            f"{e['code']}[{e['panel']}]{(':' + e['detail']) if e['detail'] else ''}" for e in first))
    lexicon = build_lexicon(entries)
    panels = []
    for p in data["panels"]:
        hero = bool(p["hero"])
        panels.append({
            "panel": p["panel"], "shot": p["shot"].strip(), "characters": list(p["characters"]),
            "action": p["action"].strip(), "setting": str(p.get("setting") or "").strip(),
            "motion": str(p.get("motion") or "").strip(), "hero": hero,
            "scenery_only": not p["characters"], "frames": FRAMES_HERO if hero else FRAMES_STD,
            "writer_duration_s": p.get("duration_s"), "writer_vo_words": p.get("vo_words"),
            "lines": panel_lines(p, cfg, lexicon),
        })
    cards = {}
    for key, kind in (("title_card", "title"), ("cta_card", "cta")):
        card = data.get(key)
        if not card:
            continue
        text = str(card.get("vo") or card["line"]).strip()
        cards[kind] = {"kind": kind, "line": card["line"].strip(), "writer_duration_s": float(card["duration_s"]),
                       "lines": [{"role": "narration", "speaker": "Narrator", "qualifier": None, "text": text,
                                  "spoken": apply_lexicon(text, lexicon)}]}
    return {"title": str(data.get("title") or "Eternal Nexus comic pilot"), "panels": panels, "cards": cards,
            "writer_total_s": data.get("total_s"), "lexicon_entries": len(lexicon),
            "script_pronunciation": [list(e) for e in entries], "warnings": report["warnings"]}


# ---------------------------------------------------------------- plan

def build_plan(script: Mapping[str, Any], cfg: Mapping[str, Any], refs_dir: Path | None = None) -> dict[str, Any]:
    """Per-segment plan from structured fields only (characters/hero/frames), never from prompt wording."""
    registry = cfg.get("characters") or {}
    suffix = str(cfg.get("style_suffix") or "").strip()
    segments: list[dict[str, Any]] = []
    refs_needed: dict[str, dict[str, Any]] = {}
    xfade = float(cfg.get("xfade_s", XFADE_S))
    wan_fps = int(cfg.get("wan_fps", WAN_FPS))
    if script["cards"].get("title"):
        card = script["cards"]["title"]
        est = estimate_vo_s(card["lines"])
        segments.append({**card, "key": "title", "est_vo_s": round(est, 3),
                         "est_duration_s": card_duration(card["writer_duration_s"], est, cfg, label="title")})
    for p in script["panels"]:
        if p["scenery_only"] and p["characters"]:
            raise ComicError("SCENERY_HAS_CHARACTER", str(p["panel"]))
        refs = []
        for name in p["characters"]:
            requirement = str((registry.get(name) or {}).get("identity", "none"))
            if requirement == "none":
                continue
            sl = slug(name)
            entry = {"name": name, "slug": sl, "requirement": requirement,
                     "ref_full": str(Path(refs_dir) / f"{sl}_full.png") if refs_dir else f"refs/{sl}_full.png",
                     "ref_face": str(Path(refs_dir) / f"{sl}_face.png") if refs_dir else f"refs/{sl}_face.png"}
            entry["present"] = bool(refs_dir) and Path(entry["ref_full"]).is_file() and Path(entry["ref_face"]).is_file()
            refs.append(entry)
            agg = refs_needed.setdefault(name, {"name": name, "slug": sl, "requirement": requirement, "panels": []})
            agg["panels"].append(p["panel"])
        est = estimate_vo_s(p["lines"])
        clip_s = p["frames"] / wan_fps
        prompt = " ".join(part.rstrip() if part.endswith((".", "!", "?")) else part.rstrip() + "."
                          for part in (p["shot"], p["action"], p["setting"]) if part).strip()
        prompt = (prompt + " " + suffix).strip()
        segments.append({
            "key": f"p{p['panel']:02d}", "kind": "panel", "panel": p["panel"], "shot": p["shot"],
            "characters": p["characters"], "scenery_only": p["scenery_only"], "hero": p["hero"],
            "frames": p["frames"], "clip_s": round(clip_s, 4),
            "identity_refs": refs, "identity_required": any(r["requirement"] == "required" for r in refs),
            "image_prompt": prompt, "motion_prompt": p["motion"] or p["action"],
            "motion_negative": str(cfg.get("negative_motion") or ""), "seed": int(cfg.get("style_seed", 0)),
            "writer_duration_s": p["writer_duration_s"], "lines": p["lines"], "est_vo_s": round(est, 3),
            "est_duration_s": panel_duration(p["writer_duration_s"], est, clip_s, cfg, label=f"p{p['panel']:02d}"),
        })
    if script["cards"].get("cta"):
        card = script["cards"]["cta"]
        est = estimate_vo_s(card["lines"])
        segments.append({**card, "key": "cta", "est_vo_s": round(est, 3),
                         "est_duration_s": card_duration(card["writer_duration_s"], est, cfg, label="cta")})
    starts, total = layout([s["est_duration_s"] for s in segments], xfade)
    for seg, start in zip(segments, starts):
        seg["est_start_s"] = start
    panel_segs = [s for s in segments if s["kind"] == "panel"]
    return {
        "title": script["title"], "output": {"size": list(cfg["output_size"]), "fps": int(cfg["fps"])},
        "panel_gen_size": list(cfg["panel_size"]), "xfade_s": xfade, "segments": segments,
        "totals": {
            "panels": len(panel_segs), "segments": len(segments), "est_total_s": total,
            "est_sum_s": round(sum(s["est_duration_s"] for s in segments), 3),
            "est_speech_s": round(sum(s["est_vo_s"] for s in segments), 3),
            "hero_panels": [s["panel"] for s in panel_segs if s["hero"]],
            "scenery_panels": [s["panel"] for s in panel_segs if s["scenery_only"]],
            "wan_frames": sum(s["frames"] for s in panel_segs),
            "identity_refs_needed": sorted(refs_needed.values(), key=lambda r: r["name"]),
        },
    }
