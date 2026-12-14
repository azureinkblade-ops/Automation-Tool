from __future__ import annotations

import json
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

from tools import build_rotating_reel as reel
from tools import reel_kokoro_vo as vo

ROOT = Path(__file__).resolve().parents[1]
TITLES = reel.NOVEL_NAMES
ORDER = ["EN", "HP", "HA", "SF"]
CHAPTERS = {"EN": 127, "HP": 139, "HA": 84, "SF": 117}
# Production-like layout: intro card 2.5, per novel card 2.5 / wan 6.0 / still 4.5 / tiktok 4.5, end card 4.0.
PROD_DURS = [2.5] + [2.5, 6.0, 4.5, 4.5] * 4 + [4.0]
SPEECH = {"intro": 2.35, "beat1": 5.5, "beat2": 2.6, "outro": 4.0}


def fake_synth(lengths=None, calls=None):
    lengths = lengths or SPEECH

    def synth(text, speed):
        if calls is not None:
            calls.append((text, speed))
        if text.startswith(("Azure", "Four")) or "new chapters" in text:
            kind = "intro"
        elif "Link in bio" in text or text.startswith("Read the next"):
            kind = "outro"
        else:
            kind = None
        n = None
        if kind:
            n = lengths[kind]
        return text, n
    return synth


class ScriptedSynth:
    """Returns a tone of a fixed duration per segment kind, inferred from call order."""

    def __init__(self, lengths=None, order=ORDER):
        self.lengths = dict(SPEECH, **(lengths or {}))
        self.kinds = ["intro"] + [k for _ in order for k in ("beat1", "beat2")] + ["outro"]
        self.calls: list[tuple[str, float]] = []

    def __call__(self, text, speed):
        kind = self.kinds[len(self.calls)]
        self.calls.append((text, speed))
        n = int(round(self.lengths[kind] * vo.VO_SAMPLE_RATE))
        return (0.3 * np.sin(np.arange(n) * 0.05)).astype(np.float32)


def segments_with_durs(order=ORDER, lengths=None):
    lengths = dict(SPEECH, **(lengths or {}))
    segs = vo.build_vo_script(order, CHAPTERS, TITLES)
    for s in segs:
        s["dur_s"] = lengths[s["kind"]]
    return segs


# ---------------------------------------------------------------- lexicon / script

@pytest.mark.parametrize("src,dst", [
    ("fading qi", "fading chee"),
    ("Qi flows", "Chee flows"),
    ("Jarek forges", "Jair-ek forges"),
    ("Liang fights", "Lee-ahng fights"),
    ("Kael Veyra", "Kale Veyra"),
    ("Azure Inkblade. Four", "Azure, Ink-blade. Four"),
])
def test_lexicon_replacements(src, dst):
    assert vo.apply_lexicon(src) == dst


def test_lexicon_respects_word_boundaries():
    assert vo.apply_lexicon("qigong Liangx Jareks Kaelith") == "qigong Liangx Jareks Kaelith"


def test_default_script_uses_canonical_card_titles_and_two_beats():
    segs = vo.build_vo_script(ORDER, CHAPTERS, TITLES)
    labels = [s["label"] for s in segs]
    assert labels == ["intro", "EN_beat1", "EN_beat2", "HP_beat1", "HP_beat2", "HA_beat1", "HA_beat2",
                      "SF_beat1", "SF_beat2", "outro"]
    text = {s["label"]: s["text"] for s in segs}
    assert text["HP_beat1"].startswith("The Hundredfold Path. Chapter 139.")
    assert text["HA_beat1"].startswith("Heavenly Ascension System. Chapter 84.")
    assert text["SF_beat2"] == "Past the threshold, just the tempered survive."
    assert "sects" not in " ".join(text.values())
    assert text["outro"].endswith("Link in bio.")


def test_script_follows_rotated_novel_order():
    order = reel.rotate_novels(__import__("datetime").date(2026, 12, 16))  # Wednesday
    assert order[0] != "EN"
    segs = vo.build_vo_script(order, CHAPTERS, TITLES)
    assert [s["novel"] for s in segs if s["kind"] == "beat1"] == order


def test_script_override_json(tmp_path):
    p = tmp_path / "vo.json"
    p.write_text(json.dumps({"intro": "Hello.", "SF": {"beat2": "Custom beat."}, "EN": "Only one EN line."}))
    ov = vo.load_script_override(p)
    segs = vo.build_vo_script(ORDER, CHAPTERS, TITLES, ov)
    labels = [s["label"] for s in segs]
    assert "EN_beat2" not in labels and "SF_beat2" in labels
    assert segs[0]["text"] == "Hello."
    assert next(s for s in segs if s["label"] == "SF_beat2")["text"] == "Custom beat."


def test_missing_or_invalid_script_fails_closed(tmp_path):
    with pytest.raises(vo.VoUnavailable, match="VO_UNAVAILABLE:script_missing"):
        vo.load_script_override(tmp_path / "nope.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(vo.VoUnavailable, match="VO_UNAVAILABLE:script_unreadable"):
        vo.load_script_override(bad)
    unk = tmp_path / "unk.json"
    unk.write_text(json.dumps({"XX": "hi"}))
    with pytest.raises(vo.VoUnavailable, match="unknown_keys=XX"):
        vo.load_script_override(unk)


# ---------------------------------------------------------------- timeline

def test_sequential_timeline_no_overlap_min_gap_and_tail_pad():
    off = vo.shot_offsets(PROD_DURS, 0.5)
    dur = vo.planned_duration(PROD_DURS, 0.5)
    placed = vo.plan_timeline(segments_with_durs(), off, dur, 4, 0.5)
    assert len(placed) == 10
    for prev, cur in zip(placed, placed[1:]):
        assert cur["start_s"] >= prev["end_s"] + vo.MIN_GAP - 1e-6
    outro = placed[-1]
    assert outro["label"] == "outro"
    assert dur - outro["end_s"] >= vo.TAIL_PAD - 1e-6
    assert placed[0]["end_s"] - placed[0]["start_s"] <= vo.INTRO_MAX_SECONDS
    # beat 2 sits over the still / comic-page part of its block
    for k, novel in enumerate(ORDER):
        b2 = next(p for p in placed if p["label"] == f"{novel}_beat2")
        assert b2["start_s"] >= off[3 + 4 * k] - 1e-6 or b2["start_s"] >= off[2 + 4 * k]


def test_cursor_pushes_late_segments_instead_of_overlapping():
    # A long beat1 pushes beat2 later via the cursor rather than overlapping it.
    segs = segments_with_durs(lengths={"beat1": 8.0})
    off = vo.shot_offsets(PROD_DURS, 0.5)
    dur = vo.planned_duration(PROD_DURS, 0.5)
    placed = vo.plan_timeline(segs, off, dur, 4, 0.5)
    for prev, cur in zip(placed, placed[1:]):
        assert cur["start_s"] >= prev["end_s"] + vo.MIN_GAP - 1e-6


def test_segment_overflow_when_block_too_small():
    segs = segments_with_durs(lengths={"beat1": 9.0, "beat2": 6.0})
    off = vo.shot_offsets(PROD_DURS, 0.5)
    dur = vo.planned_duration(PROD_DURS, 0.5)
    with pytest.raises(vo.VoError, match="SEGMENT_OVERFLOW"):
        vo.plan_timeline(segs, off, dur, 4, 0.5)


def test_intro_longer_than_2_5s_rejected():
    segs = segments_with_durs(lengths={"intro": 2.8})
    off = vo.shot_offsets(PROD_DURS, 0.5)
    with pytest.raises(vo.VoError, match="INTRO_TOO_LONG"):
        vo.plan_timeline(segs, off, vo.planned_duration(PROD_DURS, 0.5), 4, 0.5)


def test_tail_clip_when_outro_cannot_keep_tail_pad():
    # Last novel beats run long, so the cursor pushes the right-aligned outro into the tail pad.
    segs = segments_with_durs()
    for s in segs:
        if s["novel"] == "SF":
            s["dur_s"] = 6.6 if s["kind"] == "beat1" else 7.3
    segs[-1]["dur_s"] = 4.0
    off = vo.shot_offsets(PROD_DURS, 0.5)
    dur = vo.planned_duration(PROD_DURS, 0.5)
    with pytest.raises(vo.VoError, match="TAIL_CLIP"):
        vo.plan_timeline(segs, off, dur, 4, 0.5)


def test_tail_clip_when_outro_longer_than_end_card():
    segs = segments_with_durs(lengths={"outro": 30.0})
    off = vo.shot_offsets(PROD_DURS, 0.5)
    with pytest.raises(vo.VoError, match="(TAIL_CLIP|VO_OVERLAP)"):
        vo.plan_timeline(segs, off, vo.planned_duration(PROD_DURS, 0.5), 4, 0.5)


def test_assemble_timeline_assigns_slices_and_writes_wav(tmp_path):
    off = vo.shot_offsets(PROD_DURS, 0.5)
    dur = vo.planned_duration(PROD_DURS, 0.5)
    placed = vo.plan_timeline(segments_with_durs(), off, dur, 4, 0.5)
    samples = {p["label"]: np.full(int(round(p["dur_s"] * vo.VO_SAMPLE_RATE)), 0.5, np.float32) for p in placed}
    tl = vo.assemble_timeline(placed, samples, dur)
    assert len(tl) == int(np.ceil(dur * vo.VO_SAMPLE_RATE))
    assert float(np.max(np.abs(tl))) <= 0.5 + 1e-6  # assignment, not additive
    gap_mid = int(((placed[0]["end_s"] + placed[1]["start_s"]) / 2) * vo.VO_SAMPLE_RATE)
    assert tl[gap_mid] == 0.0
    wav = tmp_path / "vo.wav"
    vo.write_wav(wav, tl)
    with wave.open(str(wav)) as h:
        assert h.getframerate() == 24000 and h.getnchannels() == 1


# ---------------------------------------------------------------- render_voiceover

def test_render_voiceover_with_mock_synth_records_metadata(tmp_path):
    synth = ScriptedSynth()
    meta = vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                               titles=TITLES, synth=synth)
    assert (tmp_path / "vo.wav").is_file()
    assert meta["vo_mode"] == "kokoro_cpu" and meta["vo_voice"] == "am_michael"
    assert meta["vo_tail_pad_s"] >= 0.35 - 1e-6
    assert meta["vo_min_gap_s"] >= 0.25 - 1e-6
    spoken = [c[0] for c in synth.calls]
    assert spoken[0] == "Azure, Ink-blade. Four new chapters."
    joined = " ".join(spoken)
    assert "chee" in joined and "Jair-ek" in joined and "Lee-ahng" in joined and "Kale" in joined
    assert " qi" not in joined and "Jarek" not in joined


def test_render_voiceover_missing_model_dir_fails_closed(tmp_path):
    with pytest.raises(vo.VoUnavailable, match="VO_UNAVAILABLE:model_missing"):
        vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                            titles=TITLES, model_dir=tmp_path / "no-models")


def test_render_voiceover_missing_dependency_fails_closed(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    (models / vo.MODEL_FILE).write_bytes(b"x")
    (models / vo.VOICES_FILE).write_bytes(b"x")
    monkeypatch.setitem(sys.modules, "kokoro_onnx", None)  # import kokoro_onnx -> ImportError
    with pytest.raises(vo.VoUnavailable, match="VO_UNAVAILABLE:dependency_missing"):
        vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                            titles=TITLES, model_dir=models)


# ---------------------------------------------------------------- stitch_shots command assembly

def capture_stitch(monkeypatch, tmp_path, audio_wav=None):
    cmds = []
    monkeypatch.setattr(reel, "probe_duration", lambda fp, p: 3.0)
    monkeypatch.setattr(reel, "_run", lambda cmd, timeout=None: cmds.append(list(cmd)))
    shots = [tmp_path / f"s{i}.mp4" for i in range(4)]
    kwargs = {} if audio_wav is None else {"audio_wav": audio_wav}
    reel.stitch_shots("ffmpeg", "ffprobe", shots, tmp_path / "out.mp4", xfade=0.5, **kwargs)
    return cmds[0]


def test_stitch_default_command_is_unchanged_silent_anullsrc(monkeypatch, tmp_path):
    cmd = capture_stitch(monkeypatch, tmp_path)
    shots = [str(tmp_path / f"s{i}.mp4") for i in range(4)]
    planned = 3.0 * 4 - 0.5 * 3
    filters = []
    prev, offset = "0:v", 0.0
    for index in range(1, 4):
        offset += 3.0 - 0.5
        filters.append(f"[{prev}][{index}:v]xfade=transition=fade:duration=0.5:offset={offset:.3f}[x{index}]")
        prev = f"x{index}"
    filters.append(f"[{prev}]format=yuv420p[v]")
    expected = ["ffmpeg", "-y"] + sum((["-i", s] for s in shots), []) + [
        "-f", "lavfi", "-t", f"{planned:.3f}", "-i", "anullsrc=r=48000:cl=stereo",
        "-filter_complex", ";".join(filters),
        "-map", "[v]", "-map", "4:a",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-pix_fmt", "yuv420p", "-r", "30",
        "-profile:v", "high", "-level", "4.1", "-movflags", "+faststart",
        "-c:a", "aac", "-b:a", "128k", "-shortest",
        str(tmp_path / "out.mp4"),
    ]
    assert cmd == expected
    assert "loudnorm" not in " ".join(cmd)


def test_stitch_with_audio_wav_uses_loudnorm_chain(monkeypatch, tmp_path):
    wav = tmp_path / "vo.wav"
    wav.write_bytes(b"RIFF")
    cmd = capture_stitch(monkeypatch, tmp_path, audio_wav=wav)
    joined = " ".join(cmd)
    assert "anullsrc" not in joined
    assert cmd[cmd.index(str(wav)) - 1] == "-i"
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert fc.endswith("[4:a]loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo[a]")
    assert cmd[cmd.index("-map") + 1] == "[v]"
    maps = [cmd[i + 1] for i, c in enumerate(cmd) if c == "-map"]
    assert maps == ["[v]", "[a]"]
    assert cmd[cmd.index("-c:a") + 1] == "aac" and cmd[cmd.index("-ar") + 1] == "48000"
    assert "-shortest" in cmd


def test_stitch_with_missing_audio_wav_fails(monkeypatch, tmp_path):
    with pytest.raises(reel.ReelError, match="VO_WAV_MISSING"):
        capture_stitch(monkeypatch, tmp_path, audio_wav=tmp_path / "missing.wav")


# ---------------------------------------------------------------- default path never touches Kokoro

def test_default_import_and_cli_do_not_import_kokoro():
    code = (
        "import sys; sys.modules['kokoro_onnx'] = None\n"
        "import tools.build_rotating_reel as r, tools.reel_kokoro_vo as v\n"
        "assert 'kokoro_onnx' not in [k for k, m in sys.modules.items() if m is not None]\n"
        "try:\n"
        "    r.main(['--help'])\n"
        "except SystemExit as e:\n"
        "    assert e.code == 0\n"
        "print('NO_KOKORO_IMPORT')\n"
    )
    res = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "NO_KOKORO_IMPORT" in res.stdout
    assert "--vo-kokoro" in res.stdout


def test_vo_options_without_vo_kokoro_are_rejected(capsys):
    with pytest.raises(SystemExit):
        reel.main(["--pack", "p", "--out", "o", "--work", "w", "--vo-voice", "af_bella"])
    assert "require --vo-kokoro" in capsys.readouterr().err


def test_build_reel_default_does_not_call_vo(monkeypatch, tmp_path):
    import tools.reel_kokoro_vo as vomod
    called = []
    monkeypatch.setattr(vomod, "render_voiceover", lambda *a, **k: called.append(1))
    seen = {}

    def fake_collect(pack, order, ffprobe=None, probe=None):
        return {"items": [], "approval": None}

    monkeypatch.setattr(reel, "collect_reel_inputs", fake_collect)
    monkeypatch.setattr(reel, "read_manifest", lambda p: {"targetDate": "2026-12-07"})
    monkeypatch.setattr(reel, "resolve_bins", lambda a=None, b=None: ("ffmpeg", "ffprobe"))
    monkeypatch.setattr(reel, "render_shots", lambda *a, **k: [tmp_path / "a.mp4", tmp_path / "b.mp4"])

    def fake_stitch(ff, fp, shots, out, *, xfade, audio_wav=None):
        seen["audio_wav"] = audio_wav
        Path(out).write_bytes(b"mp4")
        return out, 1.0, 1.0

    monkeypatch.setattr(reel, "stitch_shots", fake_stitch)
    monkeypatch.setattr(reel, "check_reel", lambda *a, **k: {"ok": True, "duration": 1.0})
    pack = tmp_path / "pack"
    pack.mkdir()
    result = reel.build_reel(pack, tmp_path / "o" / "r.mp4", tmp_path / "o" / "w")
    assert seen["audio_wav"] is None and not called
    assert not any(k.startswith("vo_") for k in result)
    stored = json.loads((tmp_path / "o" / "w" / "reel-result.json").read_text())
    assert not any(k.startswith("vo_") for k in stored)


def _stub_build(monkeypatch, tmp_path, seen):
    items = [{"novel": n, "chapter": CHAPTERS[n], "item_id": f"{n}-tiktok", "clip": tmp_path / f"{n}.mp4", "clip_sha256": "0" * 64} for n in ORDER]
    monkeypatch.setattr(reel, "collect_reel_inputs", lambda pack, order, ffprobe=None, probe=None: {"items": items, "approval": None})
    monkeypatch.setattr(reel, "read_manifest", lambda p: {"targetDate": "2026-12-07"})
    monkeypatch.setattr(reel, "resolve_bins", lambda a=None, b=None: ("ffmpeg", "ffprobe"))
    shots = [tmp_path / f"s{i}.mp4" for i in range(18)]
    monkeypatch.setattr(reel, "render_shots", lambda *a, **k: shots)
    monkeypatch.setattr(reel, "probe_duration", lambda fp, p: PROD_DURS[shots.index(Path(p))])

    def fake_stitch(ff, fp, shots, out, *, xfade, audio_wav=None):
        seen["audio_wav"] = audio_wav
        Path(out).write_bytes(b"mp4")
        return out, 68.0, 68.0

    monkeypatch.setattr(reel, "stitch_shots", fake_stitch)
    monkeypatch.setattr(reel, "check_reel", lambda *a, **k: {"ok": True, "duration": 68.0})
    pack = tmp_path / "pack"
    pack.mkdir(exist_ok=True)
    return pack


def test_build_reel_vo_kokoro_passes_wav_and_records_metadata(monkeypatch, tmp_path):
    seen = {}
    pack = _stub_build(monkeypatch, tmp_path, seen)
    result = reel.build_reel(pack, tmp_path / "o" / "r.mp4", tmp_path / "o" / "w",
                             vo_kokoro=True, vo_synth=ScriptedSynth())
    assert seen["audio_wav"] == tmp_path / "o" / "w" / "vo_kokoro.wav"
    assert Path(seen["audio_wav"]).is_file()
    stored = json.loads((tmp_path / "o" / "w" / "reel-result.json").read_text())
    assert stored["vo_mode"] == "kokoro_cpu" and stored["vo_enabled"] is True
    assert result["vo_tail_pad_s"] >= 0.35 - 1e-6


def test_build_reel_vo_strict_fails_closed_without_dependency(monkeypatch, tmp_path):
    seen = {}
    pack = _stub_build(monkeypatch, tmp_path, seen)
    monkeypatch.setitem(sys.modules, "kokoro_onnx", None)
    with pytest.raises(reel.ReelError, match="VO_UNAVAILABLE"):
        reel.build_reel(pack, tmp_path / "o" / "r.mp4", tmp_path / "o" / "w",
                        vo_kokoro=True, vo_model_dir=tmp_path / "missing", vo_strict=True)
    assert "audio_wav" not in seen  # never stitched, nothing written
    assert not (tmp_path / "o" / "r.mp4").exists()


def test_build_reel_vo_tail_clip_fails_even_when_not_strict(monkeypatch, tmp_path):
    seen = {}
    pack = _stub_build(monkeypatch, tmp_path, seen)
    with pytest.raises(reel.ReelError, match="TAIL_CLIP"):
        reel.build_reel(pack, tmp_path / "o" / "r.mp4", tmp_path / "o" / "w",
                        vo_kokoro=True, vo_strict=False, vo_synth=ScriptedSynth({"outro": 30.0}))
    assert "audio_wav" not in seen


def test_build_reel_vo_not_strict_falls_back_to_silent_on_unavailable(monkeypatch, tmp_path):
    seen = {}
    pack = _stub_build(monkeypatch, tmp_path, seen)
    result = reel.build_reel(pack, tmp_path / "o" / "r.mp4", tmp_path / "o" / "w",
                             vo_kokoro=True, vo_strict=False, vo_model_dir=tmp_path / "missing")
    assert seen["audio_wav"] is None
    assert result["vo_mode"] == "silent" and result["vo_fallback_reason"].startswith("VO_UNAVAILABLE")


def test_cli_vo_strict_missing_model_exits_nonzero(monkeypatch, tmp_path, capsys):
    seen = {}
    pack = _stub_build(monkeypatch, tmp_path, seen)
    rc = reel.main(["--pack", str(pack), "--out", str(tmp_path / "o" / "r.mp4"), "--work", str(tmp_path / "o" / "w"),
                    "--vo-kokoro", "--vo-strict", "--vo-model-dir", str(tmp_path / "missing")])
    assert rc == reel.EXIT_FAILED
    assert "VO_UNAVAILABLE" in capsys.readouterr().err


# ---------------------------------------------------------------- Social script fixes + promo-only sect lexicon

def test_social_script_line_fixes():
    text = {s["label"]: s["text"] for s in vo.build_vo_script(ORDER, CHAPTERS, TITLES)}
    assert text["SF_beat2"] == "Past the threshold, just the tempered survive."
    assert text["HA_beat2"].endswith("As the system awakens, the old hidden clans start to notice.")
    assert "Only" not in text["SF_beat2"]


def test_base_lexicon_leaves_sect_unchanged_and_promo_lexicon_rewrites_it():
    # "sect" is canon vocabulary in Eternal Nexus: the shared base lexicon must not rename it.
    assert vo.apply_lexicon("The sect leader bows.") == "The sect leader bows."
    assert vo.apply_lexicon("old hidden sects") == "old hidden sects"
    assert not any("sect" in pattern for pattern, _ in vo.PRONUNCIATION_LEXICON)
    # The rotating-reel promo path rewrites sects/sect, whole-word and case-aware.
    assert vo.apply_promo_lexicon("the old hidden sects start to notice") == "the old hidden clans start to notice"
    assert vo.apply_promo_lexicon("The Sect Leader and SECTS") == "The Clan Leader and CLANS"
    assert vo.apply_promo_lexicon("sectarian dissection sectsfoo") == "sectarian dissection sectsfoo"
    # Promo path still applies the shared base lexicon.
    assert vo.apply_promo_lexicon("fading qi, sect") == "fading chee, clan"


def test_render_voiceover_uses_promo_lexicon_for_custom_script(tmp_path):
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"EN": {"beat2": "The sect leader gathers the sects."}}), encoding="utf-8")
    synth = ScriptedSynth()
    vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                        titles=TITLES, synth=synth, script=script)
    spoken = " ".join(c[0] for c in synth.calls)
    assert "The clan leader gathers the clans." in spoken
    assert "sect" not in spoken.lower()


# ---------------------------------------------------------------- --vo-speed None default vs explicit uniform

def test_default_speed_uses_v2_per_segment_speeds(tmp_path):
    synth = ScriptedSynth()
    meta = vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                               titles=TITLES, synth=synth)
    got = [c[1] for c in synth.calls]
    assert got[0] == 1.08 and got[-1] == 1.05 and set(got[1:-1]) == {1.04}
    assert meta["vo_speed"] is None and meta["vo_speed_mode"] == "per_segment_v2"
    eff = meta["vo_effective_speeds"]
    assert eff["intro"] == 1.08 and eff["outro"] == 1.05 and eff["EN_beat1"] == 1.04 and eff["SF_beat2"] == 1.04


@pytest.mark.parametrize("speed", [1.02, 1.1])
def test_explicit_speed_including_1_02_is_uniform(tmp_path, speed):
    synth = ScriptedSynth()
    meta = vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                               titles=TITLES, synth=synth, speed=speed)
    assert {c[1] for c in synth.calls} == {speed}
    assert meta["vo_speed"] == speed and meta["vo_speed_mode"] == "uniform"
    assert set(meta["vo_effective_speeds"].values()) == {speed}
    assert len(meta["vo_effective_speeds"]) == 10


def test_build_reel_records_effective_speeds_for_explicit_1_02(monkeypatch, tmp_path):
    seen = {}
    pack = _stub_build(monkeypatch, tmp_path, seen)
    synth = ScriptedSynth()
    reel.build_reel(pack, tmp_path / "o" / "r.mp4", tmp_path / "o" / "w",
                    vo_kokoro=True, vo_synth=synth, vo_speed=1.02)
    stored = json.loads((tmp_path / "o" / "w" / "reel-result.json").read_text())
    assert stored["vo_speed_mode"] == "uniform"
    assert set(stored["vo_effective_speeds"].values()) == {1.02}
    assert {c[1] for c in synth.calls} == {1.02}


def test_cli_explicit_vo_speed_1_02_without_vo_kokoro_is_rejected(capsys):
    with pytest.raises(SystemExit):
        reel.main(["--pack", "p", "--out", "o", "--work", "w", "--vo-speed", "1.02"])
    assert "require --vo-kokoro" in capsys.readouterr().err


def test_cli_explicit_vo_speed_reaches_render_and_default_is_none(monkeypatch, tmp_path):
    seen = {}
    pack = _stub_build(monkeypatch, tmp_path, seen)
    import tools.reel_kokoro_vo as vomod
    got = []
    real = vomod.render_voiceover

    def spy(*a, **k):
        got.append(k.get("speed", "missing"))
        return real(*a, **k)

    monkeypatch.setattr(vomod, "render_voiceover", spy)
    monkeypatch.setattr(vomod, "load_kokoro_synth", lambda *a, **k: (ScriptedSynth(), {"model_dir": None, "model_sha256": None}))
    base = ["--pack", str(pack), "--out", str(tmp_path / "o" / "r.mp4"), "--work", str(tmp_path / "o" / "w"), "--vo-kokoro"]
    assert reel.main(base) == reel.EXIT_OK
    assert reel.main(base + ["--vo-speed", "1.02"]) == reel.EXIT_OK
    assert got == [None, 1.02]
    stored = json.loads((tmp_path / "o" / "w" / "reel-result.json").read_text())
    assert stored["vo_speed_mode"] == "uniform" and set(stored["vo_effective_speeds"].values()) == {1.02}


# ---------------------------------------------------------------- invalid --vo-voice -> VO_UNAVAILABLE:VOICE

class _FakeKokoro:
    voices_available = ["am_michael", "af_bella"]
    expose_get_voices = True

    def __init__(self, model, voices):
        pass

    def get_voices(self):
        if not self.expose_get_voices:
            raise AttributeError("no list")
        return list(self.voices_available)

    def create(self, text, voice, speed, lang):
        if voice not in self.voices_available:
            raise ValueError(f"Voice {voice} not found in available voices")
        return np.zeros(2400, dtype=np.float32), 24000


def _fake_kokoro_module(monkeypatch, cls):
    import types
    mod = types.ModuleType("kokoro_onnx")
    mod.Kokoro = cls
    monkeypatch.setitem(sys.modules, "kokoro_onnx", mod)
    monkeypatch.setitem(sys.modules, "numpy", np)


def _model_dir(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    (models / vo.MODEL_FILE).write_bytes(b"x")
    (models / vo.VOICES_FILE).write_bytes(b"x")
    return models


@pytest.mark.parametrize("expose", [True, False])
def test_invalid_voice_becomes_vo_unavailable_voice(tmp_path, monkeypatch, expose):
    cls = type("K", (_FakeKokoro,), {"expose_get_voices": expose})
    _fake_kokoro_module(monkeypatch, cls)
    with pytest.raises(vo.VoUnavailable) as ei:
        vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                            titles=TITLES, model_dir=_model_dir(tmp_path), voice="am_michal")
    assert str(ei.value) == "VO_UNAVAILABLE:VOICE:am_michal"


def test_valid_voice_with_fake_kokoro_renders(tmp_path, monkeypatch):
    _fake_kokoro_module(monkeypatch, _FakeKokoro)
    meta = vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                               titles=TITLES, model_dir=_model_dir(tmp_path), voice="af_bella")
    assert meta["vo_voice"] == "af_bella" and (tmp_path / "vo.wav").is_file()


def test_synthesis_error_unrelated_to_voice_is_not_labelled_voice(tmp_path, monkeypatch):
    class Boom(_FakeKokoro):
        def create(self, text, voice, speed, lang):
            raise RuntimeError("onnx exploded")

    _fake_kokoro_module(monkeypatch, Boom)
    with pytest.raises(vo.VoUnavailable, match="VO_UNAVAILABLE:synthesis_failed:RuntimeError"):
        vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                            titles=TITLES, model_dir=_model_dir(tmp_path), voice="am_michael")


def test_synthesis_runtime_error_mentioning_voice_is_synthesis_failed(tmp_path, monkeypatch):
    class Boom(_FakeKokoro):
        def create(self, text, voice, speed, lang):
            raise RuntimeError("voice encoder OOM")

    _fake_kokoro_module(monkeypatch, Boom)
    with pytest.raises(vo.VoUnavailable) as ei:
        vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                            titles=TITLES, model_dir=_model_dir(tmp_path), voice="am_michael")
    assert str(ei.value).startswith("VO_UNAVAILABLE:synthesis_failed:RuntimeError")
    assert "VOICE" not in str(ei.value)


def test_value_error_mentioning_voice_but_not_voice_id_is_synthesis_failed(tmp_path, monkeypatch):
    class Boom(_FakeKokoro):
        def create(self, text, voice, speed, lang):
            raise ValueError("voice style tensor has wrong shape")

    _fake_kokoro_module(monkeypatch, Boom)
    with pytest.raises(vo.VoUnavailable, match="VO_UNAVAILABLE:synthesis_failed:ValueError"):
        vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                            titles=TITLES, model_dir=_model_dir(tmp_path), voice="am_michael")


def test_key_error_naming_requested_voice_is_labelled_voice(tmp_path, monkeypatch):
    class Missing(_FakeKokoro):
        expose_get_voices = False

        def create(self, text, voice, speed, lang):
            raise KeyError("am_typo")

    _fake_kokoro_module(monkeypatch, Missing)
    with pytest.raises(vo.VoUnavailable) as ei:
        vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                            titles=TITLES, model_dir=_model_dir(tmp_path), voice="am_typo")
    assert str(ei.value) == "VO_UNAVAILABLE:VOICE:am_typo"


def test_key_error_not_naming_requested_voice_is_synthesis_failed(tmp_path, monkeypatch):
    class Missing(_FakeKokoro):
        def create(self, text, voice, speed, lang):
            raise KeyError("input_ids")

    _fake_kokoro_module(monkeypatch, Missing)
    with pytest.raises(vo.VoUnavailable, match="VO_UNAVAILABLE:synthesis_failed:KeyError"):
        vo.render_voiceover(tmp_path / "vo.wav", durs=PROD_DURS, xfade=0.5, order=ORDER, chapters=CHAPTERS,
                            titles=TITLES, model_dir=_model_dir(tmp_path), voice="am_michael")


@pytest.mark.parametrize("strict", [True, False])
def test_build_reel_invalid_voice_strict_fails_closed_not_strict_falls_back(monkeypatch, tmp_path, strict):
    seen = {}
    pack = _stub_build(monkeypatch, tmp_path, seen)
    _fake_kokoro_module(monkeypatch, _FakeKokoro)
    models = _model_dir(tmp_path)
    kwargs = dict(vo_kokoro=True, vo_voice="no_such_voice", vo_model_dir=models, vo_strict=strict)
    if strict:
        with pytest.raises(reel.ReelError, match="VO_UNAVAILABLE:VOICE:no_such_voice"):
            reel.build_reel(pack, tmp_path / "o" / "r.mp4", tmp_path / "o" / "w", **kwargs)
        assert "audio_wav" not in seen
        assert not (tmp_path / "o" / "r.mp4").exists()
    else:
        result = reel.build_reel(pack, tmp_path / "o" / "r.mp4", tmp_path / "o" / "w", **kwargs)
        assert seen["audio_wav"] is None
        assert result["vo_mode"] == "silent"
        assert result["vo_fallback_reason"] == "VO_UNAVAILABLE:VOICE:no_such_voice"
