#!/usr/bin/env python3
"""Rotating 9:16 weekly reel from a cadence pack (CPU / ffmpeg only).

Reads a pack READ-ONLY (manifest + media) and writes a 1080x1920 30 fps H.264
High 4.1 + silent AAC MP4. Music is never added. Output and scratch must sit
outside the pack. Input must be an approved pack or one that passes
validate_pack; missing or short media fails closed.

Spec: ComfyUI-Launch/video-rnd-20261203/REEL_SPEC.md
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from tools.daily_pack_build import read_approval, validate_pack
from tools.media_validity import MIN_SOCIAL_VIDEO_SECONDS

WIDTH, HEIGHT, FPS = 1080, 1920, 30
MIN_SECONDS, MAX_SECONDS = 60.0, 90.0
TARGET_MIN, TARGET_MAX = 65.0, 75.0
CLIP_MIN_SECONDS = MIN_SOCIAL_VIDEO_SECONDS
DEFAULT_NOVELS = ("EN", "HP", "HA", "SF")
DEFAULT_XFADE = 0.5
DEFAULT_CARD = 2.5
DEFAULT_KB = 4.5
DEFAULT_END_CARD = 4.0
CRF = 20
AUDIO_RATE = 48000
AUDIO_BITRATE = "128k"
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


class ReelError(Exception):
    """Fail-closed reel error; the message is safe to print."""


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
def collect_reel_inputs(pack: Path, novels: Sequence[str], *,
                        ffprobe: str | None = None,
                        probe: Callable[[Path], float | None] | None = None) -> dict[str, Any]:
    """Resolve and gate pack media. Raises ReelError on any fail-closed condition."""
    pack = Path(pack)
    if not pack.is_dir():
        raise ReelError(f"PACK_MISSING:{pack}")
    manifest = read_manifest(pack)
    usable, reasons, approval = pack_is_usable(pack, probe=probe)
    if not usable:
        raise ReelError("PACK_NOT_APPROVED_OR_VALIDATED:" + ",".join(reasons[:12]))
    items = tiktok_items(manifest)
    missing_novels = [n for n in novels if n not in items]
    if missing_novels:
        raise ReelError("TIKTOK_ITEM_MISSING:" + ",".join(missing_novels))
    media = pack / "media"
    if not media.is_dir():
        raise ReelError(f"MEDIA_DIR_MISSING:{media}")
    fp = ffprobe
    duration_fn = probe
    if duration_fn is None:
        if not fp:
            fp = resolve_bins()[1]
        duration_fn = lambda p, _fp=fp: probe_duration(_fp, p)  # noqa: E731

    collected: list[dict[str, Any]] = []
    for novel in novels:
        item = items[novel]
        status = str(item.get("status") or "").strip()
        if status in HOLD_STATUSES or (status and status not in READY_STATUSES):
            raise ReelError(f"TIKTOK_NOT_READY:{novel}:{status or 'EMPTY'}")
        blob = _text_blob(item)
        # Sidecars next to the presented clip (if any) also count.
        chapter = item.get("source_chapter")
        try:
            clip = pick_media(media, novel, chapter, "tiktok.mp4")
        except ReelError:
            raise
        for side in clip.parent.glob(clip.name + "*"):
            if side.suffix.lower() == ".json" or side.name.endswith(".json"):
                try:
                    blob += "\n" + side.read_text(encoding="utf-8", errors="replace").lower()
                except OSError:
                    pass
        if _looks_like_svd(blob) and not _looks_like_wan(blob):
            raise ReelError(f"SVD_CLIP_REFUSED:{novel}")
        if _looks_like_svd(blob) and "social_ready" not in blob and "wan" not in blob:
            raise ReelError(f"SVD_CLIP_REFUSED:{novel}")
        still = pick_media(media, novel, chapter, "still.png")
        vertical = pick_media(media, novel, chapter, "tiktok.png")
        seconds = duration_fn(clip)
        if seconds is None or seconds < CLIP_MIN_SECONDS:
            raise ReelError(f"CLIP_TOO_SHORT:{novel}:{clip.name}:{seconds}")
        collected.append({
            "novel": novel,
            "name": NOVEL_NAMES.get(novel, novel),
            "chapter": chapter,
            "item_id": item.get("id"),
            "clip": clip,
            "still": still,
            "tiktok_png": vertical,
            "clip_seconds": float(seconds),
        })
    return {
        "pack": pack,
        "manifest": manifest,
        "date": pack_date_of(pack, manifest),
        "novels": list(novels),
        "approval": approval,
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


def write_label_png(out: Path, text: str) -> Path:
    img = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _font(FONT_BOLD, 54)
    band_top = HEIGHT - 330
    for i in range(170):
        alpha = int(150 * i / 170)
        draw.line([(0, band_top + i), (WIDTH, band_top + i)], fill=(0, 0, 0, alpha))
    draw.rectangle([0, band_top + 170, WIDTH, HEIGHT], fill=(0, 0, 0, 150))
    tw = draw.textlength(text, font=font)
    # Prototype uses HEIGHT-230. Spec suggests considering y≈1500 so TikTok UI does not cover the label.
    draw.text(((WIDTH - tw) / 2, HEIGHT - 230), text, font=font, fill=(245, 228, 170, 255),
              stroke_width=3, stroke_fill=(0, 0, 0, 255))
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
def stitch_shots(ffmpeg: str, ffprobe: str, shots: Sequence[Path], out: Path, *, xfade: float) -> tuple[Path, float, float]:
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
               check_freeze: bool = True) -> dict[str, Any]:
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
    _, planned, _duration = stitch_shots(ff, fp, shots, out, xfade=xfade)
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
    }
    (work / "reel-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    if not report["ok"]:
        raise ReelError("REEL_INVALID:" + ",".join(report["reasons"]))
    return result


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
    parser.add_argument("--ffmpeg", default=None)
    parser.add_argument("--ffprobe", default=None)
    args = parser.parse_args(argv)
    try:
        if args.check:
            report = check_reel(Path(args.check), ffmpeg=args.ffmpeg, ffprobe=args.ffprobe,
                                min_seconds=args.min_seconds, max_seconds=args.max_seconds)
            print(json.dumps(report, indent=2))
            return EXIT_OK if report["ok"] else EXIT_FAILED
        if not (args.pack and args.out and args.work):
            parser.error("give --pack, --out and --work (or --check)")
        novels = [p.strip() for p in args.novels.split(",") if p.strip()] if args.novels else None
        result = build_reel(
            Path(args.pack), Path(args.out), Path(args.work),
            novels=novels, brand=args.brand, xfade=args.xfade, card=args.card, kb=args.kb,
            end_card=args.end_card, boomerang=not args.no_boomerang,
            min_seconds=args.min_seconds, max_seconds=args.max_seconds,
            ffmpeg=args.ffmpeg, ffprobe=args.ffprobe,
        )
        print(json.dumps({k: result[k] for k in result if k != "check"} | {"check": result["check"]}, indent=2))
        return EXIT_OK
    except ReelError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())