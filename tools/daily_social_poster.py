"""Local weekday social poster for the daily packs (zero Grok Bot usage).

Plans and (once adapters are verified) posts one day's pack per platform:

* Which pack: grok-jobs/social-poster/roll_forward.json maps a posting date to an older
  source pack date (Social's roll-forward). Unmapped dates post their own pack.
* What may post: postable_items(pack, platform=p) intersected with a strict suffix match
  (-tiktok / -instagram / -facebook / -x) and the manifest item's own platform.
* Fails closed (nothing posts for the pack) when posted.json exists but is unreadable, when
  APPROVED.json is missing or approval_problems is non-empty, or the pack is missing.
* --dry-run is the default. Live mode needs --live AND live_enabled: true in the config
  AND the platform listed in verified_adapters AND a registered adapter. X also needs auto_post_x.
* No live adapter is registered yet: live mode refuses every platform until a selector pass
  against the 9222 Chrome is done. Records go through tools.pack_posted.record_pack_post.

Never reads cookies, storage or credentials.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
PLATFORMS = ("tiktok", "instagram", "facebook", "x")
JOB_DIR_REL = Path("grok-jobs") / "social-poster"
DEFAULT_CONFIG: dict[str, Any] = {
    "live_enabled": False,
    "auto_post_x": False,
    "verified_adapters": [],
    "cdp_url": "http://127.0.0.1:9222",
    "packs_dir": "daily-social",
}
DEFAULT_ROLL_FORWARD: dict[str, Any] = {
    "note": "posting date -> source pack date. Unmapped dates post their own pack (normal from 2026-12-21).",
    "map": {
        "2026-12-14": {"pack": "2026-12-07", "reel": "scratch/reel-2026-12-07"},
        "2026-12-15": {"pack": "2026-12-08"},
        "2026-12-16": {"pack": "2026-12-09"},
        "2026-12-17": {"pack": "2026-12-10"},
        "2026-12-18": {"pack": "2026-12-11"},
    },
}

# Live adapters are registered here only after a verified selector pass. Empty on purpose.
ADAPTERS: dict[str, Callable[..., str]] = {}


class FailClosed(Exception):
    pass


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return json.loads(json.dumps(default))
    return json.loads(path.read_text(encoding="utf-8"))


def load_config(root: Path) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(_load_json(root / JOB_DIR_REL / "config.json", {}))
    return cfg


def load_roll_forward(root: Path) -> dict[str, Any]:
    try:
        data = _load_json(root / JOB_DIR_REL / "roll_forward.json", DEFAULT_ROLL_FORWARD)
    except Exception:
        raise FailClosed("ROLL_FORWARD_UNREADABLE")
    if not isinstance(data, dict) or not isinstance(data.get("map"), dict):
        raise FailClosed("ROLL_FORWARD_UNREADABLE")
    return data


def resolve_source(post_date: str, roll: dict[str, Any]) -> dict[str, Any]:
    dt.date.fromisoformat(post_date)
    entry = roll.get("map", {}).get(post_date)
    if entry is None:
        return {"pack": post_date, "reel": None, "mapped": False}
    if isinstance(entry, str):
        entry = {"pack": entry}
    dt.date.fromisoformat(str(entry["pack"]))
    return {"pack": str(entry["pack"]), "reel": entry.get("reel"), "mapped": True}


def check_posted_readable(pack: Path) -> None:
    p = pack / "posted.json"
    if not p.exists():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # unreadable must never read as "nothing posted"
        raise FailClosed(f"POSTED_JSON_UNREADABLE:{type(exc).__name__}")
    if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
        raise FailClosed("POSTED_JSON_BAD_SHAPE")


def check_approval(pack: Path) -> None:
    from tools.daily_pack_build import approval_problems, read_approval
    approval = read_approval(pack)
    if approval is None:
        raise FailClosed("NOT_APPROVED")
    problems = approval_problems(pack, approval)
    if problems:
        raise FailClosed("APPROVAL_PROBLEMS:" + ";".join(str(x) for x in problems)[:300])


def manifest_items(pack: Path) -> dict[str, dict[str, Any]]:
    data = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    return {str(i.get("id")): i for i in data.get("items", []) if isinstance(i, dict)}


def plan_day(root: Path, post_date: str, platforms: list[str] | None = None,
             cfg: dict[str, Any] | None = None, roll: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = cfg or load_config(root)
    plats = [p for p in (platforms or list(PLATFORMS)) if p in PLATFORMS]
    out: dict[str, Any] = {"post_date": post_date, "platforms": {}, "ok": False, "reel": None}
    try:
        roll = roll or load_roll_forward(root)
        src = resolve_source(post_date, roll)
        out["source"] = src
        pack = root / cfg["packs_dir"] / src["pack"]
        out["pack_dir"] = str(pack)
        if not (pack / "manifest.json").is_file():
            raise FailClosed("PACK_MISSING")
        check_posted_readable(pack)
        check_approval(pack)
        from tools.daily_pack_build import postable_items
        items = manifest_items(pack)
        for plat in plats:
            allowed = postable_items(pack, platform=plat)
            mine = [i for i in allowed if i.endswith("-" + plat)
                    and str(items.get(i, {}).get("platform") or "").lower() == plat]
            entry: dict[str, Any] = {"items": mine, "action": "post"}
            if plat == "x" and not cfg.get("auto_post_x"):
                entry["action"] = "skip_x_needs_confirmation"
            out["platforms"][plat] = entry
        if src.get("reel"):
            try:
                from tools.build_rotating_reel import check_reel_postable
                out["reel"] = {"dir": src["reel"], **check_reel_postable(root / src["reel"])}
            except Exception as exc:
                out["reel"] = {"dir": src["reel"], "ok": False, "error": f"{type(exc).__name__}:{exc}"[:200]}
        out["ok"] = True
    except FailClosed as exc:
        out["fail_closed"] = str(exc)
    return out


def execute(root: Path, plan: dict[str, Any], *, live: bool, cfg: dict[str, Any]) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for plat, entry in plan.get("platforms", {}).items():
        if not live:
            results[plat] = {"dry_run": True, "would_post": entry["items"] if entry["action"] == "post" else [],
                             "action": entry["action"], "logged_items": entry["items"]}
            continue
        if entry["action"] != "post":
            results[plat] = {"skipped": entry["action"], "logged_items": entry["items"]}
            continue
        if not cfg.get("live_enabled") or plat not in cfg.get("verified_adapters", []) or plat not in ADAPTERS:
            results[plat] = {"refused": "ADAPTER_NOT_VERIFIED"}
            continue
        from tools.pack_posted import record_pack_post
        pack = Path(plan["pack_dir"])
        done = []
        for item in entry["items"]:
            check_posted_readable(pack)
            url = ADAPTERS[plat](pack=pack, item=item, cdp_url=cfg["cdp_url"])
            record_pack_post(pack, item, plat, url, dt.datetime.now().astimezone().isoformat(timespec="seconds"))
            done.append({"item": item, "url": url})
        results[plat] = {"posted": done}
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Local weekday social poster (dry-run by default).")
    ap.add_argument("--date", default=dt.date.today().isoformat(), help="posting date (YYYY-MM-DD)")
    ap.add_argument("--platform", action="append", choices=PLATFORMS)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True)
    g.add_argument("--live", action="store_true")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--init", action="store_true", help="write default config.json / roll_forward.json if absent")
    a = ap.parse_args(argv)
    root = Path(a.root)
    job = root / JOB_DIR_REL
    if a.init:
        job.mkdir(parents=True, exist_ok=True)
        for name, val in (("config.json", DEFAULT_CONFIG), ("roll_forward.json", DEFAULT_ROLL_FORWARD)):
            if not (job / name).exists():
                (job / name).write_text(json.dumps(val, indent=2), encoding="utf-8")
    if dt.date.fromisoformat(a.date).weekday() >= 5:
        print(json.dumps({"post_date": a.date, "skipped": "WEEKEND"}))
        return 0
    cfg = load_config(root)
    plan = plan_day(root, a.date, a.platform, cfg)
    plan["mode"] = "live" if a.live else "dry_run"
    if plan["ok"]:
        plan["results"] = execute(root, plan, live=bool(a.live), cfg=cfg)
    runs = job / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    (runs / f"{a.date}-{plan['mode']}-{stamp}.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
    print(json.dumps(plan, indent=2))
    return 0 if plan["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
