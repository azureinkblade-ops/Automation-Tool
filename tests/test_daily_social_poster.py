import json
from pathlib import Path

import pytest

from tools import daily_social_poster as dsp
from tools import local_alert_notifier as lan


def _pack(root: Path, date: str, ids=("EN-tiktok", "EN-instagram", "EN-facebook", "EN-x")):
    pack = root / "daily-social" / date
    pack.mkdir(parents=True)
    items = [{"id": i, "platform": i.split("-", 1)[1]} for i in ids]
    (pack / "manifest.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    return pack


@pytest.fixture(autouse=True)
def isolated_adapters(monkeypatch):
    """Never let a test reach the real Playwright adapters (they would attach to :9222)."""
    monkeypatch.setattr(dsp, "ADAPTERS", {})


class Recorder:
    def __init__(self, url="https://example.test/post/1", fail=None):
        self.calls = []
        self.url = url
        self.fail = fail

    def __call__(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise dsp.AdapterFailed(self.fail)
        return "" if kw.get("stage_only") else self.url


@pytest.fixture
def fake_build(monkeypatch):
    import tools.daily_pack_build as dpb
    state = {"approval": {"ok": 1}, "problems": [], "allowed": None}
    monkeypatch.setattr(dpb, "read_approval", lambda p: state["approval"])
    monkeypatch.setattr(dpb, "approval_problems", lambda p, a, *x: state["problems"])

    def fake_postable(pack, probe_duration=None, *, platform=None):
        items = json.loads((Path(pack) / "manifest.json").read_text())["items"]
        ids = state["allowed"] if state["allowed"] is not None else [i["id"] for i in items]
        posted = json.loads((Path(pack) / "posted.json").read_text())["posts"] if (Path(pack) / "posted.json").exists() else []
        return [i for i in ids if not any(r["item"] == i and r["platform"] == platform for r in posted)]
    monkeypatch.setattr(dpb, "postable_items", fake_postable)
    return state


def test_roll_forward_defaults():
    roll = dsp.DEFAULT_ROLL_FORWARD
    assert dsp.resolve_source("2026-12-14", roll) == {"pack": "2026-12-07", "reel": "scratch/reel-2026-12-07", "mapped": True}
    for a, b in [("2026-12-15", "2026-12-08"), ("2026-12-16", "2026-12-09"), ("2026-12-17", "2026-12-10"), ("2026-12-18", "2026-12-11")]:
        assert dsp.resolve_source(a, roll)["pack"] == b
    assert dsp.resolve_source("2026-12-21", roll) == {"pack": "2026-12-21", "reel": None, "mapped": False}


def test_strict_suffix_and_platform(tmp_path, fake_build):
    _pack(tmp_path, "2026-12-07", ids=("EN-tiktok", "EN-instagram", "EN-facebook", "EN-x", "HP-tiktok-extra"))
    plan = dsp.plan_day(tmp_path, "2026-12-14", roll=dsp.DEFAULT_ROLL_FORWARD, cfg=dict(dsp.DEFAULT_CONFIG))
    assert plan["ok"], plan
    assert plan["platforms"]["tiktok"]["items"] == ["EN-tiktok"]
    assert plan["platforms"]["instagram"]["items"] == ["EN-instagram"]
    assert plan["platforms"]["facebook"]["items"] == ["EN-facebook"]
    assert plan["platforms"]["x"]["action"] == "skip_x_needs_confirmation"


def test_manifest_platform_mismatch_excluded(tmp_path, fake_build):
    pack = _pack(tmp_path, "2026-12-21")
    data = json.loads((pack / "manifest.json").read_text())
    data["items"][0]["platform"] = "instagram"  # EN-tiktok claims instagram
    (pack / "manifest.json").write_text(json.dumps(data))
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=dict(dsp.DEFAULT_CONFIG))
    assert plan["platforms"]["tiktok"]["items"] == []
    assert plan["platforms"]["instagram"]["items"] == ["EN-instagram"]


def test_already_posted_dropped(tmp_path, fake_build):
    pack = _pack(tmp_path, "2026-12-21")
    (pack / "posted.json").write_text(json.dumps({"posts": [{"item": "EN-tiktok", "platform": "tiktok"}]}))
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=dict(dsp.DEFAULT_CONFIG))
    assert plan["platforms"]["tiktok"]["items"] == []


@pytest.mark.parametrize("content", ["{not json", json.dumps({"posts": "x"}), json.dumps([1])])
def test_unreadable_posted_fails_closed(tmp_path, fake_build, content):
    pack = _pack(tmp_path, "2026-12-21")
    (pack / "posted.json").write_text(content)
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=dict(dsp.DEFAULT_CONFIG))
    assert not plan["ok"] and plan["fail_closed"].startswith("POSTED_JSON")
    assert plan["platforms"] == {}


def test_unapproved_and_problems_fail_closed(tmp_path, fake_build):
    _pack(tmp_path, "2026-12-21")
    fake_build["approval"] = None
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=dict(dsp.DEFAULT_CONFIG))
    assert plan["fail_closed"] == "NOT_APPROVED"
    fake_build["approval"] = {"ok": 1}
    fake_build["problems"] = ["MANIFEST_HASH_CHANGED"]
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=dict(dsp.DEFAULT_CONFIG))
    assert plan["fail_closed"].startswith("APPROVAL_PROBLEMS")


def test_missing_pack_fails_closed(tmp_path, fake_build):
    plan = dsp.plan_day(tmp_path, "2026-12-22", roll={"map": {}}, cfg=dict(dsp.DEFAULT_CONFIG))
    assert plan["fail_closed"] == "PACK_MISSING"


def test_live_refuses_without_verified_adapter(tmp_path, fake_build):
    _pack(tmp_path, "2026-12-21")
    cfg = dict(dsp.DEFAULT_CONFIG, live_enabled=True, verified_adapters=["tiktok"])
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=cfg)
    res = dsp.execute(tmp_path, plan, live=True, cfg=cfg)
    assert res["tiktok"] == {"refused": "ADAPTER_NOT_VERIFIED"}
    assert res["x"]["skipped"] == "skip_x_needs_confirmation"
    assert not (tmp_path / "daily-social" / "2026-12-21" / "posted.json").exists()


def test_dry_run_writes_nothing_to_pack(tmp_path, fake_build):
    _pack(tmp_path, "2026-12-21")
    rc = dsp.main(["--date", "2026-12-21", "--root", str(tmp_path)])
    assert rc == 0
    assert not (tmp_path / "daily-social" / "2026-12-21" / "posted.json").exists()
    assert list((tmp_path / "grok-jobs" / "social-poster" / "runs").glob("2026-12-21-dry_run-*.json"))


def test_weekend_skips(tmp_path):
    assert dsp.main(["--date", "2026-12-12", "--root", str(tmp_path)]) == 0


def test_notifier_dedup(tmp_path):
    w = tmp_path / "grok-jobs" / "watchdog"
    w.mkdir(parents=True)
    sent = []
    (w / "ALERT.txt").write_text("# hdr\nAutomation Tool alert, checked 2026-12-12 07:30\n\n1. Royal Road signed out\n")
    r1 = lan.check(tmp_path, now=1000, send=lambda t, b: sent.append(b))
    (w / "ALERT.txt").write_text("# hdr\nAutomation Tool alert, checked 2026-12-12 08:00\n\n1. Royal Road signed out\n")
    r2 = lan.check(tmp_path, now=2000, send=lambda t, b: sent.append(b))
    r3 = lan.check(tmp_path, now=1000 + 13 * 3600, send=lambda t, b: sent.append(b))
    assert r1["sent"] and not r2["sent"] and r2["reason"] == "DUPLICATE" and r3["sent"]
    assert len(sent) == 2 and "checked" not in sent[0]
    (w / "ALERT.txt").write_text("")
    assert lan.check(tmp_path, now=5, send=lambda t, b: sent.append(b))["reason"] == "NO_ALERT"
    assert json.loads((w / "notifier_state.json").read_text()) == {}


def test_notifier_dry_run_sends_nothing(tmp_path):
    w = tmp_path / "grok-jobs" / "watchdog"
    w.mkdir(parents=True)
    (w / "ALERT.txt").write_text("1. Pack missing\n")
    r = lan.check(tmp_path, dry_run=True, send=lambda t, b: (_ for _ in ()).throw(AssertionError()))
    assert r["reason"] == "DRY_RUN" and not (w / "notifier_state.json").exists()


def test_notifier_keeps_item_lines_mentioning_checked():
    assert lan.alert_body("Automation Tool alert, checked 08:00\n1. Session not checked while a release runs\n") == "1. Session not checked while a release runs"


# ---- adapter registry, --stage-only and the live gates ------------------------------------

def _register_recorders(monkeypatch, **kw):
    recs = {p: Recorder(**kw) for p in dsp.PLATFORMS}
    monkeypatch.setattr(dsp, "ADAPTERS", dict(recs))
    return recs


def _write_cfg(root: Path, **cfg):
    d = root / "grok-jobs" / "social-poster"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text(json.dumps(cfg), encoding="utf-8")


def test_defaults_stay_locked_down():
    assert dsp.DEFAULT_CONFIG["live_enabled"] is False
    assert dsp.DEFAULT_CONFIG["auto_post_x"] is False
    assert dsp.DEFAULT_CONFIG["verified_adapters"] == []


def test_registry_registers_the_four_playwright_adapters_without_enabling_them():
    reg = dsp.register_playwright_adapters({})
    assert sorted(reg) == sorted(["tiktok", "facebook", "instagram", "x"])
    assert all(callable(fn) for fn in reg.values())
    # registered is not allowed: default config refuses every platform
    for plat in dsp.PLATFORMS:
        assert dsp.live_refusal(plat, dict(dsp.DEFAULT_CONFIG), True, reg) == "ADAPTER_NOT_VERIFIED"


def test_dry_run_default_never_calls_adapters(tmp_path, fake_build, monkeypatch):
    recs = _register_recorders(monkeypatch)
    _pack(tmp_path, "2026-12-21")
    rc = dsp.main(["--date", "2026-12-21", "--root", str(tmp_path)])
    assert rc == 0
    assert all(not r.calls for r in recs.values())
    run = next((tmp_path / "grok-jobs" / "social-poster" / "runs").glob("2026-12-21-*.json"))
    assert "dry_run" in run.name and json.loads(run.read_text())["mode"] == "dry_run"
    assert not (tmp_path / "daily-social" / "2026-12-21" / "posted.json").exists()


def test_stage_only_calls_one_adapter_with_stage_only_and_never_posts(tmp_path, fake_build, monkeypatch, capsys):
    recs = _register_recorders(monkeypatch)
    _pack(tmp_path, "2026-12-21")
    recorded = []
    import tools.pack_posted as pp
    monkeypatch.setattr(pp, "record_pack_post", lambda *a, **k: recorded.append(a))
    rc = dsp.main(["--date", "2026-12-21", "--root", str(tmp_path), "--stage-only", "--platform", "facebook", "--limit", "1"])
    assert rc == 0
    assert len(recs["facebook"].calls) == 1 and all(not r.calls for p, r in recs.items() if p != "facebook")
    call = recs["facebook"].calls[0]
    assert call["stage_only"] is True and call["item"] == "EN-facebook"
    assert not recorded
    assert not (tmp_path / "daily-social" / "2026-12-21" / "posted.json").exists()
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "stage_only" and out["stage"] == {"platform": "facebook", "item": "EN-facebook", "staged": True, "published": False}


def test_stage_only_without_platform_stages_exactly_one_item(tmp_path, fake_build, monkeypatch):
    recs = _register_recorders(monkeypatch)
    _pack(tmp_path, "2026-12-21")
    assert dsp.main(["--date", "2026-12-21", "--root", str(tmp_path), "--stage-only"]) == 0
    assert sum(len(r.calls) for r in recs.values()) == 1
    assert not (tmp_path / "daily-social" / "2026-12-21" / "posted.json").exists()


def test_stage_only_ignores_live_config_flags(tmp_path, fake_build, monkeypatch):
    recs = _register_recorders(monkeypatch)
    _pack(tmp_path, "2026-12-21")
    _write_cfg(tmp_path, live_enabled=True, verified_adapters=["tiktok"], auto_post_x=True)
    assert dsp.main(["--date", "2026-12-21", "--root", str(tmp_path), "--stage-only", "--platform", "tiktok"]) == 0
    assert recs["tiktok"].calls[0]["stage_only"] is True


def test_stage_only_respects_fail_closed_gates(tmp_path, fake_build, monkeypatch):
    recs = _register_recorders(monkeypatch)
    _pack(tmp_path, "2026-12-21")
    fake_build["approval"] = None
    assert dsp.main(["--date", "2026-12-21", "--root", str(tmp_path), "--stage-only"]) == 2
    assert all(not r.calls for r in recs.values())


def test_stage_only_failure_exits_nonzero_and_records_nothing(tmp_path, fake_build, monkeypatch):
    recs = _register_recorders(monkeypatch, fail="DESTINATION_FAILED:x")
    _pack(tmp_path, "2026-12-21")
    assert dsp.main(["--date", "2026-12-21", "--root", str(tmp_path), "--stage-only", "--platform", "instagram"]) == 3
    assert len(recs["instagram"].calls) == 1
    assert not (tmp_path / "daily-social" / "2026-12-21" / "posted.json").exists()


def test_stage_only_refuses_more_than_one_item(tmp_path):
    with pytest.raises(SystemExit):
        dsp.main(["--date", "2026-12-21", "--root", str(tmp_path), "--stage-only", "--limit", "2"])


@pytest.mark.parametrize("other", ["--live", "--dry-run"])
def test_stage_only_is_mutually_exclusive(tmp_path, other):
    with pytest.raises(SystemExit):
        dsp.main(["--date", "2026-12-21", "--root", str(tmp_path), "--stage-only", other])


@pytest.mark.parametrize("cfg_patch,expected", [
    ({"live_enabled": False}, "ADAPTER_NOT_VERIFIED"),
    ({"live_enabled": "yes"}, "ADAPTER_NOT_VERIFIED"),
    ({"verified_adapters": []}, "ADAPTER_NOT_VERIFIED"),
    ({"verified_adapters": ["instagram"]}, "ADAPTER_NOT_VERIFIED"),
])
def test_live_refuses_when_any_non_x_gate_is_false(tmp_path, fake_build, monkeypatch, cfg_patch, expected):
    recs = _register_recorders(monkeypatch)
    _pack(tmp_path, "2026-12-21")
    import tools.pack_posted as pp
    recorded = []
    monkeypatch.setattr(pp, "record_pack_post", lambda *a, **k: recorded.append(a))
    cfg = dict(dsp.DEFAULT_CONFIG, live_enabled=True, verified_adapters=["tiktok"])
    cfg.update(cfg_patch)
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=cfg)
    res = dsp.execute(tmp_path, plan, live=True, cfg=cfg)
    assert res["tiktok"] == {"refused": expected}
    assert not recs["tiktok"].calls
    assert not any(r[2] == "tiktok" for r in recorded)  # other verified platforms may post; tiktok must not
    assert not (tmp_path / "daily-social" / "2026-12-21" / "posted.json").exists()


def test_live_refuses_without_cli_live_flag(tmp_path, fake_build, monkeypatch):
    recs = _register_recorders(monkeypatch)
    _pack(tmp_path, "2026-12-21")
    cfg = dict(dsp.DEFAULT_CONFIG, live_enabled=True, verified_adapters=list(dsp.PLATFORMS), auto_post_x=True)
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=cfg)
    res = dsp.execute(tmp_path, plan, live=False, cfg=cfg)
    assert all(v.get("dry_run") for v in res.values())
    assert all(not r.calls for r in recs.values())


def test_x_needs_auto_post_x_even_if_plan_says_post(tmp_path, fake_build, monkeypatch):
    recs = _register_recorders(monkeypatch)
    _pack(tmp_path, "2026-12-21")
    cfg = dict(dsp.DEFAULT_CONFIG, live_enabled=True, verified_adapters=["x"], auto_post_x=False)
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=cfg)
    assert plan["platforms"]["x"]["action"] == "skip_x_needs_confirmation"
    plan["platforms"]["x"]["action"] = "post"  # a tampered/stale plan still cannot post
    res = dsp.execute(tmp_path, plan, live=True, cfg=cfg)
    assert res["x"] == {"refused": "AUTO_POST_X_OFF"}
    assert not recs["x"].calls
    assert dsp.live_refusal("x", dict(cfg, auto_post_x="true"), True) == "AUTO_POST_X_OFF"


def test_live_posts_only_when_every_gate_holds_and_records_after_url(tmp_path, fake_build, monkeypatch):
    recs = _register_recorders(monkeypatch)
    pack = _pack(tmp_path, "2026-12-21")
    import tools.pack_posted as pp
    recorded = []
    monkeypatch.setattr(pp, "record_pack_post", lambda *a, **k: recorded.append(a))
    cfg = dict(dsp.DEFAULT_CONFIG, live_enabled=True, verified_adapters=["tiktok", "x"], auto_post_x=True)
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=cfg)
    res = dsp.execute(tmp_path, plan, live=True, cfg=cfg)
    assert res["tiktok"]["posted"][0]["item"] == "EN-tiktok" and res["x"]["posted"][0]["item"] == "EN-x"
    assert res["facebook"] == {"refused": "ADAPTER_NOT_VERIFIED"} and res["instagram"] == {"refused": "ADAPTER_NOT_VERIFIED"}
    assert not recs["facebook"].calls and not recs["instagram"].calls
    assert [r[1] for r in recorded] == ["EN-tiktok", "EN-x"]
    assert "stage_only" not in recs["tiktok"].calls[0]
    assert pack.exists()


def test_live_adapter_failure_records_nothing(tmp_path, fake_build, monkeypatch):
    _register_recorders(monkeypatch, fail="CONFIRMATION_URL_NOT_PUBLISHED")
    _pack(tmp_path, "2026-12-21")
    import tools.pack_posted as pp
    recorded = []
    monkeypatch.setattr(pp, "record_pack_post", lambda *a, **k: recorded.append(a))
    cfg = dict(dsp.DEFAULT_CONFIG, live_enabled=True, verified_adapters=["tiktok"])
    plan = dsp.plan_day(tmp_path, "2026-12-21", roll={"map": {}}, cfg=cfg)
    res = dsp.execute(tmp_path, plan, live=True, cfg=cfg)
    assert res["tiktok"] == {"posted": [], "failed": "CONFIRMATION_URL_NOT_PUBLISHED"}
    assert not recorded


def test_cli_live_with_default_config_refuses_everything(tmp_path, fake_build, monkeypatch):
    recs = _register_recorders(monkeypatch)
    _pack(tmp_path, "2026-12-21")
    assert dsp.main(["--date", "2026-12-21", "--root", str(tmp_path), "--live"]) == 0
    assert all(not r.calls for r in recs.values())
    assert not (tmp_path / "daily-social" / "2026-12-21" / "posted.json").exists()


# ---- the Playwright adapter wrapper (no real browser) --------------------------------------

def _fake_playwright(monkeypatch, run_result, seen):
    import sys
    import types
    import tools.social_composer_adapters as sca

    class Browser:
        contexts = ["CTX"]

        def close(self):  # must never be called: we only attach
            raise AssertionError("browser.close() called")

    class Chromium:
        def connect_over_cdp(self, url):
            seen["cdp"] = url
            return Browser()

    class PW:
        chromium = Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    mod = types.ModuleType("playwright.sync_api")
    mod.sync_playwright = lambda: PW()
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", mod)

    def fake_run(platform, context, media, caption, **kw):
        seen.update(platform=platform, context=context, media=media, caption=caption, **kw)
        return run_result

    monkeypatch.setattr(sca, "run_adapter", fake_run)


def _media_pack(tmp_path):
    pack = tmp_path / "pack"
    (pack / "media").mkdir(parents=True)
    (pack / "media" / "EN-tiktok.mp4").write_bytes(b"x")
    (pack / "media" / "EN-still.png").write_bytes(b"x")
    items = [
        {"id": "EN-tiktok", "platform": "tiktok", "caption": "cap t", "media": ["media/EN-tiktok.mp4"]},
        {"id": "EN-facebook", "platform": "facebook", "caption": "cap f", "media": ["media/EN-still.png"]},
        {"id": "EN-x", "platform": "x", "caption": "cap x", "media": []},
        {"id": "EN-instagram", "platform": "instagram", "caption": "", "media": ["media/EN-still.png"]},
    ]
    (pack / "manifest.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    return pack


def test_adapter_stage_only_passes_stage_only_and_not_cli_live(tmp_path, monkeypatch):
    seen = {}
    _fake_playwright(monkeypatch, {"staged": True, "posted": False, "postUrl": "", "reason": "STAGE_ONLY", "steps": []}, seen)
    pack = _media_pack(tmp_path)
    cfg = dict(dsp.DEFAULT_CONFIG)
    url = dsp.make_playwright_adapter("tiktok")(pack=pack, item="EN-tiktok", cdp_url="http://127.0.0.1:9222",
                                                config=cfg, stage_only=True)
    assert url == "STAGED:" and not url.startswith("http")
    assert seen["stage_only"] is True and seen["cli_live"] is False and seen["cdp"] == "http://127.0.0.1:9222"
    assert seen["media"].endswith("EN-tiktok.mp4") and seen["caption"] == "cap t" and seen["context"] == "CTX"


def test_adapter_live_returns_confirmed_url_and_fails_otherwise(tmp_path, monkeypatch):
    seen = {}
    _fake_playwright(monkeypatch, {"staged": True, "posted": True, "postUrl": "https://x.test/p/1", "reason": ""}, seen)
    pack = _media_pack(tmp_path)
    fn = dsp.make_playwright_adapter("facebook")
    assert fn(pack=pack, item="EN-facebook", cdp_url="u", config=dict(dsp.DEFAULT_CONFIG)) == "https://x.test/p/1"
    assert seen["cli_live"] is True and seen["stage_only"] is False
    _fake_playwright(monkeypatch, {"staged": True, "posted": False, "postUrl": "", "reason": "NOT_LIVE_CLI"}, {})
    with pytest.raises(dsp.AdapterFailed, match="NOT_LIVE_CLI"):
        fn(pack=pack, item="EN-facebook", cdp_url="u", config=dict(dsp.DEFAULT_CONFIG))


def test_adapter_rejects_bad_items(tmp_path, monkeypatch):
    _fake_playwright(monkeypatch, {"staged": True}, {})
    pack = _media_pack(tmp_path)
    tt = dsp.make_playwright_adapter("tiktok")
    with pytest.raises(dsp.AdapterFailed, match="ITEM_NOT_IN_MANIFEST"):
        tt(pack=pack, item="NOPE-tiktok", cdp_url="u", config={}, stage_only=True)
    with pytest.raises(dsp.AdapterFailed, match="ITEM_PLATFORM_MISMATCH"):
        tt(pack=pack, item="EN-facebook", cdp_url="u", config={}, stage_only=True)
    with pytest.raises(dsp.AdapterFailed, match="CAPTION_MISSING"):
        dsp.make_playwright_adapter("instagram")(pack=pack, item="EN-instagram", cdp_url="u", config={}, stage_only=True)


def test_pick_media_stays_inside_pack_and_x_may_be_text_only(tmp_path):
    pack = _media_pack(tmp_path)
    (tmp_path / "outside.mp4").write_bytes(b"x")
    assert dsp.pick_media(pack, {"media": []}, "x") == ""
    with pytest.raises(dsp.AdapterFailed):
        dsp.pick_media(pack, {"media": []}, "facebook")
    with pytest.raises(dsp.AdapterFailed, match="NO_MP4_MEDIA"):
        dsp.pick_media(pack, {"media": ["media/EN-still.png"]}, "tiktok")
    with pytest.raises(dsp.AdapterFailed, match="MEDIA_UNAVAILABLE"):
        dsp.pick_media(pack, {"media": ["../outside.mp4"]}, "tiktok")
    with pytest.raises(dsp.AdapterFailed, match="MEDIA_UNAVAILABLE"):
        dsp.pick_media(pack, {"media": ["media/missing.mp4"]}, "tiktok")


def test_adapter_without_playwright_installed_fails_closed(tmp_path, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    pack = _media_pack(tmp_path)
    with pytest.raises(dsp.AdapterFailed, match="PLAYWRIGHT_NOT_INSTALLED"):
        dsp.make_playwright_adapter("tiktok")(pack=pack, item="EN-tiktok", cdp_url="u", config={}, stage_only=True)
