"""chapterPicks = the chapters the items actually use; newestLiveChapters keeps the newest-live view."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from tools.weekday_cadence_config import WeekdayCadenceConfig
from tools.weekday_cadence_manifest import CadenceItem
from tools.weekday_cadence_runner import chapter_picks_from_items, run_cadence


def _item(novel, platform, chapter, rule="bank_day", day=2):
    return CadenceItem(id=f"{novel}-{platform}", platform=platform, novel=novel, source_chapter=chapter, source_platform="patreon",
                       pick_rule=rule, bank_day=day, copy_source="copy_bank")


def test_chapter_picks_lists_the_chapters_items_use():
    items = [_item("EN", "facebook", 130), _item("EN", "instagram", 130), _item("EN", "tiktok", 138, rule="recent_live", day=None),
             _item("EN", "x", None), _item("HP", "x", 148)]
    picks = chapter_picks_from_items(items)
    assert picks["EN"]["chapters"] == [130, 138] and picks["EN"]["source_chapter"] is None
    assert picks["EN"]["platforms"]["facebook"]["pick_rule"] == "bank_day" and picks["EN"]["platforms"]["tiktok"]["pick_rule"] == "recent_live"
    assert "x" not in picks["EN"]["platforms"]                    # an item with no chapter is not a pick
    assert picks["HP"]["chapters"] == [148] and picks["HP"]["source_chapter"] == 148


def test_manifest_top_level_picks_are_bank_day_chapters_and_newest_live_is_kept(tmp_path: Path):
    from tools.weekday_cadence_captions import parse_copy_bank

    still = tmp_path / "en.png"; still.write_bytes(b"png")
    records = {"chapters": {"EN-130": {"abbr": "EN", "chapter": 130, "patreonExists": True},
                            "EN-138": {"abbr": "EN", "chapter": 138, "patreonExists": True}}}
    bank = parse_copy_bank("""# Weekday copy bank
- Items tagged **[APPROVAL: needs David's approval for media]** show Kai, Kael, Liang or Jarek on screen.

## Day 2 (Week 1, Tuesday)
**FB/IG post** [source EN-130] [no governed characters]
- Text: Chapter 130 of Eternal Nexus is live on Patreon. Link in bio.

**TikTok** [source EN-130] [no governed characters]
- Caption: Chapter 130 of Eternal Nexus is live on Patreon. Link in bio.

**X post** [source EN-130]
ch 130 is up on Patreon, link in bio #webnovel
""")
    cfg = WeekdayCadenceConfig(novels=("EN",))                                    # default pick mode = bank_day
    run_cadence(target=date(2026, 12, 8), stage="pack", dry_run=True, config=cfg, out_root=tmp_path, records=records,
                source_commit="t", stills={"EN": still}, copy_bank=bank)
    data = json.loads((tmp_path / "daily-social" / "2026-12-08" / "manifest.json").read_text(encoding="utf-8"))
    used = {i["source_chapter"] for i in data["items"] if i["source_chapter"] is not None}
    assert used == {130}
    assert data["chapterPicks"]["EN"]["chapters"] == [130]                        # what the items use
    assert data["newestLiveChapters"]["EN"]["source_chapter"] == 138              # the newest live chapter, kept separately
