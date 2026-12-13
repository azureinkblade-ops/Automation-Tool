"""Local weekday social poster for the daily packs (zero Grok Bot usage).

Plans and (once adapters are verified) posts one day's pack per platform:

* Which pack: grok-jobs/social-poster/roll_forward.json maps a posting date to an older
  source pack date (Social's roll-forward). Unmapped dates post their own pack.
* What may post: postable_items(pack, platform=p) intersected with a strict suffix match
  (-tiktok / -instagram / -facebook / -x) and the manifest item's own platform.
* Fails closed (nothing posts for the pack) when posted.json exists but is unreadable, when
  APPROVED.json is missing or approval_problems is non-empty, or the pack is missing.
* --dry-run is the default (no browser is opened). Live mode needs ALL of: --live, live_enabled: true
  in the config, the platform listed in verified_adapters, a registered adapter, and for X
  auto_post_x: true. Any false gate refuses that platform (nothing is clicked or recorded).
* --stage-only (mutually exclusive with --live / --dry-run) stages at most ONE item through the
  Playwright adapter with stage_only=True: attaches media and fills the caption in a tab it opens,
  never clicks Publish/Post, never writes posted.json, and closes the tab it opened.
* The Playwright adapters (tools/social_composer_adapters.py) are registered through
  register_playwright_adapters(); registering is not permission: the gates above still decide.
  Records go through tools.pack_posted.record_pack_post and only after a confirmed post URL.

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

# platform -> adapter(pack=, item=, cdp_url=, config=, stage_only=False) -> post URL ("" when staged only).
# Filled by register_playwright_adapters() below. Registered != allowed: see live_refusal().
ADAPTERS: dict[str, Callable[..., str]] = {}


class FailClosed(Exception):
    pass


class AdapterFailed(Exception):
    """An adapter could not stage/post an item. Never recorded as posted."""


def _manifest_media_rels(item: dict[str, Any]) -> list[str]:
    media = item.get("media")
    if isinstance(media, str):
        raw: list[Any] = [media]
    elif isinstance(media, dict):
        raw = list(media.values())
    elif isinstance(media, list):
        raw = [m.get("path") if isinstance(m, dict) else m for m in media]
    else:
        raw = []
    return [str(r) for r in raw if isinstance(r, str) and r.strip()]


def pick_media(pack: Path, item: dict[str, Any], platform: str) -> str:
    """Absolute path of the item's media inside the pack ("" for a text-only X post)."""
    rels = _manifest_media_rels(item)
    if platform == "tiktok":
        rels = [r for r in rels if r.lower().endswith(".mp4")]
    if not rels:
        if platform == "x":
            return ""
        raise AdapterFailed("NO_MP4_MEDIA" if platform == "tiktok" else "NO_MEDIA")
    base = pack.resolve()
    path = (pack / rels[0]).resolve()
    if base not in path.parents or not path.is_file() or path.stat().st_size <= 0:
        raise AdapterFailed("MEDIA_UNAVAILABLE")
    return str(path)


def make_playwright_adapter(platform: str) -> Callable[..., str]:
    def adapter(*, pack: Path, item: str, cdp_url: str, config: dict[str, Any] | None = None,
                stage_only: bool = False, **_: Any) -> str:
        from tools import social_composer_adapters as sca
        cfg = config if config is not None else load_config(ROOT)
        entry = manifest_items(Path(pack)).get(item)
        if entry is None:
            raise AdapterFailed("ITEM_NOT_IN_MANIFEST")
        if not item.endswith("-" + platform) or str(entry.get("platform") or "").lower() != platform:
            raise AdapterFailed("ITEM_PLATFORM_MISMATCH")
        caption = str(entry.get("caption") or "").strip()
        if not caption:
            raise AdapterFailed("CAPTION_MISSING")
        media = pick_media(Path(pack), entry, platform)
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise AdapterFailed("PLAYWRIGHT_NOT_INSTALLED")
        with sync_playwright() as pw:
            # Attach only; never browser.close() (that would not be ours to close).
            browser = pw.chromium.connect_over_cdp(cdp_url)
            if not browser.contexts:
                raise AdapterFailed("NO_BROWSER_CONTEXT")
            out = sca.run_adapter(platform, browser.contexts[0], media, caption, config=cfg,
                                  cli_live=not stage_only, stage_only=stage_only)
        if stage_only:
            if not out.get("staged"):
                raise AdapterFailed(str(out.get("reason") or "STAGE_FAILED"))
            return "STAGED:" + ",".join(out.get("steps") or [])  # not a URL: never recorded as posted
        if not out.get("posted") or not out.get("postUrl"):
            raise AdapterFailed(str(out.get("reason") or "NOT_POSTED"))
        return str(out["postUrl"])

    adapter.__name__ = f"{platform}_playwright_adapter"
    return adapter


def register_playwright_adapters(registry: dict[str, Callable[..., str]] | None = None) -> dict[str, Callable[..., str]]:
    """Register the four Playwright adapters (does not enable posting; execute() gates decide)."""
    reg = ADAPTERS if registry is None else registry
    for plat in PLATFORMS:
        reg.setdefault(plat, make_playwright_adapter(plat))
    return reg


register_playwright_adapters()


def live_refusal(plat: str, cfg: dict[str, Any], live: bool,
                 registry: dict[str, Callable[..., str]] | None = None) -> str | None:
    """None only when ALL gates hold: --live, live_enabled is True, platform verified, adapter
    registered and (for x) auto_post_x is True. Otherwise the refusal code."""
    reg = ADAPTERS if registry is None else registry
    if not live:
        return "NOT_LIVE_CLI"
    if cfg.get("live_enabled") is not True:
        return "ADAPTER_NOT_VERIFIED"
    verified = [str(p).lower() for p in (cfg.get("verified_adapters") or [])]
    if plat not in verified or plat not in reg:
        return "ADAPTER_NOT_VERIFIED"
    if plat == "x" and cfg.get("auto_post_x") is not True:
        return "AUTO_POST_X_OFF"
    return None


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
            if plat == "x" and cfg.get("auto_post_x") is not True:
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
        refusal = live_refusal(plat, cfg, live)
        if refusal:
            results[plat] = {"refused": refusal}
            continue
        from tools.pack_posted import record_pack_post
        pack = Path(plan["pack_dir"])
        done = []
        failed = ""
        for item in entry["items"]:
            check_posted_readable(pack)
            try:
                url = ADAPTERS[plat](pack=pack, item=item, cdp_url=cfg["cdp_url"], config=cfg)
            except AdapterFailed as exc:
                failed = str(exc)
                break
            if not url:
                failed = "NO_POST_URL"
                break
            record_pack_post(pack, item, plat, url, dt.datetime.now().astimezone().isoformat(timespec="seconds"))
            done.append({"item": item, "url": url})
        results[plat] = {"posted": done, "failed": failed} if failed else {"posted": done}
    return results


def stage_one(plan: dict[str, Any], *, cfg: dict[str, Any], platforms: list[str] | None = None,
              limit: int = 1) -> dict[str, Any]:
    """Stage (never publish, never record) at most one item through its adapter with stage_only=True."""
    if limit != 1:
        raise ValueError("stage-only stages at most one item (limit must be 1)")
    order = [p for p in PLATFORMS if not platforms or p in platforms]
    for plat in order:
        entry = plan.get("platforms", {}).get(plat)
        if not entry or not entry["items"]:
            continue
        adapter = ADAPTERS.get(plat)
        if adapter is None:
            return {"platform": plat, "refused": "ADAPTER_NOT_REGISTERED"}
        item = entry["items"][0]
        try:
            note = adapter(pack=Path(plan["pack_dir"]), item=item, cdp_url=cfg["cdp_url"], config=cfg, stage_only=True)
        except AdapterFailed as exc:
            return {"platform": plat, "item": item, "staged": False, "failed": str(exc)}
        out: dict[str, Any] = {"platform": plat, "item": item, "staged": True, "published": False}
        if isinstance(note, str) and note.startswith("STAGED:"):
            out["steps"] = note[len("STAGED:"):].split(",")
        return out
    return {"staged": False, "skipped": "NO_ELIGIBLE_ITEM"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Local weekday social poster (dry-run by default).")
    ap.add_argument("--date", default=dt.date.today().isoformat(), help="posting date (YYYY-MM-DD)")
    ap.add_argument("--platform", action="append", choices=PLATFORMS)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True)
    g.add_argument("--live", action="store_true")
    g.add_argument("--stage-only", dest="stage_only", action="store_true",
                   help="stage ONE item through its adapter (no Publish, no posted.json)")
    ap.add_argument("--limit", type=int, default=1, help="items to stage with --stage-only (only 1 is allowed)")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--init", action="store_true", help="write default config.json / roll_forward.json if absent")
    a = ap.parse_args(argv)
    if a.stage_only and a.limit != 1:
        ap.error("--stage-only stages at most one item (--limit 1)")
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
    plan["mode"] = "live" if a.live else ("stage_only" if a.stage_only else "dry_run")
    staged_ok = True
    if plan["ok"] and a.stage_only:
        plan["stage"] = stage_one(plan, cfg=cfg, platforms=a.platform, limit=a.limit)
        staged_ok = plan["stage"].get("staged") is True
    elif plan["ok"]:
        plan["results"] = execute(root, plan, live=bool(a.live), cfg=cfg)
    runs = job / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    (runs / f"{a.date}-{plan['mode']}-{stamp}.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
    print(json.dumps(plan, indent=2))
    if not plan["ok"]:
        return 2
    return 0 if staged_ok else 3


if __name__ == "__main__":
    sys.exit(main())
