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


def test_notifier_keeps_item_lines_mentioning_checked():
    assert lan.alert_body("Automation Tool alert, checked 08:00\n1. Session not checked while a release runs\n") == "1. Session not checked while a release runs"
    (w / "ALERT.txt").write_text("")
    assert lan.check(tmp_path, now=5, send=lambda t, b: sent.append(b))["reason"] == "NO_ALERT"
    assert json.loads((w / "notifier_state.json").read_text()) == {}


def test_notifier_dry_run_sends_nothing(tmp_path):
    w = tmp_path / "grok-jobs" / "watchdog"
    w.mkdir(parents=True)
    (w / "ALERT.txt").write_text("1. Pack missing\n")
    r = lan.check(tmp_path, dry_run=True, send=lambda t, b: (_ for _ in ()).throw(AssertionError()))
    assert r["reason"] == "DRY_RUN" and not (w / "notifier_state.json").exists()
