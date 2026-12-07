"""Windows multiprocess stress for posted.json locking.

16 writer processes, default 170 rounds. Each round writes 16 distinct items.
Reports lost updates and uncaught errors. Does not touch live daily-social packs.

  python -m tools.pack_posted_stress --rounds 170 --writers 16
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

DATE = "2026-12-08"


def _write_one(args: tuple[str, int, int]) -> dict:
    pack, item_i, round_i = args
    try:
        from tools.pack_posted import record_pack_post

        record_pack_post(
            pack,
            f"item-{item_i}",
            "tiktok",
            f"https://t.example/r{round_i}-i{item_i}",
            f"2026-12-08T09:00:{item_i:02d}-07:00",
        )
        return {"ok": True, "item": item_i, "round": round_i}
    except Exception as exc:  # report, never swallow
        return {
            "ok": False,
            "item": item_i,
            "round": round_i,
            "error": f"{type(exc).__name__}: {exc}",
            "trace": traceback.format_exc(),
        }


def run_stress(rounds: int = 170, writers: int = 16, work: Path | None = None) -> dict:
    root = Path(work) if work else Path(tempfile.mkdtemp(prefix="pack-posted-stress-"))
    pack = root / "daily-social" / DATE
    pack.mkdir(parents=True, exist_ok=True)
    items = [{"id": f"item-{i}", "platform": "tiktok", "status": "ready", "media": []} for i in range(writers)]
    (pack / "manifest.json").write_text(json.dumps({"status": "ready", "items": items}), encoding="utf-8")

    lost_rounds = 0
    lost_records = 0
    errors: list[dict] = []
    started = time.perf_counter()
    # One pool reused across rounds (16 workers).
    with ProcessPoolExecutor(max_workers=writers) as pool:
        for rnd in range(rounds):
            posted = pack / "posted.json"
            if posted.exists():
                posted.unlink()
            lock = pack / "posted.json.lock"
            if lock.exists():
                try:
                    lock.unlink()
                except OSError:
                    pass
            futs = [pool.submit(_write_one, (str(pack), i, rnd)) for i in range(writers)]
            results = [f.result() for f in as_completed(futs)]
            for row in results:
                if not row.get("ok"):
                    errors.append(row)
            from tools.pack_posted import read_posted

            posts = read_posted(pack)["posts"]
            got = {str(p.get("item")) for p in posts}
            want = {f"item-{i}" for i in range(writers)}
            missing = sorted(want - got, key=lambda s: int(s.split("-")[1]))
            if missing:
                lost_rounds += 1
                lost_records += len(missing)
    elapsed = time.perf_counter() - started
    summary = {
        "rounds": rounds,
        "writers": writers,
        "lost_rounds": lost_rounds,
        "lost_records": lost_records,
        "uncaught_errors": len(errors),
        "errors": errors[:20],
        "seconds": round(elapsed, 2),
        "work": str(root),
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="posted.json lock stress (multiprocess)")
    ap.add_argument("--rounds", type=int, default=170)
    ap.add_argument("--writers", type=int, default=16)
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv)
    summary = run_stress(rounds=args.rounds, writers=args.writers)
    print(json.dumps(summary, indent=1))
    if not args.keep:
        try:
            shutil.rmtree(summary["work"], ignore_errors=True)
        except OSError:
            pass
    return 1 if summary["lost_records"] or summary["uncaught_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
