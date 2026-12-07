import datetime as dt
import json

from tools import session_check as sc


def _pack(tmp_path, date, ids):
    pack = tmp_path / "daily-social" / date
    pack.mkdir(parents=True)
    (pack / "manifest.json").write_text(json.dumps({"items": [{"id": i} for i in ids]}), encoding="utf-8")
    return pack


def _signin(rr, pat):
    return lambda: {"ok": True, "targets": [
        {"id": "patreon", "signedIn": pat, "url": "https://www.patreon.com/posts"},
        {"id": "royalroad", "signedIn": rr, "url": "https://www.royalroad.com/account/login"},
    ]}


def test_next_weekday_skips_weekend():
    assert sc.next_weekday(dt.date(2026, 12, 6)) == dt.date(2026, 12, 7)  # Sunday -> Monday
    assert sc.next_weekday(dt.date(2026, 12, 11)) == dt.date(2026, 12, 14)  # Friday -> Monday
    assert sc.next_weekday(dt.date(2026, 12, 7)) == dt.date(2026, 12, 8)


def test_all_good_writes_sessions_and_no_alert(tmp_path):
    _pack(tmp_path, "2026-12-07", ["a", "b"])
    out = sc.run(tmp_path, today=dt.date(2026, 12, 6), sign_in_fn=_signin(True, True),
                 port_fn=lambda p: True, postable_fn=lambda pack: ["a", "b"])
    assert out["alert"] is False
    saved = json.loads((tmp_path / "grok-jobs" / "watchdog" / "sessions.json").read_text())
    assert saved["royal_road"]["signed_in"] is True and saved["patreon"]["signed_in"] is True
    assert not (tmp_path / "grok-jobs" / "watchdog" / "ALERT.txt").exists()


def test_signed_out_and_held_items_alert_with_one_fix_each(tmp_path):
    _pack(tmp_path, "2026-12-07", ["a", "b", "c"])
    out = sc.run(tmp_path, today=dt.date(2026, 12, 6), sign_in_fn=_signin(False, True),
                 port_fn=lambda p: True, postable_fn=lambda pack: ["a"])
    assert out["signed_in"] == {"royal_road": False, "patreon": True}
    text = (tmp_path / "grok-jobs" / "watchdog" / "ALERT.txt").read_text()
    assert "Royal Road is signed out" in text
    assert "1/3 (held: b, c)" in text
    assert text.count("Fix:") == len(out["alerts"]) == 2


def test_ports_down_skip_browser_check_and_alert(tmp_path):
    _pack(tmp_path, "2026-12-07", ["a"])

    def never():
        raise AssertionError("must not touch CDP when 9222 is down")

    out = sc.run(tmp_path, today=dt.date(2026, 12, 6), sign_in_fn=never,
                 port_fn=lambda p: False, postable_fn=lambda pack: ["a"])
    items = [a["item"] for a in out["alerts"]]
    assert any(":8765" in i for i in items) and any(":9222" in i for i in items)
    assert out["royal_road"]["signed_in"] is None


def test_worker_active_refusal_is_reported_as_unknown(tmp_path):
    _pack(tmp_path, "2026-12-07", ["a"])
    out = sc.run(tmp_path, today=dt.date(2026, 12, 6),
                 sign_in_fn=lambda: {"ok": False, "reason": "worker_active", "targets": []},
                 port_fn=lambda p: True, postable_fn=lambda pack: ["a"])
    assert out["alert"] is True
    assert "worker_active" in out["alerts"][0]["item"]


def test_missing_pack_fails_closed(tmp_path):
    out = sc.run(tmp_path, today=dt.date(2026, 12, 6), sign_in_fn=_signin(True, True),
                 port_fn=lambda p: True, postable_fn=lambda pack: [])
    assert out["next_pack"]["reason"] == "PACK_MISSING"
    assert out["alert"] is True


def test_clears_only_its_own_alert_file(tmp_path):
    _pack(tmp_path, "2026-12-07", ["a"])
    alert = tmp_path / "grok-jobs" / "watchdog" / "ALERT.txt"
    alert.parent.mkdir(parents=True)
    alert.write_text("someone else's note", encoding="utf-8")
    sc.run(tmp_path, today=dt.date(2026, 12, 6), sign_in_fn=_signin(True, True),
           port_fn=lambda p: True, postable_fn=lambda pack: ["a"])
    assert alert.exists()
    alert.write_text(sc.ALERT_MARKER + "\nold", encoding="utf-8")
    sc.run(tmp_path, today=dt.date(2026, 12, 6), sign_in_fn=_signin(True, True),
           port_fn=lambda p: True, postable_fn=lambda pack: ["a"])
    assert not alert.exists()
