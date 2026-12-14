"""Mocked, fast tests for tools/build_comic_episode.py (CPU only; GPU backends are fakes, Kokoro is a fake synth)."""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from tools import build_comic_episode as bce
from tools import comic_episode_gpu as gpu
from tools import comic_episode_script as ces
from tools import reel_kokoro_vo as vo

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "comic_episode"
REAL_SCRIPT = FIX / "EN-pilot-script.json"
PRON = FIX / "EN-pilot-pronunciation.json"
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


# ---------------------------------------------------------------- helpers

def load_real() -> dict:
    return json.loads(REAL_SCRIPT.read_text(encoding="utf-8"))


def fixed_real() -> dict:
    """Writer's current script (panel 11 narration merged to two sentences); kept as a no-op for older tests."""
    data = load_real()
    data["panels"][10]["narration"] = "Ten Shadow Constructs and one flickering dagger. No armor, no skills, only what he knew."
    return data


def unfixed_real() -> dict:
    """Writer's script as it was before the panel 11 fix (three narration sentences there)."""
    data = load_real()
    data["panels"][10]["narration"] = "Ten Shadow Constructs. One flickering dagger. No armor, no skills, only what he knew."
    return data


def write_script(tmp_path: Path, data: dict, name: str = "script.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def fake_synth_factory(sec_per_word: float = 0.38):
    calls: list[tuple[str, str, float]] = []

    def factory(voice: str):
        def synth(text: str, speed: float):
            calls.append((voice, text, speed))
            words = max(len(text.split()), 1)
            n = int(vo.VO_SAMPLE_RATE * words * sec_per_word)
            t = np.arange(n) / vo.VO_SAMPLE_RATE
            return (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        return synth, {"model_dir": None, "model_sha256": None}
    factory.identity = f"fake-{sec_per_word}"
    factory.calls = calls
    return factory


class FakeBackend(gpu.Backend):
    type = "fake"

    def __init__(self, name: str, writer):
        self.name, self.writer, self.jobs = name, writer, []

    def generate(self, job):
        self.jobs.append(dict(job))
        Path(job["out_path"]).parent.mkdir(parents=True, exist_ok=True)
        self.writer(job)
        return {"fake": True}


def open_gate(cfg) -> gpu.GpuGate:
    return gpu.GpuGate(True, cfg, guard=lambda: None)


def tiny_cfg(**extra) -> dict:
    cfg = {"output_size": [320, 180], "panel_size": [160, 90], "panel_min_s": 2.0, "panel_max_s": 6.0,
           "panel_count_min": 1, "panel_count_max": 4}
    cfg.update(extra)
    return cfg


def mini_script() -> dict:
    return {
        "title_card": {"duration_s": 1.5, "line": "Eternal Nexus. Patch 12.0.", "vo": "Eternal Nexus. Patch twelve point zero."},
        "panels": [
            {"panel": 1, "shot": "Wide", "characters": [], "action": "Dawn over the city.", "narration": "One two three four five six.",
             "dialogue": [], "hero": False, "setting": "A city. Kael Veyra is mentioned only in prose.", "motion": "slow push", "duration_s": 2.5},
            {"panel": 2, "shot": "Close", "characters": ["Kael Veyra"], "action": "Kael looks up.", "narration": "",
             "dialogue": [{"speaker": "Kael Veyra", "line": "Let us go."}], "hero": True, "setting": "x", "motion": "m", "duration_s": 3},
        ],
        "cta_card": {"duration_s": 2, "line": "Read on."},
    }


def vali(data, **cfg_extra):
    return ces.validate_script(data, ces.merge_config(cfg_extra), script_pronunciation=[("Kael", "Kale")])


def codes(report):
    return [(e["code"], e["panel"]) for e in report["errors"]]


# ---------------------------------------------------------------- validate + plan on Writer's real script

def test_real_script_validates_with_its_own_pronunciation():
    report = ces.validate_script(load_real(), ces.merge_config(None))
    assert report["panel_count"] == 15
    assert report["ok"], report["errors"]
    warn = {w["code"] for w in report["warnings"]}
    assert "PANEL_VO_LONG" not in warn                  # panel 14 trimmed to two short lines
    assert "PRONUNCIATION_MISSING" not in warn          # the script carries its own list


def test_unfixed_panel11_reports_only_sentence_error():
    report = ces.validate_script(unfixed_real(), ces.merge_config(None))
    assert codes(report) == [("NARRATION_SENTENCES", 11)]
    warn = {w["code"] for w in report["warnings"]}
    assert "SPEAKER_LABEL" in warn


def test_real_script_without_pronunciation_warns():
    data = load_real()
    data.pop("pronunciation", None)
    report = ces.validate_script(data, ces.merge_config(None))
    assert any(w["code"] == "PRONUNCIATION_MISSING" for w in report["warnings"])


def test_real_script_validate_stage_passes(tmp_path):
    rc = bce.main(["--script", str(REAL_SCRIPT), "--work", str(tmp_path / "w"), "--stage", "validate"])
    assert rc == 0
    manifest = json.loads((tmp_path / "w" / "manifests" / "validate.json").read_text())
    assert manifest["status"] != "failed"
    assert (tmp_path / "w" / "validate" / "report.json").is_file()


def test_unfixed_panel11_validate_stage_fails_closed(tmp_path):
    script = write_script(tmp_path, unfixed_real())
    rc = bce.main(["--script", str(script), "--work", str(tmp_path / "w"), "--stage", "validate"])
    assert rc == bce.EXIT_INVALID
    manifest = json.loads((tmp_path / "w" / "manifests" / "validate.json").read_text())
    assert manifest["status"] == "failed" and "NARRATION_SENTENCES[11]" in manifest["error"]
    assert (tmp_path / "w" / "validate" / "report.json").is_file()


def test_real_script_plan_dry_run_writes_nothing(tmp_path, capsys):
    work = tmp_path / "w"
    rc = bce.main(["--script", str(REAL_SCRIPT), "--work", str(work), "--stage", "plan", "--dry-run"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] and not out["advisory_plan"] and out["validation"]["ok"]
    assert out["totals"]["panels"] == 15 and out["totals"]["hero_panels"] == [8, 11, 13]
    assert out["totals"]["scenery_panels"] == [1, 5]
    assert not work.exists()


def test_fixed_real_script_plan_totals(tmp_path):
    script = write_script(tmp_path, fixed_real())
    cfg = ces.merge_config(None)
    report = ces.validate_script(fixed_real(), cfg, script_pronunciation=[("Kael", "Kale")])
    assert report["ok"], report["errors"]
    norm = ces.normalize_script(fixed_real(), cfg, pronunciation_file=ces.normalize_pronunciation(json.loads(PRON.read_text())["pronunciation"]))
    plan = ces.build_plan(norm, cfg, refs_dir=None)
    t = plan["totals"]
    assert t["panels"] == 15 and t["segments"] == 17
    assert t["hero_panels"] == [8, 11, 13] and t["scenery_panels"] == [1, 5]
    assert plan["output"] == {"size": [1920, 1080], "fps": 24} and plan["panel_gen_size"] == [1344, 768]
    need = {r["name"]: r["panels"] for r in t["identity_refs_needed"]}
    assert need["Kael Veyra"] == [2, 4, 6, 8, 9, 10, 11, 12, 13, 14, 15]
    assert need["Aren Valis"] == [3] and need["Nightshade Beast"] == [7, 8]
    frames = {s["panel"]: s["frames"] for s in plan["segments"] if s["kind"] == "panel"}
    assert {k for k, v in frames.items() if v == 121} == {8, 11, 13} and set(frames.values()) == {73, 121}
    # Writer's per-panel targets are honoured (8-10.5 s); a target only grows when the estimated VO + pad needs it.
    for seg in plan["segments"]:
        assert seg["est_duration_s"] >= (seg["writer_duration_s"] or 0) - 1e-9
    assert 130 <= t["est_total_s"] <= 140
    assert not any(s["scenery_only"] and s["identity_refs"] for s in plan["segments"] if s["kind"] == "panel")
    assert script.is_file()


def test_validate_stage_writes_normalized_with_lexicon(tmp_path):
    script = write_script(tmp_path, fixed_real())
    work = tmp_path / "w"
    assert bce.main(["--script", str(script), "--work", str(work), "--stage", "plan", "--pronunciation", str(PRON)]) == 0
    norm = json.loads((work / "validate" / "script.normalized.json").read_text())
    p2 = norm["panels"][1]["lines"][0]
    assert "sect leader" in p2["spoken"] and "Kale VAY-rah" in p2["spoken"]
    assert norm["cards"]["title"]["lines"][0]["spoken"].startswith("ee-TUR-nal NEK-sus")
    p14 = norm["panels"][13]["lines"]
    assert p14[0]["speaker"] == "Aren Valis" and p14[0]["qualifier"] == "whisper"


# ---------------------------------------------------------------- schema failures

@pytest.mark.parametrize("mutate,expect", [
    (lambda d: d["panels"][0].pop("shot"), ("PANEL_FIELD_MISSING", 1)),
    (lambda d: d["panels"][0].pop("hero"), ("PANEL_FIELD_MISSING", 1)),
    (lambda d: d["panels"][0].__setitem__("hero", "yes"), ("HERO_TYPE", 1)),
    (lambda d: d["panels"][0].__setitem__("frames", 80), ("FRAMES_INVALID", 1)),
    (lambda d: d["panels"][0].__setitem__("frames", 121), ("FRAMES_HERO_MISMATCH", 1)),
    (lambda d: d["panels"][1].__setitem__("frames", 73), ("FRAMES_HERO_MISMATCH", 2)),
    (lambda d: d["panels"][0].__setitem__("narration", "One. Two. Three."), ("NARRATION_SENTENCES", 1)),
    (lambda d: d["panels"][0].__setitem__("narration", ""), ("PANEL_NO_VO", 1)),
    (lambda d: d["panels"][0].__setitem__("duration_s", 14), ("DURATION_RANGE", 1)),
    (lambda d: d["panels"][0].__setitem__("duration_s", 1), ("DURATION_RANGE", 1)),
    (lambda d: d["panels"][0].__setitem__("characters", ["Kael Veyra"]), ("SCENERY_HAS_CHARACTER", 1)),   # scenery flag set
    (lambda d: d["panels"][1].__setitem__("characters", ["Nobody Known"]), ("CHARACTER_UNREGISTERED", 2)),
    (lambda d: d["panels"][1].__setitem__("panel", 5), ("PANEL_NUMBER", 5)),
    (lambda d: d["panels"][1].__setitem__("dialogue", [{"speaker": "", "line": "x"}]), ("DIALOGUE_ITEM", 2)),
])
def test_schema_rejections(mutate, expect):
    data = mini_script()
    data["panels"][0]["scenery"] = True
    data["panels"][0]["characters"] = [] if expect[0] != "SCENERY_HAS_CHARACTER" else []
    mutate(data)
    assert expect in codes(vali(data, **tiny_cfg()))


def test_panel_count_and_cards_checked():
    data = mini_script()
    assert ("PANEL_COUNT", None) in codes(vali(data))                    # default 12-18 panels
    data = mini_script()
    data["title_card"] = {"line": "x"}
    assert ("CARD_INVALID", None) in codes(vali(data, **tiny_cfg()))
    data = mini_script()
    del data["cta_card"]
    report = vali(data, **tiny_cfg())
    assert report["ok"] and any(w["code"] == "CARD_MISSING" for w in report["warnings"])


def test_bare_list_script_is_accepted_as_panels(tmp_path):
    path = write_script(tmp_path, mini_script()["panels"])
    assert ces.load_script(path)["panels"][0]["panel"] == 1
    with pytest.raises(ces.ComicError) as err:
        ces.load_script(write_script(tmp_path, "nope", "bad.json"))
    assert err.value.code == "SCRIPT_SHAPE"


def test_scenery_panel_never_gets_identity_from_prompt_wording(tmp_path):
    data = mini_script()                                              # panel 1: scenery; its setting names Kael Veyra
    cfg = ces.merge_config(tiny_cfg())
    plan = ces.build_plan(ces.normalize_script(data, cfg, pronunciation_file=[("Kael", "Kale")]), cfg, tmp_path)
    p1, p2 = plan["segments"][1], plan["segments"][2]
    assert p1["scenery_only"] and p1["identity_refs"] == [] and not p1["identity_required"]
    assert "Kael Veyra" in p1["image_prompt"]
    assert [r["slug"] for r in p2["identity_refs"]] == ["kael_veyra"] and p2["identity_required"]


def test_scenery_flag_conflicts_are_errors():
    data = mini_script()
    data["panels"][1]["scenery"] = True
    assert ("SCENERY_HAS_CHARACTER", 2) in codes(vali(data, **tiny_cfg()))
    data = mini_script()
    data["panels"][0]["scenery"] = False
    assert ("SCENERY_FLAG_MISMATCH", 1) in codes(vali(data, **tiny_cfg()))


# ---------------------------------------------------------------- lexicon

def test_lexicon_applies_base_and_script_entries_and_keeps_sect_canon():
    lex = ces.build_lexicon([("Veyra", "VAY-rah"), ("Eternal Nexus", "ee-TUR-nal NEK-sus"), ("Nexus", "NEK-sus")])
    text = "Kael Veyra's own sect leader, in Eternal Nexus, chased qi for Azure Inkblade. Sects hid in the Nexus."
    spoken = ces.apply_lexicon(text, lex)
    assert "Kale VAY-rah's own sect leader" in spoken and "ee-TUR-nal NEK-sus" in spoken
    assert "chased chee" in spoken and "Azure, Ink-blade" in spoken
    assert "sect leader" in spoken and "Sects hid" in spoken and "NEK-sus." in spoken
    assert "clan" not in spoken


def test_comic_lexicon_drops_any_promo_sect_override(monkeypatch):
    promo = vo.PRONUNCIATION_LEXICON + ((r"\bsects?\b", "clan"), (r"\bSects\b", "Clans"))
    monkeypatch.setattr(vo, "PRONUNCIATION_LEXICON", promo)
    lex = ces.build_lexicon()
    assert not any("sect" in p.lower() for p, _ in lex)
    assert ces.apply_lexicon("Then his own sect leader took it. The hidden sects watched.", lex) == \
        "Then his own sect leader took it. The hidden sects watched."


def test_sect_leader_survives_in_real_script_normalization():
    cfg = ces.merge_config(None)
    norm = ces.normalize_script(fixed_real(), cfg, pronunciation_file=ces.normalize_pronunciation(json.loads(PRON.read_text())["pronunciation"]))
    spoken = " ".join(l["spoken"] for p in norm["panels"] for l in p["lines"])
    assert "sect leader" in spoken and "clan" not in spoken.lower()


def test_pronunciation_inputs_validated():
    assert ces.normalize_pronunciation([{"written": "Kael", "say": "Kale"}]) == [("Kael", "Kale")]
    with pytest.raises(ces.ComicError):
        ces.normalize_pronunciation([{"written": "Kael"}])


def test_pronunciation_word_is_alias_for_written():
    assert ces.normalize_pronunciation([{"word": "Kael", "say": "Kale"}, {"word": "Veyra", "say": "VAY-rah"}]) == [
        ("Kael", "Kale"), ("Veyra", "VAY-rah")]
    assert ces.normalize_pronunciation([{"word": "Kael", "written": "Kael", "say": "Kale"}]) == [("Kael", "Kale")]
    # Writer's current live script (written/say), straight from the refreshed fixture.
    entries = ces.normalize_pronunciation(load_real()["pronunciation"])
    assert len(entries) == 12 and ("Eternal Nexus", "ee-TUR-nal NEK-sus") in entries and ("Kael", "Kale") in entries


@pytest.mark.parametrize("bad", [
    {"word": "Kael", "written": "Kayl", "say": "Kale"},   # conflicting keys
    {"word": "", "say": "Kale"},
    {"word": "Kael"},                                    # no spoken form
    {"say": "Kale"},                                     # no written form
])
def test_pronunciation_word_alias_invalid_entries(bad):
    with pytest.raises(ces.ComicError) as exc:
        ces.normalize_pronunciation([bad])
    assert exc.value.code == "PRONUNCIATION_INVALID"


# ---------------------------------------------------------------- duration math

def test_panel_duration_honours_writer_target_and_grows_only_for_vo():
    cfg = ces.merge_config(None)
    assert ces.panel_duration(9, 5.0, 4.56, cfg) == 9
    assert ces.panel_duration(10.5, 3.0, 7.56, cfg) == 10.5
    assert ces.panel_duration(None, 2.0, 4.56, cfg) == 8                       # min
    assert ces.panel_duration(8, 8.1, 4.56, cfg) == pytest.approx(ces.frame_ceil(8.7))
    assert ces.panel_duration(8, 1.0, 121 / 16, cfg) == 8                       # hero clip 7.56 s fits under the target
    assert ces.panel_duration(8, 11.4, 4.56, cfg) == pytest.approx(ces.frame_ceil(12.0))
    with pytest.raises(ces.ComicError) as err:
        ces.panel_duration(8, 11.5, 4.56, cfg, label="p03")
    assert err.value.code == "PANEL_VO_TOO_LONG"


def test_card_duration_and_layout_and_lines():
    cfg = ces.merge_config(None)
    assert ces.card_duration(3, 2.0, cfg) == 3
    assert ces.card_duration(3, 2.6, cfg) == pytest.approx(ces.frame_ceil(3.2))
    with pytest.raises(ces.ComicError):
        ces.card_duration(3, 8.0, cfg)
    starts, total = ces.layout([3, 8, 5], 0.3)
    assert starts == [0, 2.7, 10.4] and total == pytest.approx(15.4)
    rel, vo_s = ces.place_lines([2.0, 1.5])
    assert rel == [0.0, 2.35] and vo_s == pytest.approx(3.85)
    assert ces.frame_ceil(8.01) == pytest.approx(8.041666, abs=1e-5)


def test_sentence_and_word_counts():
    assert ces.count_sentences("Patch 12.0 didn't nerf you. Right?") == 2
    assert ces.count_sentences("A year ago, a duel. A smile like a viper's, and a lifetime torn away.") == 2
    assert ces.count_sentences("Ten. One. No armor, no skills.") == 3
    assert ces.count_words("Let's see how long I last.") == 6


# ---------------------------------------------------------------- GPU gate

def test_gate_refuses_without_allow_gpu_and_never_calls_guard():
    called = []
    gate = gpu.GpuGate(False, {}, guard=lambda: called.append(1))
    for stage in ("panels", "motion", "music"):
        with pytest.raises(ces.ComicError) as err:
            gate.check(stage)
        assert err.value.code == "GPU_NOT_ALLOWED"
    gate.check("vo")                                                          # cpu stages pass
    assert called == []


def test_gate_requires_guard_to_pass_when_allowed():
    def busy():
        raise ces.ComicError("GPU_NOT_CLEAR", "TASK_BUSY")
    with pytest.raises(ces.ComicError) as err:
        gpu.GpuGate(True, {}, guard=busy).check("motion")
    assert err.value.code == "GPU_NOT_CLEAR"
    gate = gpu.GpuGate(True, {}, guard=lambda: None)
    gate.check("motion")
    assert gate.checks == 1


def test_assert_gpu_clear_windows_tasks_and_research():
    import datetime as dt
    cfg = ces.merge_config(None)
    ready = lambda task: "Ready"            # noqa: E731
    none_busy = lambda: []                  # noqa: E731
    ok = dt.datetime(2026, 12, 14, 10, 0)
    gpu.assert_gpu_clear(cfg, now=ok, task_state=ready, research_busy=none_busy)
    for hh, mm in ((8, 10), (8, 59), (14, 0), (14, 29), (22, 30), (23, 59)):
        with pytest.raises(ces.ComicError) as err:
            gpu.assert_gpu_clear(cfg, now=dt.datetime(2026, 12, 14, hh, mm), task_state=ready, research_busy=none_busy)
        assert "NO_GPU_WINDOW" in str(err.value)
    gpu.assert_gpu_clear(cfg, now=dt.datetime(2026, 12, 14, 9, 0), task_state=ready, research_busy=none_busy)
    with pytest.raises(ces.ComicError, match="TASK_BUSY:AzureInkbladeReleaseWorker"):
        gpu.assert_gpu_clear(cfg, now=ok, task_state=lambda t: "Running", research_busy=none_busy)
    with pytest.raises(ces.ComicError, match="TASK_STATE_UNAVAILABLE"):
        gpu.assert_gpu_clear(cfg, now=ok, task_state=lambda t: (_ for _ in ()).throw(RuntimeError("x")), research_busy=none_busy)
    with pytest.raises(ces.ComicError, match="RESEARCH_PROCESS_RUNNING"):
        gpu.assert_gpu_clear(cfg, now=ok, task_state=ready, research_busy=lambda: [{"pid": 1}])


def prep_cpu(tmp_path, data=None, **cfg_extra):
    script = write_script(tmp_path, data or mini_script())
    cfgp = tmp_path / "config.json"
    cfgp.write_text(json.dumps(tiny_cfg(**cfg_extra)), encoding="utf-8")
    refs = tmp_path / "refs"
    refs.mkdir(exist_ok=True)
    for slug in ("kael_veyra",):
        for kind in ("full", "face"):
            (refs / f"{slug}_{kind}.png").write_bytes(b"png")
    return script, cfgp, refs, tmp_path / "work"


def test_cli_gpu_stage_refuses_without_allow_gpu_and_never_calls_backend(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    panel = FakeBackend("fake-panel", lambda job: Path(job["out_path"]).write_bytes(b"x"))
    rc = bce.main(["--script", str(script), "--work", str(work), "--config", str(cfgp), "--refs", str(refs),
                   "--stage", "panels", "--panel-backend", "fake-panel"], backends={"fake-panel": panel})
    assert rc == bce.EXIT_GPU and panel.jobs == []


def test_cli_all_stops_at_first_gpu_stage_without_allow_gpu(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    rc = bce.main(["--script", str(script), "--work", str(work), "--config", str(cfgp), "--refs", str(refs), "--stage", "all"],
                  synth_factory=fake_synth_factory())
    assert rc == bce.EXIT_GPU
    assert (work / "manifests" / "plan.json").is_file() and not (work / "panels").exists()
    assert not (work / "manifests" / "vo.json").exists()


def test_cli_allow_gpu_but_guard_not_clear(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    panel = FakeBackend("fp", lambda job: Path(job["out_path"]).write_bytes(b"x"))
    def busy():
        raise ces.ComicError("GPU_NOT_CLEAR", "NO_GPU_WINDOW:22:45")
    rc = bce.main(["--script", str(script), "--work", str(work), "--config", str(cfgp), "--refs", str(refs), "--stage", "panels",
                   "--allow-gpu", "--panel-backend", "fp"], gate=gpu.GpuGate(True, {}, guard=busy), backends={"fp": panel})
    assert rc == bce.EXIT_GPU and panel.jobs == []


def test_backend_selection_has_no_default_model(tmp_path):
    cfg = ces.merge_config(None)
    with pytest.raises(ces.ComicError) as err:
        gpu.resolve_backend("panels", None, cfg)
    assert err.value.code == "PANELS_BACKEND_UNSET"
    with pytest.raises(ces.ComicError) as err:
        gpu.resolve_backend("panels", "flux2-klein-4b", cfg)
    assert err.value.code == "BACKEND_UNKNOWN"
    assert cfg["panel_backends"] == {} and cfg["default_panel_backend"] is None
    cfg = ces.merge_config({"panel_backends": {"m-a": {"type": "command", "argv": ["x", "{out}"]}}, "default_panel_backend": "m-a"})
    assert gpu.resolve_backend("panels", None, cfg).name == "m-a"
    with pytest.raises(ces.ComicError):
        gpu.resolve_backend("panels", "m-b", ces.merge_config({"panel_backends": {"m-b": {"type": "nope"}}}))


def test_command_backend_formats_argv_and_adds_refs(tmp_path):
    seen = {}

    def runner(argv, **kw):
        seen["argv"] = argv
        Path(seen["out"]).write_bytes(b"img")
        return subprocess.CompletedProcess(argv, 0, "", "")

    out = tmp_path / "p01.png"
    seen["out"] = str(out)
    backend = gpu.CommandBackend("m", {"argv": ["gen", "--p", "{prompt}", "--seed", "{seed}", "--size", "{width}x{height}", "--o", "{out}"],
                                       "ref_flag": "--ref"}, runner=runner)
    meta = backend.generate({"prompt": "a b", "seed": 7, "width": 1344, "height": 768, "refs": ["r1.png", "r2.png"], "out_path": str(out)})
    assert seen["argv"][:9] == ["gen", "--p", "a b", "--seed", "7", "--size", "1344x768", "--o", str(out)]
    assert seen["argv"][-4:] == ["--ref", "r1.png", "--ref", "r2.png"] and meta["backend"] == "m"
    with pytest.raises(ces.ComicError) as err:
        gpu.CommandBackend("m", {"argv": ["gen", "{nope}"]}, runner=runner).generate({"out_path": str(out)})
    assert err.value.code == "BACKEND_TEMPLATE"


def test_comfyui_backend_fills_workflow_and_downloads_output(tmp_path):
    wf = tmp_path / "wf.json"
    wf.write_text(json.dumps({"1": {"inputs": {"text": "{{prompt}} !", "seed": "{{seed}}", "w": "{{width}}", "ref": "{{ref1}}"}}}))
    posted = {}

    def http(method, url, body):
        if url.endswith("/prompt"):
            posted.update(json.loads(body))
            return json.dumps({"prompt_id": "abc"}).encode()
        if "/history/abc" in url:
            return json.dumps({"abc": {"outputs": {"9": {"images": [{"filename": "o.png", "subfolder": "", "type": "output"}]}}}}).encode()
        assert "/view?" in url and "filename=o.png" in url
        return b"PNGDATA"

    backend = gpu.ComfyUiBackend("m", {"workflow": str(wf), "server": "http://127.0.0.1:8190"}, http=http, sleep=lambda s: None)
    out = tmp_path / "p01.png"
    backend.generate({"prompt": "hi", "seed": 5, "width": 1344, "refs": ["a.png"], "out_path": str(out)})
    inputs = posted["prompt"]["1"]["inputs"]
    assert inputs == {"text": "hi !", "seed": 5, "w": 1344, "ref": "a.png"} and out.read_bytes() == b"PNGDATA"
    assert backend.fingerprint()["workflow_sha256"]


# ---------------------------------------------------------------- resume

def test_resume_skips_completed_cpu_stages_and_reruns_on_change(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    args = ["--script", str(script), "--work", str(work), "--config", str(cfgp), "--refs", str(refs)]
    factory = fake_synth_factory()
    assert bce.main(args + ["--stage", "vo"], synth_factory=factory) == 0
    first_calls = len(factory.calls)
    assert first_calls > 0
    ctx = bce.Ctx(script=script, work=work, config=ces.load_config(cfgp), refs=refs, synth_factory=factory)
    for stage in ("validate", "plan", "vo"):
        assert bce.run_stage(ctx, stage)["status"] == "skipped_valid"
    assert len(factory.calls) == first_calls
    # editing the script invalidates validate -> plan -> vo
    data = mini_script()
    data["panels"][0]["narration"] = "A different line now."
    write_script(tmp_path, data)
    ctx2 = bce.Ctx(script=script, work=work, config=ces.load_config(cfgp), refs=refs, synth_factory=factory)
    assert bce.run_stage(ctx2, "vo")["status"] == "complete"
    assert len(factory.calls) > first_calls
    # --force reruns even when valid; --no-resume too
    ctx3 = bce.Ctx(script=script, work=work, config=ces.load_config(cfgp), refs=refs, synth_factory=factory, force=True)
    assert bce.run_stage(ctx3, "validate")["status"] == "complete"


def test_resume_detects_tampered_output(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    ctx = bce.Ctx(script=script, work=work, config=ces.load_config(cfgp), refs=refs)
    assert bce.run_stage(ctx, "plan")["status"] == "complete"
    (work / "plan" / "plan.json").write_text("{}", encoding="utf-8")
    ctx2 = bce.Ctx(script=script, work=work, config=ces.load_config(cfgp), refs=refs)
    assert bce.run_stage(ctx2, "validate")["status"] == "skipped_valid"
    assert bce.run_stage(ctx2, "plan")["status"] == "complete"
    assert json.loads((work / "plan" / "plan.json").read_text())["totals"]["panels"] == 2


def test_gpu_items_resume_individually_and_refs_checked_first(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    cfg = ces.load_config(cfgp)
    panel = FakeBackend("fp", lambda job: Path(job["out_path"]).write_bytes(b"png-" + str(job["panel"]).encode()))
    def new_ctx(**kw):
        return bce.Ctx(script=script, work=work, config=cfg, refs=refs, panel_backend="fp", backends={"fp": panel},
                       gate=open_gate(cfg), **kw)
    assert bce.run_stage(new_ctx(), "panels")["status"] == "complete"
    assert [j["panel"] for j in panel.jobs] == [1, 2]
    assert panel.jobs[0]["refs"] == [] and len(panel.jobs[1]["refs"]) == 2
    assert panel.jobs[0]["seed"] == panel.jobs[1]["seed"] == cfg["style_seed"]            # fixed per-episode seed
    assert (work / "panels" / "p02.json").is_file()
    assert bce.run_stage(new_ctx(), "panels")["status"] == "skipped_valid" and len(panel.jobs) == 2
    (work / "panels" / "p02.png").unlink()                                              # lose one panel: only it is redone
    assert bce.run_stage(new_ctx(), "panels")["status"] == "complete"
    assert [j["panel"] for j in panel.jobs] == [1, 2, 2]
    # required refs missing -> fail before any backend call
    (refs / "kael_veyra_face.png").unlink()
    panel2 = FakeBackend("fp", lambda job: Path(job["out_path"]).write_bytes(b"x"))
    ctx = bce.Ctx(script=script, work=tmp_path / "w2", config=cfg, refs=refs, panel_backend="fp", backends={"fp": panel2}, gate=open_gate(cfg))
    with pytest.raises(ces.ComicError) as err:
        bce.run_stage(ctx, "panels")
    assert err.value.code == "REFS_MISSING" and "p02:kael_veyra" in str(err.value) and panel2.jobs == []


def test_motion_needs_panels_and_uses_frames_and_wan_fps(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    cfg = ces.load_config(cfgp)
    motion = FakeBackend("fm", lambda job: Path(job["out_path"]).write_bytes(b"mp4"))
    ctx = bce.Ctx(script=script, work=work, config=cfg, refs=refs, motion_backend="fm", backends={"fm": motion}, gate=open_gate(cfg))
    with pytest.raises(ces.ComicError) as err:
        bce.run_stage(ctx, "motion")
    assert err.value.code == "UPSTREAM_STAGE_MISSING"
    panel = FakeBackend("fp", lambda job: Path(job["out_path"]).write_bytes(b"png"))
    bce.run_stage(bce.Ctx(script=script, work=work, config=cfg, refs=refs, panel_backend="fp", backends={"fp": panel}, gate=open_gate(cfg)), "panels")
    ctx = bce.Ctx(script=script, work=work, config=cfg, refs=refs, motion_backend="fm", backends={"fm": motion}, gate=open_gate(cfg))
    bce.run_stage(ctx, "motion")
    assert [(j["frames"], j["fps"]) for j in motion.jobs] == [(73, 16), (121, 16)]
    assert motion.jobs[1]["prompt"] == "m" and motion.jobs[1]["negative"] == "warping faces, extra limbs, text"


# ---------------------------------------------------------------- vo (fake synth only)

def test_vo_stage_duration_math_and_files(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    ctx = bce.Ctx(script=script, work=work, config=ces.load_config(cfgp), refs=refs, synth_factory=fake_synth_factory(0.4))
    res = bce.run_stage(ctx, "vo")
    assert res["status"] == "complete"
    data = json.loads((work / "vo" / "vo.json").read_text())
    segs = {s["key"]: s for s in data["segments"]}
    # p01: six words -> 2.4 s (+0.6 pad = 3.0, writer 2.5); the 73-frame Wan clip (4.5625 s) is longer, so it sets the length
    assert segs["p01"]["vo_s"] == pytest.approx(2.4) and segs["p01"]["dur_s"] == pytest.approx(ces.frame_ceil(73 / 16))
    assert 0 <= segs["p01"]["hold_s"] <= 1 / 24 + 1e-6
    # p02 (hero): 3 words -> 1.2 s; writer target 3 s; clip 121/16 = 7.5625 s is longer than panel_max 6 s -> capped at max
    assert segs["p02"]["dur_s"] == pytest.approx(6.0)
    assert segs["title"]["dur_s"] >= 1.5 and segs["cta"]["dur_s"] >= 2
    total = sum(s["dur_s"] for s in data["segments"]) - 0.3 * (len(data["segments"]) - 1)
    assert data["total_s"] == pytest.approx(total, abs=1e-4)
    ev = bce.vo_events(data)
    assert ev[0]["start_s"] == pytest.approx(0.3)                                    # lead-in after the (absent) first fade
    for seg, nxt in zip(data["segments"], data["segments"][1:]):
        last_end = max(e["end_s"] for e in ev if e["key"] == seg["key"])
        assert last_end <= nxt["start_s"] + 1e-6                                     # speech ends before the next fade begins
    assert all((work / l["wav"]).is_file() for s in data["segments"] for l in s["lines"])
    with wave.open(str(work / segs["p01"]["lines"][0]["wav"])) as w:
        assert w.getframerate() == vo.VO_SAMPLE_RATE and w.getnchannels() == 1


def test_vo_stage_voices_and_lexicon_reach_the_synth(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    voices = tmp_path / "voices.json"
    voices.write_text(json.dumps({"Kael Veyra": {"voice": "am_adam", "speed": 0.9}, "Narrator": "bm_george"}))
    factory = fake_synth_factory()
    ctx = bce.Ctx(script=script, work=work, config=ces.load_config(cfgp), refs=refs, voices=voices, synth_factory=factory)
    bce.run_stage(ctx, "vo")
    by_text = {t: (v, s) for v, t, s in factory.calls}
    assert by_text["Let us go."] == ("am_adam", 0.9)
    assert by_text["One two three four five six."][0] == "bm_george"
    assert by_text["Eternal Nexus. Patch twelve point zero."][0] == "bm_george"


def test_vo_stage_fails_closed_when_vo_cannot_fit(tmp_path):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    ctx = bce.Ctx(script=script, work=work, config=ces.load_config(cfgp), refs=refs, synth_factory=fake_synth_factory(1.5))
    with pytest.raises(ces.ComicError) as err:
        bce.run_stage(ctx, "vo")
    assert err.value.code == "VO_TIMING" and "p01" in str(err.value)
    assert json.loads((work / "manifests" / "vo.json").read_text())["status"] == "failed"


def test_vo_without_kokoro_is_unavailable_not_a_crash(tmp_path, monkeypatch):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    monkeypatch.setattr(vo, "DEFAULT_MODEL_DIRS", (tmp_path / "nomodel",))
    monkeypatch.delenv("KOKORO_MODEL_DIR", raising=False)
    rc = bce.main(["--script", str(script), "--work", str(work), "--config", str(cfgp), "--stage", "vo"])
    assert rc == bce.EXIT_FAILED
    assert json.loads((work / "manifests" / "vo.json").read_text())["error"].startswith("VO_UNAVAILABLE:model_missing")


# ---------------------------------------------------------------- ffmpeg commands (mocked)

SEG = {"size": [1920, 1080], "fps": 24, "total_frames": 216, "out": Path("seg.mp4"), "interp": "blend", "zoom_end": 1.12}


def cmd_text(cmd) -> str:
    return " ".join(str(c) for c in cmd)


def test_segment_command_clip_plus_zoom_hold():
    cmd = bce.build_segment_cmd("ffmpeg", {**SEG, "mode": "clip", "clip": Path("m.mp4"), "clip_frames": 110, "image": Path("hold.png")})
    text = cmd_text(cmd)
    assert cmd[0] == "ffmpeg" and "-filter_complex" in cmd
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert "framerate=fps=24" in fc and "trim=end_frame=110" in fc and "concat=n=2:v=1:a=0" in fc
    assert "zoompan" in fc and "s=1920x1080" in fc and "scale=1920:1080:flags=lanczos" in fc
    assert "-loop 1" in text and f"-t {106 / 24:.6f}" in text                 # hold = 216 - 110 frames, finite
    assert cmd[cmd.index("-frames:v") + 1] == "216" and "libx264" in cmd and "-an" in cmd
    full = bce.build_segment_cmd("ffmpeg", {**SEG, "mode": "clip", "clip": Path("m.mp4"), "clip_frames": 216, "image": Path("hold.png")})
    assert "zoompan" not in cmd_text(full) and "concat" not in cmd_text(full)


def test_segment_command_still_color_and_darken():
    still = cmd_text(bce.build_segment_cmd("ffmpeg", {**SEG, "mode": "still", "image": Path("a.png"), "darken": True}))
    assert "zoompan" in still and "eq=brightness=-0.3" in still
    color = bce.build_segment_cmd("ffmpeg", {**SEG, "mode": "color", "text": "Eternal Nexus: 100%", "font_file": r"C:\Windows\Fonts\georgia.ttf"})
    ct = cmd_text(color)
    assert "color=c=0x07080f:s=1920x1080:r=24" in ct and "drawtext=fontfile='C\\:/Windows/Fonts/georgia.ttf'" in ct
    assert "100\\%" in ct and "Nexus\\: " in ct
    assert "drawtext" not in cmd_text(bce.build_segment_cmd("ffmpeg", {**SEG, "mode": "color", "text": "x"}))
    with pytest.raises(ces.ComicError):
        bce.build_segment_cmd("ffmpeg", {**SEG, "mode": "bogus"})


def test_everything_is_cpu_only_in_ffmpeg_commands():
    cmds = [
        bce.build_segment_cmd("ffmpeg", {**SEG, "mode": "clip", "clip": Path("m.mp4"), "clip_frames": 100, "image": Path("h.png")}),
        bce.build_join_cmd("ffmpeg", [Path("a.mp4"), Path("b.mp4")], [8, 8], 0.3, 24, Path("v.mp4")),
        bce.build_audio_cmd("ffmpeg", [(Path("a.wav"), 1.0)], 10, Path("m.wav"), music=Path("bed.wav"), mix={}),
        bce.build_mux_cmd("ffmpeg", Path("v.mp4"), Path("m.wav"), 10, Path("o.mp4")),
        bce.build_hold_extract_cmd("ffmpeg", Path("m.mp4"), Path("h.png")),
    ]
    for cmd in cmds:
        text = cmd_text(cmd).lower()
        assert not any(bad in text for bad in ("cuda", "nvenc", "hwaccel", "qsv", "d3d11", "_amf", "vulkan")), text


def test_join_command_offsets_and_encode():
    cmd = bce.build_join_cmd("ffmpeg", [Path("a.mp4"), Path("b.mp4"), Path("c.mp4")], [3.0, 8.0, 5.0], 0.3, 24, Path("v.mp4"))
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert "xfade=transition=fade:duration=0.3:offset=2.700" in fc and "offset=10.400" in fc
    assert cmd[cmd.index("-c:v") + 1] == "libx264" and "yuv420p" in cmd and "-an" in cmd


def test_audio_command_places_lines_normalizes_and_music_is_opt_in():
    wavs = [(Path("a.wav"), 0.3), (Path("b.wav"), 5.25)]
    plain = bce.build_audio_cmd("ffmpeg", wavs, 20.0, Path("mix.wav"))
    fc = plain[plain.index("-filter_complex") + 1]
    assert "adelay=300|300" in fc and "adelay=5250|5250" in fc
    assert "amix=inputs=3:duration=first:normalize=0" in fc
    assert "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000" in fc and "sidechaincompress" not in fc
    assert plain.count("-i") == 3 and "anullsrc=r=48000:cl=stereo" in cmd_text(plain)
    music = bce.build_audio_cmd("ffmpeg", wavs, 20.0, Path("mix.wav"), music=Path("bed.wav"), mix=ces.DEFAULT_CONFIG["music_mix"])
    fc = music[music.index("-filter_complex") + 1]
    assert "sidechaincompress=threshold=0.03:ratio=3.0:attack=30.0:release=400.0" in fc
    assert "afade=t=in:d=1.0" in fc and "afade=t=out:st=18.200:d=1.8" in fc and "volume=-16.0dB" in fc
    assert "loudnorm=I=-16:TP=-1.5:LRA=11" in fc


def test_mux_and_srt():
    cmd = bce.build_mux_cmd("ffmpeg", Path("v.mp4"), Path("m.wav"), 133.8, Path("o.mp4"))
    assert cmd[cmd.index("-c:v") + 1] == "copy" and cmd[cmd.index("-c:a") + 1] == "aac"
    assert cmd[cmd.index("-ar") + 1] == "48000" and cmd[cmd.index("-ac") + 1] == "2"
    srt = bce.build_srt([{"start_s": 0.3, "end_s": 2.75, "speaker": "Narrator", "role": "narration", "text": "Hello."},
                         {"start_s": 62.5, "end_s": 64.0, "speaker": "Kael Veyra", "role": "dialogue", "text": "Go."}])
    assert "00:00:00,300 --> 00:00:02,750\nHello." in srt and "00:01:02,500 --> 00:01:04,000\nKael Veyra: Go." in srt


# ---------------------------------------------------------------- end to end on CPU (real ffmpeg, fake backends, tiny frames)

def _run(cmd):
    subprocess.run(cmd, check=True, capture_output=True)


def fake_png(job):
    from PIL import Image
    Image.new("RGB", (job["width"], job["height"]), (30 + 40 * job["panel"], 60, 120)).save(job["out_path"])


def fake_clip(job):
    _run([FFMPEG, "-y", "-f", "lavfi", "-i", f"color=c=0x2060a0:s={job['width']}x{job['height']}:r=16", "-t", "1.5",
          "-pix_fmt", "yuv420p", "-c:v", "libx264", job["out_path"]])


def fake_bed(job):
    n = int(48000 * job["seconds"])
    t = np.arange(n) / 48000
    pcm = (0.2 * np.sin(2 * np.pi * 330 * t) * 32767).astype("<i2")
    with wave.open(job["out_path"], "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(pcm.tobytes())


@pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not on PATH")
@pytest.mark.parametrize("music", [False, True])
def test_end_to_end_cpu_assemble_with_fake_backends(tmp_path, music):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    cfg = ces.load_config(cfgp)
    backends = {"fp": FakeBackend("fp", fake_png), "fm": FakeBackend("fm", fake_clip), "fb": FakeBackend("fb", fake_bed)}
    out = tmp_path / "out"
    argv = ["--script", str(script), "--work", str(work), "--out", str(out), "--config", str(cfgp), "--refs", str(refs),
            "--stage", "all", "--allow-gpu", "--panel-backend", "fp", "--motion-backend", "fm", "--music-backend", "fb",
            "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE]
    rc = bce.main(argv + (["--music-bed"] if music else []), gate=open_gate(cfg), backends=backends,
                  synth_factory=fake_synth_factory(0.3))
    assert rc == 0
    final = out / "pilot.mp4"
    report = bce.check_episode(final, cfg, None, ffmpeg=FFMPEG, ffprobe=FFPROBE)
    assert report["ok"], report
    assert (report["width"], report["height"], report["video_codec"], report["audio_codec"]) == (320, 180, "h264", "aac")
    assert int(report["audio_rate"]) == 48000 and report["audio_channels"] == 2
    vo_data = json.loads((work / "vo" / "vo.json").read_text())
    assert report["duration"] == pytest.approx(vo_data["total_s"], abs=0.2)
    assert report["loudness_lufs"] is not None and report["true_peak_dbtp"] is not None
    assert (out / "pilot.srt").read_text().count("-->") == 4 and json.loads((out / "report.json").read_text())["check"]["ok"]
    assert (backends["fb"].jobs != []) == music
    if music:
        assert backends["fb"].jobs[0]["seconds"] == pytest.approx(vo_data["total_s"] + 2.0)
    # rerun: everything is skipped and nothing is regenerated
    before = {k: len(b.jobs) for k, b in backends.items()}
    rc = bce.main(argv + (["--music-bed"] if music else []), gate=open_gate(cfg), backends=backends, synth_factory=fake_synth_factory(0.3))
    assert rc == 0 and before == {k: len(b.jobs) for k, b in backends.items()}


@pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not on PATH")
def test_cpu_preview_with_still_fallback_and_check_flags(tmp_path, capsys):
    script, cfgp, refs, work = prep_cpu(tmp_path)
    cfg = ces.load_config(cfgp)
    for key, job in (("p01", {"panel": 1}), ("p02", {"panel": 2})):
        (work / "panels").mkdir(parents=True, exist_ok=True)
        fake_png({**job, "width": 160, "height": 90, "out_path": str(work / "panels" / f"{key}.png")})
    out = tmp_path / "out"
    base = ["--script", str(script), "--work", str(work), "--out", str(out), "--config", str(cfgp), "--stage", "assemble",
            "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE]
    assert bce.main(base, synth_factory=fake_synth_factory(0.3)) == bce.EXIT_FAILED                   # no clips, no fallback
    assert bce.main(base + ["--still-fallback"], synth_factory=fake_synth_factory(0.3)) == 0
    capsys.readouterr()
    assert bce.main(["--check", str(out / "pilot.mp4"), "--config", str(cfgp), "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    wrong = ces.merge_config(tiny_cfg(output_size=[640, 360]))
    assert any(r.startswith("RESOLUTION") for r in bce.check_episode(out / "pilot.mp4", wrong, None, ffmpeg=FFMPEG, ffprobe=FFPROBE)["reasons"])
    assert bce.check_episode(tmp_path / "missing.mp4", cfg)["reasons"] == ["OUTPUT_MISSING"]
