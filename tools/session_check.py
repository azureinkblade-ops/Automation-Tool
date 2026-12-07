"""Read-only sign-in and readiness check, written for agents to relay.

Scheduled (AzureInkbladeSessionCheck) at 07:30, 18:00 and 20:00. Each run:

1. Uses tools.platform_sign_in_check on the helper Chrome (CDP 127.0.0.1:9222): opens a NEW tab on
   the Royal Road author dashboard and the Patreon creator posts page, reads only the final
   host+path (login redirect or not), then closes that tab. No cookies, storage, or query strings are
   read. Refuses while the release worker is active (fail closed). Never signs in.
2. Probes :8765 and :9222 (TCP), and counts the next weekday pack's postable items with
   tools.daily_pack_build.postable_items against its manifest.
3. Writes grok-jobs/watchdog/sessions.json, and grok-jobs/watchdog/ALERT.txt listing every failing
   item with the one step that fixes it. When nothing fails, an ALERT.txt this tool wrote is removed.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SITE_KEYS = {"royalroad": "royal_road", "patreon": "patreon"}
SITE_LABELS = {"royal_road": "Royal Road", "patreon": "Patreon"}
ALERT_MARKER = "# written by tools/session_check.py"

FIX_STEPS = {
    "royal_road": "In the Automation Tool Chrome (the 9222 window), sign in to Royal Road at https://www.royalroad.com/account/login, then open the author dashboard once.",
    "patreon": "In the Automation Tool Chrome (the 9222 window), sign in to Patreon at https://www.patreon.com/login, then open your creator posts page once.",
    "app_8765": "Double-click start.bat in C:\\Users\\David\\Documents\\Automation tool (the watchdog also retries every 10 minutes).",
    "cdp_9222": "Run scripts\\launch_chrome_helper.ps1 (or 'Launch Chrome With Helper.bat'); if the profile picker shows, pick the Default profile.",
    "pack": "Ask Coder to rebuild or re-review the held items for that date (python -m tools.daily_pack_build --status shows why).",
    "sessions_unknown": "Rerun tools/session_check.py after the release worker finishes (it will not check while a release is running).",
}


def port_listening(port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def next_weekday(today: _dt.date) -> _dt.date:
    day = today + _dt.timedelta(days=1)
    while day.weekday() >= 5:
        day += _dt.timedelta(days=1)
    return day


def pack_postable_summary(root: Path, date: str,
                          postable_fn: Callable[[Path], list[str]] | None = None) -> dict[str, Any]:
    pack = root / "daily-social" / date
    info: dict[str, Any] = {"date": date, "path": str(pack), "exists": pack.is_dir()}
    if not pack.is_dir():
        info.update({"total": 0, "postable": 0, "fully_postable": False, "held": [], "reason": "PACK_MISSING"})
        return info
    try:
        manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
        ids = [str(i.get("id")) for i in (manifest.get("items") or []) if isinstance(i, dict)]
    except Exception as exc:
        info.update({"total": 0, "postable": 0, "fully_postable": False, "held": [],
                     "reason": f"MANIFEST_UNREADABLE:{type(exc).__name__}"})
        return info
    try:
        if postable_fn is None:
            from tools.daily_pack_build import postable_items
            postable_fn = postable_items
        ok_ids = list(postable_fn(pack))
    except Exception as exc:
        info.update({"total": len(ids), "postable": 0, "fully_postable": False, "held": ids,
                     "reason": f"POSTABLE_CHECK_FAILED:{type(exc).__name__}"})
        return info
    held = [i for i in ids if i not in ok_ids]
    info.update({"total": len(ids), "postable": len(ok_ids), "held": held,
                 "fully_postable": bool(ids) and not held, "reason": "" if not held else "ITEMS_HELD"})
    return info


def sessions_from_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """Map platform_sign_in_check output to {site: {"signed_in": bool|None, "url": host+path}}."""
    sites: dict[str, Any] = {key: {"signed_in": None, "url": ""} for key in SITE_LABELS}
    for target in result.get("targets") or []:
        key = SITE_KEYS.get(str(target.get("id")))
        if key:
            sites[key] = {"signed_in": bool(target.get("signedIn")), "url": str(target.get("url") or "")}
    return sites


def build_alerts(sites: Mapping[str, Any], app_up: bool, cdp_up: bool, pack: Mapping[str, Any],
                 check_reason: str = "") -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []
    if not app_up:
        alerts.append({"item": "App server on :8765 is down", "fix": FIX_STEPS["app_8765"]})
    if not cdp_up:
        alerts.append({"item": "Automation Chrome on :9222 is down", "fix": FIX_STEPS["cdp_9222"]})
    for key, label in SITE_LABELS.items():
        state = (sites.get(key) or {}).get("signed_in")
        if state is False:
            alerts.append({"item": f"{label} is signed out in the 9222 Chrome", "fix": FIX_STEPS[key]})
    if cdp_up and any((sites.get(k) or {}).get("signed_in") is None for k in SITE_LABELS):
        why = f" ({check_reason})" if check_reason else ""
        alerts.append({"item": f"Sign-in state could not be checked{why}", "fix": FIX_STEPS["sessions_unknown"]})
    if not pack.get("fully_postable"):
        held = ", ".join(pack.get("held") or []) or pack.get("reason") or "unknown"
        alerts.append({
            "item": f"Pack {pack.get('date')} is not fully postable: {pack.get('postable', 0)}/{pack.get('total', 0)} (held: {held})",
            "fix": FIX_STEPS["pack"],
        })
    return alerts


def render_alert(alerts: list[Mapping[str, str]], checked_at: str) -> str:
    lines = [ALERT_MARKER, f"Automation Tool alert, checked {checked_at} (America/Phoenix).", ""]
    for n, a in enumerate(alerts, 1):
        lines.append(f"{n}. {a['item']}")
        lines.append(f"   Fix: {a['fix']}")
    lines.append("")
    return "\n".join(lines)


def write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def run(root: Path = ROOT, *, today: _dt.date | None = None,
        sign_in_fn: Callable[[], Mapping[str, Any]] | None = None,
        port_fn: Callable[[int], bool] = port_listening,
        postable_fn: Callable[[Path], list[str]] | None = None) -> dict[str, Any]:
    wd = root / "grok-jobs" / "watchdog"
    checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
    app_up = bool(port_fn(8765))
    cdp_up = bool(port_fn(9222))
    result: Mapping[str, Any] = {}
    if cdp_up:
        try:
            if sign_in_fn is None:
                from tools.platform_sign_in_check import run_sign_in_check
                sign_in_fn = run_sign_in_check
            result = sign_in_fn() or {}
        except Exception as exc:
            result = {"ok": False, "reason": f"check_error:{type(exc).__name__}", "targets": []}
    else:
        result = {"ok": False, "reason": "cdp_down", "targets": []}
    sites = sessions_from_result(result)
    date = next_weekday(today or _dt.date.today()).isoformat()
    pack = pack_postable_summary(root, date, postable_fn)
    reason = str(result.get("reason") or ("" if result.get("ok") else result.get("message") or ""))
    alerts = build_alerts(sites, app_up, cdp_up, pack, reason)
    payload = {
        "checked_at": checked_at,
        "royal_road": sites["royal_road"],
        "patreon": sites["patreon"],
        "signed_in": {k: v["signed_in"] for k, v in sites.items()},
        "check_reason": reason,
        "app_8765_up": app_up,
        "cdp_9222_up": cdp_up,
        "next_pack": pack,
        "alert": bool(alerts),
        "alerts": alerts,
    }
    write_json_atomic(wd / "sessions.json", payload)
    alert_path = wd / "ALERT.txt"
    if alerts:
        tmp = alert_path.with_name("ALERT.txt.tmp")
        tmp.write_text(render_alert(alerts, checked_at), encoding="utf-8")
        os.replace(tmp, alert_path)
    elif alert_path.exists():
        try:
            if alert_path.read_text(encoding="utf-8").startswith(ALERT_MARKER):
                alert_path.unlink()
        except OSError:
            pass
    return payload


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only Royal Road / Patreon sign-in and readiness check")
    ap.add_argument("--root", default=None)
    args = ap.parse_args(argv)
    payload = run(Path(args.root).resolve() if args.root else ROOT)
    print(json.dumps({"signed_in": payload["signed_in"], "alert": payload["alert"],
                      "next_pack": {k: payload["next_pack"].get(k) for k in ("date", "postable", "total")}}))
    return 1 if payload["alert"] else 0


if __name__ == "__main__":
    sys.exit(main())
