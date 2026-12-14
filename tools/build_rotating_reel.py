#!/usr/bin/env python3
"""Rotating 9:16 weekly reel from a cadence pack (CPU / ffmpeg only).

Reads a pack READ-ONLY (manifest + media) and writes a 1080x1920 30 fps H.264
High 4.1 + silent AAC MP4. Music is never added. Output and scratch must sit
outside the pack. Input must be an approved pack or one that passes
validate_pack; missing or short media fails closed.

All four novels' TikTok items must be ready with a Wan clip, checked through
validate_pack and the pack's wan_22 provenance records (presented SHA ->
SOCIAL_READY media record -> wan_22 I2V job). If any novel is missing, not
ready or not Wan, nothing is written and the run exits EXIT_INCOMPLETE with a
REEL_INCOMPLETE flag naming the novels. A partial reel is never built.

Spec: ComfyUI-Launch/video-rnd-20261203/REEL_SPEC.md
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from tools.daily_pack_build import CLIP_SIDECAR_SUFFIX, postable_items, read_approval, sha256_file, validate_pack
from tools.media_validity import MIN_SOCIAL_VIDEO_SECONDS
from tools.rejected_clip_shas import is_rejected_clip_sha, rejected_clip_reason

WIDTH, HEIGHT, FPS = 1080, 1920, 30
MIN_SECONDS, MAX_SECONDS = 60.0, 90.0
TARGET_MIN, TARGET_MAX = 65.0, 75.0
CLIP_MIN_SECONDS = MIN_SOCIAL_VIDEO_SECONDS
DEFAULT_NOVELS = ("EN", "HP", "HA", "SF")
REQUIRED_NOVELS = DEFAULT_NOVELS
# Label baseline: y=1500 on a 1920-tall frame (clear of the TikTok/IG caption and button overlay),
# scaled proportionally for other heights.
LABEL_Y_REF, LABEL_REF_HEIGHT = 1500, 1920
WAN_BACKEND = "wan_22"
DEFAULT_XFADE = 0.5
DEFAULT_CARD = 2.5
DEFAULT_KB = 4.5
DEFAULT_END_CARD = 4.0
CRF = 20
AUDIO_RATE = 48000
AUDIO_BITRATE = "128k"
VO_AUDIO_BITRATE = "192k"
VO_AUDIO_FILTER = "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo"
FREEZE_NOISE = 0.001
FREEZE_DURATION = 1.0
FRAME_SLOP = 2
NOVEL_NAMES = {
    "EN": "Eternal Nexus",
    "HP": "The Hundredfold Path",
    "HA": "Heavenly Ascension System",
    "SF": "Soulforge Era",
}
FONT_BOLD = r"C:\Windows\Fonts\georgiab.ttf"
FONT_REGULAR = r"C:\Windows\Fonts\georgia.ttf"
FONT_SMALL = r"C:\Windows\Fonts\segoeuib.ttf"
READY_STATUSES = frozenset({"ready", "social_ready", "SOCIAL_READY"})
HOLD_STATUSES = frozenset({"held", "media_hold", "MEDIA_HOLD", "hold"})

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INCOMPLETE = 3
REEL_INCOMPLETE = "REEL_INCOMPLETE"
REEL_PROVENANCE_MISSING = "REEL_PROVENANCE_MISSING"
REEL_SHA_MISSING = "REEL_SHA_MISSING"
REEL_SHA_MISMATCH = "REEL_SHA_MISMATCH"
REEL_SOURCES_INCOMPLETE = "REEL_SOURCES_INCOMPLETE"
REQUIRED_REEL_NOVELS = ("EN", "HP", "HA", "SF")
REEL_RESULT_NAME = "reel-result.json"


class ReelError(Exception):
    """Fail-closed reel error; the message is safe to print."""


class ReelIncomplete(ReelError):
    """One or more required novels lack a ready Wan TikTok clip. Nothing is built."""

    def __init__(self, problems: Mapping[str, Sequence[str]], order: Sequence[str] = REQUIRED_NOVELS) -> None:
        rank = {n: i for i, n in enumerate(order)}
        self.problems = {n: list(problems[n]) for n in sorted(problems, key=lambda n: (rank.get(n, 99), n))}
        self.missing_novels = list(self.problems)
        detail = ";".join(f"{n}=" + "|".join(r) for n, r in self.problems.items())
        super().__init__(f"{REEL_INCOMPLETE}:missing={','.join(self.missing_novels)}:{detail}")

    def report(self) -> dict[str, Any]:
        return {"ok": False, "flag": REEL_INCOMPLETE, "missing_novels": self.missing_novels,
                "reasons": self.problems, "output_written": False}


def _font(path: str, size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def _run(cmd: Sequence[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ReelError(f"command not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ReelError(f"command timed out: {' '.join(map(str, cmd))[:400]}") from exc
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "")[-4000:]
        raise ReelError(f"command failed ({result.returncode}): {' '.join(map(str, cmd))[:400]}\n{tail}")
    return result


def resolve_bins(ffmpeg: str | None = None, ffprobe: str | None = None) -> tuple[str, str]:
    ff = ffmpeg or shutil.which("ffmpeg")
    fp = ffprobe or shutil.which("ffprobe")
    if not ff or not fp:
        raise ReelError("ffmpeg and ffprobe are required (CPU only; WinGet Gyan.FFmpeg is fine)")
    return str(ff), str(fp)


def is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def refuse_write_inside_pack(pack: Path, *paths: Path) -> None:
    pack = pack.resolve()
    for path in paths:
        resolved = path.resolve()
        if resolved == pack or is_inside(resolved, pack):
            raise ReelError(f"refusing to write inside the pack: {resolved}")


def rotate_novels(pack_date: dt.date, novels: Sequence[str] = DEFAULT_NOVELS) -> list[str]:
    """Rotate the start novel by weekday (Monday starts at the first name, usually EN)."""
    names = [n.strip() for n in novels if str(n).strip()]
    if not names:
        raise ReelError("no novels")
    offset = pack_date.weekday() % len(names)
    return names[offset:] + names[:offset]


def pack_date_of(pack: Path, manifest: Mapping[str, Any] | None = None) -> dt.date:
    raw = str((manifest or {}).get("targetDate") or Path(pack).name)
    try:
        return dt.date.fromisoformat(raw[:10])
    except ValueError as exc:
        raise ReelError(f"cannot parse pack date from {raw!r}") from exc


def read_manifest(pack: Path) -> dict[str, Any]:
    path = Path(pack) / "manifest.json"
    if not path.is_file():
        raise ReelError(f"MANIFEST_MISSING:{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ReelError(f"MANIFEST_UNREADABLE:{exc}") from exc
    if not isinstance(data, dict):
        raise ReelError("MANIFEST_UNREADABLE:not an object")
    return data


def probe_duration(ffprobe: str, path: Path) -> float:
    result = _run([
        ffprobe, "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(path),
    ])
    try:
        return float(result.stdout.strip())
    except ValueError as exc:
        raise ReelError(f"DURATION_UNREADABLE:{path}:{result.stdout!r}") from exc


def probe_streams(ffprobe: str, path: Path, *, count_frames: bool = False) -> dict[str, Any]:
    cmd = [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json"]
    if count_frames:
        cmd += ["-count_frames"]
    data = json.loads(_run(cmd + [str(path)]).stdout or "{}")
    video = next((s for s in data.get("streams") or [] if s.get("codec_type") == "video"), None)
    audio = next((s for s in data.get("streams") or [] if s.get("codec_type") == "audio"), None)
    duration = float((data.get("format") or {}).get("duration") or (video or {}).get("duration") or 0)
    return {"format": data.get("format") or {}, "video": video, "audio": audio, "duration": duration}


def _text_blob(obj: Any) -> str:
    try:
        return json.dumps(obj, default=str).lower()
    except TypeError:
        return str(obj).lower()


def _looks_like_svd(blob: str) -> bool:
    return any(token in blob for token in ("svd_xt", "svd-xt", "svdxt", "backend=svd", "backend_used\": \"svd",
                                           "\"svd\"", " svd ", "svd-only", "svd_fallback"))


def _looks_like_wan(blob: str) -> bool:
    return "wan" in blob


def pick_media(media: Path, novel: str, chapter: Any, suffix: str) -> Path:
    ch = str(chapter or "").strip()
    candidates = [media / f"{novel}-{suffix}"]
    if ch:
        candidates.insert(0, media / f"{novel}-{ch}-{suffix}")
    for cand in candidates:
        if cand.is_file():
            return cand
    hits = sorted(p for p in media.glob(f"{novel}-*-{suffix}") if p.is_file())
    if hits:
        return hits[0]
    raise ReelError(f"MEDIA_MISSING:{novel}:{suffix}")


def tiktok_items(manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for item in manifest.get("items") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("platform") or "").lower() != "tiktok":
            continue
        novel = str(item.get("novel") or "").strip()
        if novel:
            out[novel] = item
    return out


def pack_is_usable(pack: Path, *, probe: Callable[[Path], float | None] | None = None) -> tuple[bool, list[str], dict[str, Any] | None]:
    approval = read_approval(pack)
    approved = bool(approval) and not approval.get("invalid")
    check = validate_pack(pack, probe)
    if approved or check["ok"]:
        return True, [], approval if approved else None
    reasons = list(check.get("reasons") or ["PACK_NOT_VALIDATED"])
    if not approved:
        reasons.append("PACK_NOT_APPROVED")
    return False, reasons, approval
def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json_dir(folder: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def _workflow_novel_matches(workflow: str, novel: str) -> bool:
    head = workflow.split("|", 1)[0]
    return f"-{novel}-" in f"-{head}-"


def _replaced_clip_sidecar_fields_ok(clip: Path, sha: str, novel: str | None) -> bool:
    """The sidecar claims this exact file, wan_22, SOCIAL_READY, and (when given) this novel. Not enough on its own."""
    side = clip.with_name(clip.name + CLIP_SIDECAR_SUFFIX)
    try:
        data = json.loads(side.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    workflow = str(data.get("workflow_id") or "")
    if str(data.get("asset_sha256") or "").lower() != sha.lower():
        return False
    if str(data.get("backend") or data.get("backend_used") or "") != WAN_BACKEND:
        return False
    if str(data.get("outcome") or "") != "SOCIAL_READY" or not workflow:
        return False
    return not novel or _workflow_novel_matches(workflow, novel)


def _item_review_matches_clip(item: Mapping[str, Any] | None, sha: str) -> bool:
    """A replaced clip is only trusted when the item is REVIEWED and reviewed_sha256 equals the file's actual SHA."""
    if not isinstance(item, Mapping):
        return False
    state = str(item.get("review_state") or "").strip().upper()
    reviewed = str(item.get("reviewed_sha256") or "").strip().lower()
    return state == "REVIEWED" and bool(reviewed) and bool(sha) and reviewed == str(sha).lower()


def _replaced_clip_sidecar_ok(clip: Path, sha: str, novel: str | None, item: Mapping[str, Any] | None = None) -> bool:
    """Sidecar fields plus a SHA-bound REVIEWED item. The sidecar alone is never enough (a forged .clip.json must not pass)."""
    return _replaced_clip_sidecar_fields_ok(clip, sha, novel) and _item_review_matches_clip(item, sha)


def wan_provenance_problems(media: Path, clip: Path, novel: str | None = None,
                            item: Mapping[str, Any] | None = None) -> list[str]:
    """Trace the pack clip to a SOCIAL_READY wan_22 media record and a READY wan_22 I2V job. [] when it checks out."""
    store = Path(media) / WAN_BACKEND
    sha = _sha256(clip).lower()
    records = [r for r in _load_json_dir(store / "media_records")
               if sha in {str(r.get("presented_video_sha256") or "").lower(), str(r.get("asset_sha256") or "").lower()}]
    if not records:
        # A clip swapped in by `daily_pack_build --replace-item` has no wan_22 store records inside this pack. A matching
        # <clip>.clip.json is not enough: the item must be REVIEWED with reviewed_sha256 equal to this file's sha.
        if _replaced_clip_sidecar_ok(clip, sha, novel, item):
            return []
        if _replaced_clip_sidecar_fields_ok(clip, sha, novel) and not _item_review_matches_clip(item, sha):
            return ["REPLACED_CLIP_NOT_REVIEWED"]
        return ["WAN_PROVENANCE_MISSING"]
    if novel:
        own = [r for r in records if _workflow_novel_matches(str(r.get("workflow_id") or ""), novel)]
        if not own:
            return ["WAN_RECORD_OTHER_NOVEL:" + ",".join(sorted({str(r.get("workflow_id") or "") for r in records}))]
        records = own
    record = records[-1]
    problems: list[str] = []
    outcome = str(record.get("outcome") or "")
    if outcome != "SOCIAL_READY" or str(record.get("state") or "") != "READY":
        problems.append(f"WAN_RECORD_NOT_SOCIAL_READY:{outcome or 'EMPTY'}")
    workflow = str(record.get("workflow_id") or "")
    if f"|{WAN_BACKEND}|" not in workflow:
        problems.append(f"NOT_WAN:workflow={workflow or 'EMPTY'}")
    job_id = str(record.get("i2v_job_id") or "")
    jobs = [j for j in _load_json_dir(store / "i2v_jobs")
            if job_id and job_id in {str(j.get("video_job_id") or ""), str((j.get("result") or {}).get("video_job_id") or "")}]
    if not jobs:
        problems.append("WAN_I2V_JOB_MISSING")
        return problems
    job = jobs[-1]
    result = job.get("result") if isinstance(job.get("result"), dict) else {}
    backend = str(job.get("backend_id") or result.get("backend_id") or "")
    if backend != WAN_BACKEND:
        problems.append(f"NOT_WAN:backend={backend or 'EMPTY'}")
    if str(job.get("state") or "") != "READY":
        problems.append(f"WAN_I2V_JOB_NOT_READY:{job.get('state')}")
    raw = str(record.get("raw_video_sha256") or "").lower()
    if not raw or raw != str(result.get("video_sha256") or job.get("result_video_sha256") or "").lower():
        problems.append("WAN_RAW_SHA_MISMATCH")
    return problems


def _validation_reasons_for(reasons: Sequence[str], novel: str, clip_rels: Sequence[str]) -> list[str]:
    item_id = f"{novel}-tiktok"
    hits = []
    for reason in reasons:
        text = str(reason)
        if item_id in text or any(rel and rel in text for rel in clip_rels):
            hits.append(f"VALIDATION:{text}")
    return hits


def collect_reel_inputs(pack: Path, novels: Sequence[str], *,
                        ffprobe: str | None = None,
                        probe: Callable[[Path], float | None] | None = None,
                        required: Sequence[str] = REQUIRED_NOVELS) -> dict[str, Any]:
    """Resolve and gate pack media.

    Every required novel (EN, HP, HA, SF) must have a ready TikTok item whose clip passes validate_pack and
    traces to wan_22 provenance; otherwise ReelIncomplete names every failing novel. Other fail-closed
    conditions raise ReelError."""
    pack = Path(pack)
    if not pack.is_dir():
        raise ReelError(f"PACK_MISSING:{pack}")
    manifest = read_manifest(pack)
    order = list(novels)
    wanted = order + [n for n in required if n not in order]
    items = tiktok_items(manifest)
    media = pack / "media"
    fp = ffprobe
    duration_fn = probe
    if duration_fn is None:
        if not fp:
            fp = resolve_bins()[1]
        duration_fn = lambda p, _fp=fp: probe_duration(_fp, p)  # noqa: E731
    approval = read_approval(pack)
    approved = bool(approval) and not approval.get("invalid")
    check = validate_pack(pack, duration_fn)
    reasons = list(check.get("reasons") or [])
    manifest_file = pack / "manifest.json"
    manifest_matches_approval = bool(approved) and manifest_file.is_file() and (
        sha256_file(manifest_file).lower() == str(approval.get("manifestSha256") or "").lower())

    problems: dict[str, list[str]] = {}
    collected: list[dict[str, Any]] = []
    for novel in wanted:
        issues: list[str] = []
        if novel not in order:
            issues.append("NOT_IN_REEL_ORDER")
        item = items.get(novel)
        if item is None:
            problems[novel] = issues + ["TIKTOK_ITEM_MISSING"]
            continue
        status = str(item.get("status") or "").strip()
        if status not in READY_STATUSES or status in HOLD_STATUSES:
            issues.append(f"TIKTOK_NOT_READY:{status or 'EMPTY'}")
        if item.get("hold_reason"):
            issues.append(f"TIKTOK_HELD:{item.get('hold_reason')}")
        chapter = item.get("source_chapter")
        clip_rels = [str(m) for m in (item.get("media") or []) if str(m).lower().endswith(".mp4")]
        issues += _validation_reasons_for(reasons, novel, clip_rels)
        # Item-level gates (they do not flip the pack): a rejected clip sha, a clip still awaiting its SHA-bound review.
        item_state = (check.get("itemStatus") or {}).get(str(item.get("id"))) or {}
        issues += [str(r) for r in item_state.get("reasons") or []
                   if str(r).startswith(("REJECTED_CLIP_SHA", "NEEDS_REVIEW"))]
        if approved and not manifest_matches_approval:
            issues.append("ITEM_NOT_APPROVED:APPROVED_MANIFEST_SHA_MISMATCH")
        clip = still = vertical = None
        seconds = None
        if not media.is_dir():
            issues.append("MEDIA_DIR_MISSING")
        else:
            try:
                clip = pick_media(media, novel, chapter, "tiktok.mp4")
            except ReelError:
                issues.append("CLIP_MISSING")
            for suffix, label in (("still.png", "STILL_MISSING"), ("tiktok.png", "TIKTOK_STILL_MISSING")):
                try:
                    found = pick_media(media, novel, chapter, suffix)
                except ReelError:
                    issues.append(label)
                    found = None
                if suffix == "still.png":
                    still = found
                else:
                    vertical = found
        if clip is not None:
            blob = _text_blob(item)
            for side in clip.parent.glob(clip.name + "*.json"):
                try:
                    blob += "\n" + side.read_text(encoding="utf-8", errors="replace").lower()
                except OSError:
                    pass
            clip_sha = _sha256(clip)
            if is_rejected_clip_sha(clip_sha):
                issues.append(f"REJECTED_CLIP_SHA:{clip.name}:{rejected_clip_reason(clip_sha)}")
            if _looks_like_svd(blob):
                issues.append("NOT_WAN:SVD_SIDECAR")
            issues += wan_provenance_problems(media, clip, novel, item=item)
            try:
                seconds = duration_fn(clip)
            except ReelError:
                seconds = None
            if seconds is None or seconds < CLIP_MIN_SECONDS:
                issues.append(f"CLIP_TOO_SHORT:{clip.name}:{seconds}")
        if issues:
            problems[novel] = issues
            continue
        if novel in order:
            collected.append({
                "novel": novel,
                "name": NOVEL_NAMES.get(novel, novel),
                "chapter": chapter,
                "item_id": item.get("id"),
                "clip": clip,
                "still": still,
                "tiktok_png": vertical,
                "clip_seconds": float(seconds),
                "clip_sha256": clip_sha,
            })
    if problems:
        raise ReelIncomplete(problems, wanted)
    if not (approved or check.get("ok")):
        raise ReelError("PACK_NOT_APPROVED_OR_VALIDATED:" + ",".join((reasons or ["PACK_NOT_VALIDATED"])[:12] + ["PACK_NOT_APPROVED"]))
    return {
        "pack": pack,
        "manifest": manifest,
        "date": pack_date_of(pack, manifest),
        "novels": order,
        "approval": approval if approved else None,
        "items": collected,
    }


def cover(img: Image.Image, w: int = WIDTH, h: int = HEIGHT) -> Image.Image:
    scale = max(w / img.width, h / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    left, top = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((left, top, left + w, top + h))


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, maxw: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for word in words:
        trial = (cur + " " + word).strip()
        if draw.textlength(trial, font=font) <= maxw:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _centered(draw: ImageDraw.ImageDraw, y: float, lines: Sequence[str], font: ImageFont.ImageFont,
              fill, stroke: int = 4, gap: int = 14) -> float:
    size = getattr(font, "size", 16)
    for line in lines:
        tw = draw.textlength(line, font=font)
        draw.text(((WIDTH - tw) / 2, y), line, font=font, fill=fill, stroke_width=stroke, stroke_fill=(0, 0, 0))
        y += size + gap
    return y


def write_card_png(bg: Path, out: Path, title: str, sub: str, small: str = "") -> Path:
    img = cover(Image.open(bg).convert("RGB")).filter(ImageFilter.GaussianBlur(18))
    img = Image.blend(img, Image.new("RGB", (WIDTH, HEIGHT), (0, 0, 0)), 0.55)
    draw = ImageDraw.Draw(img)
    title_font, sub_font, small_font = _font(FONT_BOLD, 92), _font(FONT_REGULAR, 64), _font(FONT_SMALL, 44)
    title_lines = _wrap(draw, title, title_font, WIDTH - 140)
    total = len(title_lines) * (92 + 14) + 40 + 64 + (80 if small else 0)
    y = (HEIGHT - total) / 2
    y = _centered(draw, y, title_lines, title_font, (245, 228, 170))
    draw.line([(WIDTH / 2 - 160, y + 12), (WIDTH / 2 + 160, y + 12)], fill=(245, 228, 170), width=4)
    y = _centered(draw, y + 40, [sub], sub_font, (255, 255, 255), stroke=3)
    if small:
        _centered(draw, y + 30, _wrap(draw, small, small_font, WIDTH - 160), small_font, (220, 220, 220), stroke=3)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out


def label_y(height: int = HEIGHT) -> int:
    """Label text top: y=1500 on a 1920-tall frame, proportional for other heights."""
    return int(round(LABEL_Y_REF * int(height) / LABEL_REF_HEIGHT))


def write_label_png(out: Path, text: str, *, width: int = WIDTH, height: int = HEIGHT) -> Path:
    scale = int(height) / LABEL_REF_HEIGHT
    img = Image.new("RGBA", (int(width), int(height)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _font(FONT_BOLD, max(12, int(round(54 * scale))))
    y = label_y(height)
    fade, pad, solid = int(round(120 * scale)), int(round(24 * scale)), int(round(110 * scale))
    # Soft band behind the label only (fade in, solid, fade out); the bottom overlay zone stays clear.
    top = y - pad - fade
    for i in range(fade):
        alpha = int(150 * i / max(fade, 1))
        draw.line([(0, top + i), (width, top + i)], fill=(0, 0, 0, alpha))
    draw.rectangle([0, y - pad, width, y - pad + solid], fill=(0, 0, 0, 150))
    tail = y - pad + solid
    for i in range(fade):
        alpha = int(150 * (1 - i / max(fade, 1)))
        draw.line([(0, tail + i), (width, tail + i)], fill=(0, 0, 0, alpha))
    tw = draw.textlength(text, font=font)
    draw.text(((width - tw) / 2, y), text, font=font, fill=(245, 228, 170, 255),
              stroke_width=max(1, int(round(3 * scale))), stroke_fill=(0, 0, 0, 255))
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out


SHOT_ENC = ["-c:v", "libx264", "-preset", "medium", "-crf", str(CRF), "-pix_fmt", "yuv420p",
            "-r", str(FPS), "-an"]


def kenburns(ffmpeg: str, src: Path, out: Path, dur: float, mode: int, overlay: Path | None) -> Path:
    frames = max(int(round(dur * FPS)), 1)
    pre = f"scale={WIDTH * 2}:{HEIGHT * 2}:force_original_aspect_ratio=increase,crop={WIDTH * 2}:{HEIGHT * 2}"
    step = 0.12 / frames
    if mode == 0:
        zoom, x, y = f"1+{step}*on", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif mode == 1:
        zoom, x, y = f"1.12-{step}*on", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    else:
        zoom, x, y = "1.12", f"(iw-iw/zoom)*on/{frames}", "ih/2-(ih/zoom/2)"
    vf = f"{pre},zoompan=z='{zoom}':x='{x}':y='{y}':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS},setsar=1"
    cmd = [ffmpeg, "-y", "-loop", "1", "-framerate", str(FPS), "-i", str(src)]
    if overlay:
        cmd += ["-i", str(overlay), "-filter_complex",
                f"[0:v]{vf}[b];[b][1:v]overlay=0:0:format=auto,format=yuv420p[v]", "-map", "[v]"]
    else:
        cmd += ["-vf", vf + ",format=yuv420p"]
    cmd += ["-frames:v", str(frames)] + SHOT_ENC + [str(out)]
    _run(cmd)
    return out


def wan_shot(ffmpeg: str, src: Path, out: Path, overlay: Path | None, *, boomerang: bool = True) -> Path:
    base = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
            f"crop={WIDTH}:{HEIGHT},setsar=1,fps={FPS}")
    if boomerang:
        fc = (f"[0:v]{base},split[a][b];[b]reverse,trim=start_frame=1,setpts=PTS-STARTPTS[r];"
              f"[a][r]concat=n=2:v=1[c]")
    else:
        fc = f"[0:v]{base}[c]"
    cmd = [ffmpeg, "-y", "-i", str(src)]
    if overlay:
        cmd += ["-i", str(overlay)]
        fc += ";[c][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
    else:
        fc += ";[c]format=yuv420p[v]"
    _run(cmd + ["-filter_complex", fc, "-map", "[v]"] + SHOT_ENC + [str(out)])
    return out
def stitch_shots(ffmpeg: str, ffprobe: str, shots: Sequence[Path], out: Path, *, xfade: float,
                 audio_wav: Path | None = None) -> tuple[Path, float, float]:
    """Stitch shots with silent ``anullsrc`` audio (default). With ``audio_wav`` (opt-in --vo-kokoro) the
    narration WAV replaces the silence and is loudness-normalised to 48 kHz stereo.
    """
    if len(shots) < 2:
        raise ReelError("NEED_AT_LEAST_TWO_SHOTS")
    durs = [probe_duration(ffprobe, shot) for shot in shots]
    if any(d <= 0 for d in durs):
        raise ReelError("SHOT_DURATION_INVALID:" + ",".join(f"{s.name}={d}" for s, d in zip(shots, durs)))
    if xfade <= 0:
        raise ReelError("XFADE_MUST_BE_POSITIVE")
    if any(d <= xfade for d in durs):
        raise ReelError("XFADE_LONGER_THAN_SHOT")
    planned = sum(durs) - xfade * (len(shots) - 1)
    inputs: list[str] = []
    for shot in shots:
        inputs += ["-i", str(shot)]
    filters: list[str] = []
    prev, offset = "0:v", 0.0
    for index in range(1, len(shots)):
        offset += durs[index - 1] - xfade
        label = f"x{index}"
        filters.append(f"[{prev}][{index}:v]xfade=transition=fade:duration={xfade}:offset={offset:.3f}[{label}]")
        prev = label
    filters.append(f"[{prev}]format=yuv420p[v]")
    if audio_wav is None:
        silence = ["-f", "lavfi", "-t", f"{planned:.3f}", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo"]
        cmd = [ffmpeg, "-y"] + inputs + silence + [
            "-filter_complex", ";".join(filters),
            "-map", "[v]", "-map", f"{len(shots)}:a",
            "-c:v", "libx264", "-preset", "medium", "-crf", str(CRF),
            "-pix_fmt", "yuv420p", "-r", str(FPS),
            "-profile:v", "high", "-level", "4.1", "-movflags", "+faststart",
            "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-shortest",
            str(out),
        ]
    else:
        # Opt-in voiceover. Future music bed: duck it under [vo] with sidechaincompress (-14 dB)
        # and mix before the same loudnorm chain; the VO contract itself does not change.
        audio_wav = Path(audio_wav)
        if not audio_wav.is_file():
            raise ReelError(f"VO_WAV_MISSING:{audio_wav}")
        idx = len(shots)
        vo_filters = filters + [f"[{idx}:a]{VO_AUDIO_FILTER}[a]"]
        cmd = [ffmpeg, "-y"] + inputs + ["-i", str(audio_wav)] + [
            "-filter_complex", ";".join(vo_filters),
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "medium", "-crf", str(CRF),
            "-pix_fmt", "yuv420p", "-r", str(FPS),
            "-profile:v", "high", "-level", "4.1", "-movflags", "+faststart",
            "-c:a", "aac", "-b:a", VO_AUDIO_BITRATE, "-ar", str(AUDIO_RATE), "-shortest",
            str(out),
        ]
    _run(cmd)
    return out, planned, probe_duration(ffprobe, out)


def detect_freezes(ffmpeg: str, path: Path) -> list[str]:
    cmd = [ffmpeg, "-v", "info", "-i", str(path),
           "-vf", f"freezedetect=n={FREEZE_NOISE}:d={FREEZE_DURATION}",
           "-an", "-f", "null", "-"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise ReelError(f"command not found: {ffmpeg}") from exc
    text = (result.stderr or "") + (result.stdout or "")
    return [line.strip() for line in text.splitlines() if "freeze_start" in line]


def check_reel(path: Path, *, ffmpeg: str | None = None, ffprobe: str | None = None,
               min_seconds: float = MIN_SECONDS, max_seconds: float = MAX_SECONDS,
               check_freeze: bool = True, count_frames: bool = True) -> dict[str, Any]:
    """Return a validity report. ok is True only when every length/encode rule passes."""
    path = Path(path)
    reasons: list[str] = []
    if not path.is_file():
        return {"ok": False, "path": str(path), "reasons": ["REEL_MISSING"]}
    ff, fp = resolve_bins(ffmpeg, ffprobe)
    streams = probe_streams(fp, path, count_frames=count_frames)
    video, audio, duration = streams["video"], streams["audio"], streams["duration"]
    if not video:
        reasons.append("VIDEO_STREAM_MISSING")
        width = height = frames = 0
        codec = rate = ""
    else:
        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        codec = str(video.get("codec_name") or "")
        rate = str(video.get("r_frame_rate") or video.get("avg_frame_rate") or "")
        raw_frames = video.get("nb_read_frames") or video.get("nb_frames")
        try:
            frames = int(raw_frames) if raw_frames not in (None, "N/A") else 0
        except (TypeError, ValueError):
            frames = 0
        if width != WIDTH or height != HEIGHT:
            reasons.append(f"RESOLUTION:{width}x{height}")
        if rate not in {"30/1", "30"}:
            reasons.append(f"FRAME_RATE:{rate or 'EMPTY'}")
        if codec.lower() != "h264":
            reasons.append(f"VIDEO_CODEC:{codec or 'EMPTY'}")
    if not audio:
        reasons.append("AUDIO_STREAM_MISSING")
        acodec = ""
        sample_rate = channels = 0
    else:
        acodec = str(audio.get("codec_name") or "")
        sample_rate = int(float(audio.get("sample_rate") or 0))
        channels = int(audio.get("channels") or 0)
        if acodec.lower() != "aac":
            reasons.append(f"AUDIO_CODEC:{acodec or 'EMPTY'}")
        if sample_rate and sample_rate != AUDIO_RATE:
            reasons.append(f"AUDIO_RATE:{sample_rate}")
        if channels and channels != 2:
            reasons.append(f"AUDIO_CHANNELS:{channels}")
    if duration < min_seconds:
        reasons.append(f"TOO_SHORT:{duration:.3f}<{min_seconds}")
    if duration > max_seconds:
        reasons.append(f"TOO_LONG:{duration:.3f}>{max_seconds}")
    expected_frames = int(round(duration * FPS))
    if frames and abs(frames - expected_frames) > FRAME_SLOP:
        reasons.append(f"FRAME_COUNT:{frames}:expected={expected_frames}")
    freezes: list[str] = []
    if check_freeze:
        freezes = detect_freezes(ff, path)
        if freezes:
            reasons.append(f"FREEZE_START:{len(freezes)}")
    report = {
        "ok": not reasons,
        "path": str(path),
        "duration": duration,
        "width": width,
        "height": height,
        "r_frame_rate": rate,
        "video_codec": codec,
        "audio_codec": acodec,
        "audio_rate": sample_rate,
        "audio_channels": channels,
        "nb_frames": frames,
        "expected_frames": expected_frames,
        "target_band": duration >= TARGET_MIN and duration <= TARGET_MAX,
        "freezes": freezes,
        "reasons": reasons,
    }
    return report


def render_shots(ffmpeg: str, work: Path, inputs: Mapping[str, Any], *,
                 brand: str, card: float, kb: float, end_card: float, boomerang: bool) -> list[Path]:
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    items = list(inputs["items"])
    first_still = items[0]["still"]
    last_still = items[-1]["still"]
    names = " · ".join(it["name"] for it in items)
    shots: list[Path] = []
    write_card_png(first_still, work / "intro.png", brand, "New chapters this week", names)
    kenburns(ffmpeg, work / "intro.png", work / "s00_intro.mp4", card, 0, None)
    shots.append(work / "s00_intro.mp4")
    for index, item in enumerate(items, 1):
        novel, name, chapter = item["novel"], item["name"], item["chapter"]
        sub = f"Chapter {chapter}" if chapter not in (None, "") else ""
        write_card_png(item["still"], work / f"{novel}_card.png", name, sub, "Live now on Patreon")
        write_label_png(work / f"{novel}_label.png", f"{name}" + (f"  ·  Ch. {chapter}" if chapter not in (None, "") else ""))
        label = work / f"{novel}_label.png"
        kenburns(ffmpeg, work / f"{novel}_card.png", work / f"s{index}1_{novel}_card.mp4", card, 0, None)
        wan_shot(ffmpeg, item["clip"], work / f"s{index}2_{novel}_wan.mp4", label, boomerang=boomerang)
        kenburns(ffmpeg, item["still"], work / f"s{index}3_{novel}_still.mp4", kb, index % 3, label)
        kenburns(ffmpeg, item["tiktok_png"], work / f"s{index}4_{novel}_tiktok.mp4", kb, (index + 1) % 3, label)
        shots += [
            work / f"s{index}1_{novel}_card.mp4",
            work / f"s{index}2_{novel}_wan.mp4",
            work / f"s{index}3_{novel}_still.mp4",
            work / f"s{index}4_{novel}_tiktok.mp4",
        ]
    write_card_png(last_still, work / "end.png", "Read the next chapter", "Link in bio",
                   f"{brand} · Patreon · Royal Road")
    kenburns(ffmpeg, work / "end.png", work / "s99_end.mp4", end_card, 1, None)
    shots.append(work / "s99_end.mp4")
    return shots


def build_reel(pack: Path, out: Path, work: Path, *,
               novels: Sequence[str] | None = None,
               brand: str = "Azure Inkblade",
               xfade: float = DEFAULT_XFADE,
               card: float = DEFAULT_CARD,
               kb: float = DEFAULT_KB,
               end_card: float = DEFAULT_END_CARD,
               boomerang: bool = True,
               min_seconds: float = MIN_SECONDS,
               max_seconds: float = MAX_SECONDS,
               ffmpeg: str | None = None,
               ffprobe: str | None = None,
               probe: Callable[[Path], float | None] | None = None,
               check_freeze: bool = True,
               vo_kokoro: bool = False,
               vo_voice: str = "am_michael",
               vo_speed: float | None = None,
               vo_model_dir: Path | str | None = None,
               vo_script: Path | str | None = None,
               vo_strict: bool = True,
               vo_synth: Callable[[str, float], Any] | None = None) -> dict[str, Any]:
    pack, out, work = Path(pack), Path(out), Path(work)
    refuse_write_inside_pack(pack, out, work)
    ff, fp = resolve_bins(ffmpeg, ffprobe)
    manifest = read_manifest(pack)
    date = pack_date_of(pack, manifest)
    order = list(novels) if novels else rotate_novels(date)
    inputs = collect_reel_inputs(pack, order, ffprobe=fp, probe=probe)
    work.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    shots = render_shots(ff, work, inputs, brand=brand, card=card, kb=kb, end_card=end_card, boomerang=boomerang)
    audio_wav: Path | None = None
    vo_meta: dict[str, Any] | None = None
    if vo_kokoro:
        # Opt-in only. A strict VO failure raises before stitching, so no reel is written.
        from tools import reel_kokoro_vo as vo
        try:
            durs = [probe_duration(fp, shot) for shot in shots]
            audio_wav = work / "vo_kokoro.wav"
            vo_meta = vo.render_voiceover(
                audio_wav, durs=durs, xfade=xfade,
                order=[it["novel"] for it in inputs["items"]],
                chapters={it["novel"]: it["chapter"] for it in inputs["items"]},
                titles=NOVEL_NAMES, brand=brand, voice=vo_voice, speed=vo_speed,
                model_dir=vo_model_dir, script=Path(vo_script) if vo_script else None,
                strict=vo_strict, synth=vo_synth,
            )
        except vo.VoError as exc:
            if vo_strict or not str(exc).startswith("VO_UNAVAILABLE"):
                raise ReelError(str(exc)) from exc
            # Non-strict availability failure only: fall back to the silent default and record why.
            audio_wav = None
            vo_meta = {"vo_mode": "silent", "vo_enabled": False, "vo_strict": False,
                       "vo_fallback_reason": str(exc)}
    if audio_wav is None:
        _, planned, _duration = stitch_shots(ff, fp, shots, out, xfade=xfade)
    else:
        _, planned, _duration = stitch_shots(ff, fp, shots, out, xfade=xfade, audio_wav=audio_wav)
    report = check_reel(out, ffmpeg=ff, ffprobe=fp, min_seconds=min_seconds,
                        max_seconds=max_seconds, check_freeze=check_freeze)
    result = {
        "ok": report["ok"],
        "out": str(out),
        "work": str(work),
        "pack": str(pack),
        "date": date.isoformat(),
        "novels": order,
        "chapters": {it["novel"]: it["chapter"] for it in inputs["items"]},
        "shots": len(shots),
        "planned_s": round(planned, 3),
        "duration_s": report["duration"],
        "approved": bool(inputs.get("approval")),
        "check": report,
        "sources": [
            {"item_id": it.get("item_id"), "date": date.isoformat(), "sha256": it.get("clip_sha256") or _sha256(it["clip"]),
             "novel": it.get("novel"), "clip": str(it["clip"]), "pack": str(pack)}
            for it in inputs["items"]
        ],
        "reel_sha256": _sha256(out),
    }
    if vo_meta is not None:
        result.update(vo_meta)
    (work / REEL_RESULT_NAME).write_text(json.dumps(result, indent=2), encoding="utf-8")
    if not report["ok"]:
        raise ReelError("REEL_INVALID:" + ",".join(report["reasons"]))
    return result


def find_reel_result(reel_dir: Path) -> Path | None:
    reel_dir = Path(reel_dir)
    for cand in (reel_dir / REEL_RESULT_NAME, reel_dir / "work" / REEL_RESULT_NAME):
        if cand.is_file():
            return cand
    return None


def reel_source_novel(src: Mapping[str, Any]) -> str:
    """Novel code (EN/HP/HA/SF) from a reel source's item_id prefix; empty if not derivable.

    Labels and the free-form novel field are ignored so a mislabelled source cannot
    satisfy the all-four-novels requirement.
    """
    item_id = str(src.get("item_id") or src.get("item") or "").strip()
    if "-" not in item_id:
        return ""
    prefix = item_id.split("-", 1)[0].upper()
    return prefix if prefix in REQUIRED_REEL_NOVELS else ""


def check_reel_postable(reel_dir: str | Path) -> dict[str, Any]:
    """Re-check a built reel against the rejected list and the current item review state.

    Looks for reel-result.json in ``reel_dir`` or ``reel_dir/work``. Fails closed with
    ``REEL_PROVENANCE_MISSING`` when that file is absent, unreadable, or has no ``sources``
    (item id, pack date, clip sha256). Fails if the result does not record the reel mp4
    SHA256, if the live mp4 SHA differs, or if a source is missing for any of EN/HP/HA/SF.
    Each recorded source SHA is checked against tools/rejected_clip_shas.py and against
    every clip of the live pack item (rejected, unreviewed, or SHA mismatch), not only the first.
    Returns ``{"postable": bool, "reasons": [...], "sources": [...], "result": path|None}``.
    """
    reel_dir = Path(reel_dir)
    empty = {"postable": False, "reasons": [REEL_PROVENANCE_MISSING], "sources": [], "result": None}
    path = find_reel_result(reel_dir)
    if path is None:
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {**empty, "result": str(path)}
    sources = data.get("sources") if isinstance(data, dict) else None
    if not isinstance(sources, list) or not sources:
        return {**empty, "result": str(path)}
    pack_default = Path(data.get("pack") or "")
    date_default = str(data.get("date") or "")
    reasons: list[str] = []
    recorded_reel_sha = str(data.get("reel_sha256") or data.get("sha256") or "").strip().lower()
    reel_mp4 = Path(data["out"]) if data.get("out") else None
    if reel_mp4 is None or not Path(reel_mp4).is_file():
        # conventional name next to the result / reel dir
        for cand in (
            Path(path).parent / f"reel-{date_default}.mp4",
            Path(path).parent.parent / f"reel-{date_default}.mp4",
            reel_dir / f"reel-{date_default}.mp4",
        ):
            if cand.is_file():
                reel_mp4 = cand
                break
    if not recorded_reel_sha:
        reasons.append(REEL_SHA_MISSING)
    elif reel_mp4 is None or not Path(reel_mp4).is_file():
        reasons.append(f"{REEL_SHA_MISMATCH}:recorded={recorded_reel_sha}:actual=MISSING")
    else:
        actual_reel = _sha256(Path(reel_mp4)).lower()
        if actual_reel != recorded_reel_sha:
            reasons.append(f"{REEL_SHA_MISMATCH}:recorded={recorded_reel_sha}:actual={actual_reel}")
    present_novels = set()
    for src in sources:
        if isinstance(src, dict):
            # The novel comes from the item id (e.g. "EN-tiktok"), never from a free-text label.
            novel = reel_source_novel(src)
            if novel:
                present_novels.add(novel)
    missing_novels = [n for n in REQUIRED_REEL_NOVELS if n not in present_novels]
    if missing_novels:
        reasons.append(f"{REEL_SOURCES_INCOMPLETE}:missing={','.join(missing_novels)}")
    checked: list[dict[str, Any]] = []
    for src in sources:
        if not isinstance(src, dict):
            reasons.append(REEL_PROVENANCE_MISSING)
            checked.append({"reasons": [REEL_PROVENANCE_MISSING]})
            continue
        item_id = str(src.get("item_id") or src.get("item") or "")
        sha = str(src.get("sha256") or "").strip().lower()
        src_pack = Path(src.get("pack") or pack_default)
        src_date = str(src.get("date") or date_default)
        entry: dict[str, Any] = {"item_id": item_id, "date": src_date, "sha256": sha, "pack": str(src_pack), "reasons": []}
        if not item_id or not sha:
            entry["reasons"].append(REEL_PROVENANCE_MISSING)
        elif is_rejected_clip_sha(sha):
            entry["reasons"].append(f"REJECTED_CLIP_SHA:{item_id}:{sha}:{rejected_clip_reason(sha)}")
        if not src_pack.is_dir():
            entry["reasons"].append(f"PACK_MISSING:{src_pack}")
        elif item_id and sha:
            # Approval-gated: postable_items() alone decides (no ungated validate_pack fallback).
            approved_postable = set(postable_items(src_pack) or [])
            if item_id not in approved_postable:
                status = (validate_pack(src_pack).get("itemStatus") or {}).get(item_id) or {}
                entry["reasons"].extend(status.get("reasons") or ["ITEM_NOT_POSTABLE"])
            # the live clip must still be the SHA this reel was built from
            from tools.daily_pack_build import _manifest_media, _read_json, clip_rels
            manifest = _read_json(src_pack / "manifest.json") or {}
            item = next((it for it in (manifest.get("items") or []) if isinstance(it, dict) and str(it.get("id")) == item_id), None)
            live_rels = clip_rels(item) if item else []
            live_shas: list[str] = []
            for rel in live_rels:
                clip_path = src_pack / rel
                live = sha256_file(clip_path).lower() if clip_path.is_file() else ""
                live_shas.append(live)
                if live and is_rejected_clip_sha(live):
                    entry["reasons"].append(f"REJECTED_CLIP_SHA:{item_id}:{rel}:{rejected_clip_reason(live)}")
            if not live_shas or sha not in live_shas:
                entry["reasons"].append(
                    f"REEL_SOURCE_SHA_MISMATCH:{item_id}:recorded={sha or 'EMPTY'}:live={','.join(live_shas) or 'EMPTY'}"
                )
        reasons.extend(entry["reasons"])
        checked.append(entry)
    return {"postable": not reasons, "reasons": reasons, "sources": checked, "result": str(path)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pack", help="cadence pack directory (read-only)")
    parser.add_argument("--out", help="output mp4 path (must be outside the pack)")
    parser.add_argument("--work", help="scratch directory (must be outside the pack)")
    parser.add_argument("--novels", default=None, help="comma-separated order; default rotates EN,HP,HA,SF by weekday")
    parser.add_argument("--xfade", type=float, default=DEFAULT_XFADE)
    parser.add_argument("--card", type=float, default=DEFAULT_CARD)
    parser.add_argument("--kb", type=float, default=DEFAULT_KB)
    parser.add_argument("--end-card", type=float, default=DEFAULT_END_CARD, dest="end_card")
    parser.add_argument("--no-boomerang", action="store_true")
    parser.add_argument("--brand", default="Azure Inkblade")
    parser.add_argument("--min-seconds", type=float, default=MIN_SECONDS)
    parser.add_argument("--max-seconds", type=float, default=MAX_SECONDS)
    parser.add_argument("--check", metavar="MP4", help="run the length/encode check on an existing reel and exit")
    parser.add_argument("--check-postable", metavar="REEL_DIR",
                        help="re-check a built reel's recorded source SHAs (reel-result.json); fail closed if sources are missing")
    parser.add_argument("--ffmpeg", default=None)
    parser.add_argument("--ffprobe", default=None)
    vo = parser.add_argument_group("opt-in Kokoro-82M CPU voiceover (default: silent anullsrc)")
    vo.add_argument("--vo-kokoro", action="store_true", help="synthesize narration with Kokoro-82M on CPU and mux it")
    vo.add_argument("--vo-voice", default="am_michael", help="Kokoro preset voice id (default am_michael)")
    vo.add_argument("--vo-speed", type=float, default=None,
                    help="speech speed multiplier applied to every segment; omit for the v2 per-segment pacing "
                         "(intro 1.08, beats 1.04, outro 1.05)")
    vo.add_argument("--vo-model-dir", default=None,
                    help="folder with kokoro-v1.0.onnx and voices-v1.0.bin (default: KOKORO_MODEL_DIR env, then local defaults)")
    vo.add_argument("--vo-script", default=None,
                    help="optional JSON override with intro, EN, HP, HA, SF, outro text")
    vo.add_argument("--vo-strict", dest="vo_strict", action="store_true", default=True,
                    help="fail closed with VO_UNAVAILABLE when VO cannot be built (default when --vo-kokoro is set)")
    vo.add_argument("--no-vo-strict", dest="vo_strict", action="store_false",
                    help="on a VO availability failure, fall back to the silent track and record vo_fallback_reason")
    args = parser.parse_args(argv)
    try:
        if args.check_postable:
            report = check_reel_postable(args.check_postable)
            print(json.dumps(report, indent=2))
            if not report.get("postable"):
                print("NOT postable: " + ",".join(report.get("reasons") or [REEL_PROVENANCE_MISSING]), file=sys.stderr)
            return EXIT_OK if report.get("postable") else EXIT_FAILED
        if args.check:
            report = check_reel(Path(args.check), ffmpeg=args.ffmpeg, ffprobe=args.ffprobe,
                                min_seconds=args.min_seconds, max_seconds=args.max_seconds)
            print(json.dumps(report, indent=2))
            return EXIT_OK if report["ok"] else EXIT_FAILED
        if not (args.pack and args.out and args.work):
            parser.error("give --pack, --out and --work (or --check / --check-postable)")
        vo_opts = (args.vo_voice != "am_michael" or args.vo_speed is not None or args.vo_model_dir
                   or args.vo_script or not args.vo_strict)
        if vo_opts and not args.vo_kokoro:
            parser.error("--vo-voice/--vo-speed/--vo-model-dir/--vo-script/--no-vo-strict require --vo-kokoro")
        novels = [p.strip() for p in args.novels.split(",") if p.strip()] if args.novels else None
        result = build_reel(
            Path(args.pack), Path(args.out), Path(args.work),
            novels=novels, brand=args.brand, xfade=args.xfade, card=args.card, kb=args.kb,
            end_card=args.end_card, boomerang=not args.no_boomerang,
            min_seconds=args.min_seconds, max_seconds=args.max_seconds,
            ffmpeg=args.ffmpeg, ffprobe=args.ffprobe,
            vo_kokoro=args.vo_kokoro, vo_voice=args.vo_voice, vo_speed=args.vo_speed,
            vo_model_dir=args.vo_model_dir, vo_script=args.vo_script, vo_strict=args.vo_strict,
        )
        print(json.dumps({k: result[k] for k in result if k != "check"} | {"check": result["check"]}, indent=2))
        return EXIT_OK
    except ReelIncomplete as exc:
        print(json.dumps(exc.report(), indent=2))
        print(f"{REEL_INCOMPLETE}: missing novels {','.join(exc.missing_novels)}; no reel written. {exc}", file=sys.stderr)
        return EXIT_INCOMPLETE
    except ReelError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())