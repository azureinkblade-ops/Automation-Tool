"""Numbered bank days 11-20 from weekday-bank-v2, with v1-only behavior unchanged."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from tools.weekday_cadence_bank_days import (
    RULE_BANK_DAY,
    RULE_SUPPLEMENT_DAY,
    choose_for_platform,
    cycle_length_for_novel,
    effective_numbered_bank_days,
    supplement_chapters_in_file_order,
)
from tools.weekday_cadence_captions import (
    BankDateMismatchError,
    calendar_date_for_bank_day,
    load_copy_bank,
    load_copy_banks,
    parse_copy_bank,
)
from tools.weekday_cadence_config import BANK_DAY_START, COPY_BANK_RELATIVE, COPY_BANK_V2_RELATIVE, NUMBERED_BANK_DAYS


REPO = Path(".")
V1_PATH = REPO / COPY_BANK_RELATIVE
V2_PATH = REPO / COPY_BANK_V2_RELATIVE

V1_ONLY_BANK = """
## Day 1 (Week 1, Monday)
### EN: Eternal Nexus
**TikTok** [source EN-127] [no governed characters]
- Caption: Day 1 tiktok EN-127.
**FB/IG post** [source EN-127] [no governed characters]
- Text: Day 1 facebook EN-127.
**X post** [source EN-127]
day 1 x EN-127

## Day 10 (Week 2, Friday)
### EN: Eternal Nexus
**FB/IG post** [source EN-136] [no governed characters]
- Text: Day 10 facebook EN-136.

## Supplement: newly confirmed live chapters (EN-139, EN-140)
- No item in this section shows Kai, Kael, Liang or Jarek on screen, so none carry the approval tag.
### EN: Eternal Nexus
**FB/IG post** [source EN-139]
- Text: Supplement facebook EN-139.
**FB/IG post** [source EN-140]
- Text: Supplement facebook EN-140.
"""

COMBINED_BANK = """
## Day 1 (Week 1, Monday)
### EN: Eternal Nexus
**FB/IG post** [source EN-127] [no governed characters]
- Text: v1 day 1 facebook EN-127.

## Day 10 (Week 2, Friday)
### EN: Eternal Nexus
**FB/IG post** [source EN-136] [no governed characters]
- Text: v1 day 10 facebook EN-136.

## Day 11 (Week 3, Monday)
Date: 2026-12-21
### EN: Eternal Nexus
**FB/IG post** [source EN-116] [no governed characters]
- Text: v2 day 11 facebook EN-116.
**X post** [source EN-116]
v2 day 11 x EN-116 is up on Patreon, link in bio #webnovel #cultivation

## Day 20 (Week 4, Friday)
Date: 2027-01-01
### EN: Eternal Nexus
**FB/IG post** [source EN-121] [no governed characters]
- Text: v2 day 20 facebook EN-121.

## Supplement: newly confirmed live chapters (EN-139, EN-140)
- No item in this section shows Kai, Kael, Liang or Jarek on screen, so none carry the approval tag.
### EN: Eternal Nexus
**FB/IG post** [source EN-139]
- Text: Supplement facebook EN-139.
**FB/IG post** [source EN-140]
- Text: Supplement facebook EN-140.
"""


def _live(*chapters: int):
    allowed = set(chapters)
    return lambda _novel, chapter: chapter in allowed


def test_calendar_dates_for_days_11_and_20():
    assert calendar_date_for_bank_day(1, BANK_DAY_START) == date(2026, 12, 7)
    assert calendar_date_for_bank_day(11, BANK_DAY_START) == date(2026, 12, 21)
    assert calendar_date_for_bank_day(20, BANK_DAY_START) == date(2027, 1, 1)
    assert calendar_date_for_bank_day(21, BANK_DAY_START) == date(2027, 1, 4)


def test_date_mismatch_errors_loudly_and_does_not_shift():
    bad = """
## Day 11 (Week 3, Monday)
Date: 2026-12-22
### EN: Eternal Nexus
**FB/IG post** [source EN-116] [no governed characters]
- Text: wrong date must not be shifted onto day 12.
"""
    with pytest.raises(BankDateMismatchError, match="2026-12-22") as caught:
        parse_copy_bank(bad)
    message = str(caught.value)
    assert "2026-12-21" in message
    assert "Day 11" in message
    assert "shift" in message.lower()


def test_v2_missing_keeps_ten_numbered_days_and_supplement_at_11(tmp_path: Path):
    v1 = tmp_path / "weekday-bank-v1.md"
    v1.write_text(V1_ONLY_BANK, encoding="utf-8")
    # Directory uses the repo-relative layout so load_copy_banks can find v1 only.
    root = tmp_path / "repo"
    bank_dir = root / "daily-social" / "copy-bank"
    bank_dir.mkdir(parents=True)
    (bank_dir / "weekday-bank-v1.md").write_text(V1_ONLY_BANK, encoding="utf-8")
    items = load_copy_banks(root)
    assert all("v2" not in (item.source or "") for item in items)
    assert effective_numbered_bank_days(items) == 10 == NUMBERED_BANK_DAYS
    assert cycle_length_for_novel(items, "EN") == 12
    assert supplement_chapters_in_file_order(items, "EN") == [139, 140]
    day11 = choose_for_platform(
        novel="EN",
        platform="facebook",
        target=date(2026, 12, 21),
        weekday="Monday",
        newest_chapter=140,
        newest_went_live_at=datetime(2026, 8, 1),
        items=items,
        is_live=_live(127, 136, 139, 140),
        start=BANK_DAY_START,
        numbered_days=effective_numbered_bank_days(items),
    )
    assert day11.bank_day == 11
    assert day11.pick_rule == RULE_SUPPLEMENT_DAY
    assert day11.chapter == 139
    assert "EN-139" in day11.caption.text


def test_stub_day_11_and_20_pick_v2_and_supplement_starts_at_21():
    items = parse_copy_bank(COMBINED_BANK, source="daily-social/copy-bank/weekday-bank-v2.md")
    # The stub includes v1 days too; stamp sources as they would be after a merge
    # by re-parsing the two halves is unnecessary here: numbered days derive from
    # bank_day values, and we only check day 11/20/21 picks and supplement start.
    numbered = effective_numbered_bank_days(items)
    assert numbered == 20
    assert cycle_length_for_novel(items, "EN", numbered_days=numbered) == 22
    day11 = choose_for_platform(
        novel="EN",
        platform="facebook",
        target=date(2026, 12, 21),
        weekday="Monday",
        newest_chapter=140,
        newest_went_live_at=datetime(2026, 8, 1),
        items=items,
        is_live=_live(116, 121, 127, 136, 139, 140),
        start=BANK_DAY_START,
        numbered_days=numbered,
    )
    assert day11.bank_day == 11
    assert day11.pick_rule == RULE_BANK_DAY
    assert day11.chapter == 116
    assert "v2 day 11" in day11.caption.text
    assert day11.copy_source == "daily-social/copy-bank/weekday-bank-v2.md"
    day20 = choose_for_platform(
        novel="EN",
        platform="facebook",
        target=date(2027, 1, 1),
        weekday="Friday",
        newest_chapter=140,
        newest_went_live_at=datetime(2026, 8, 1),
        items=items,
        is_live=_live(116, 121, 127, 136, 139, 140),
        start=BANK_DAY_START,
        numbered_days=numbered,
    )
    assert day20.bank_day == 20
    assert day20.pick_rule == RULE_BANK_DAY
    assert day20.chapter == 121
    assert "v2 day 20" in day20.caption.text
    day21 = choose_for_platform(
        novel="EN",
        platform="facebook",
        target=date(2027, 1, 4),
        weekday="Monday",
        newest_chapter=140,
        newest_went_live_at=datetime(2026, 8, 1),
        items=items,
        is_live=_live(116, 121, 127, 136, 139, 140),
        start=BANK_DAY_START,
        numbered_days=numbered,
    )
    assert day21.bank_day == 21
    assert day21.pick_rule == RULE_SUPPLEMENT_DAY
    assert day21.chapter == 139
    assert "Supplement facebook EN-139" in day21.caption.text


def _real_items():
    if not V1_PATH.is_file() or not V2_PATH.is_file():
        pytest.skip("real weekday bank files are not in this checkout")
    return load_copy_banks(REPO)


def test_real_day_11_picks_v2_copy_and_day_20_and_supplement_21():
    items = _real_items()
    numbered = effective_numbered_bank_days(items)
    assert numbered == 20
    assert cycle_length_for_novel(items, "EN", numbered_days=numbered) == 22
    assert cycle_length_for_novel(items, "HA", numbered_days=numbered) == 26
    assert cycle_length_for_novel(items, "HP", numbered_days=numbered) == 21
    assert cycle_length_for_novel(items, "SF", numbered_days=numbered) == 21
    day11 = choose_for_platform(
        novel="EN",
        platform="facebook",
        target=date(2026, 12, 21),
        weekday="Monday",
        newest_chapter=140,
        newest_went_live_at=datetime(2026, 8, 1),
        items=items,
        is_live=lambda _n, chapter: True,
        start=BANK_DAY_START,
        numbered_days=numbered,
    )
    assert day11.bank_day == 11
    assert day11.pick_rule == RULE_BANK_DAY
    assert day11.chapter == 116
    assert day11.copy_source == COPY_BANK_V2_RELATIVE
    assert day11.caption is not None and day11.caption.source == COPY_BANK_V2_RELATIVE
    day20 = choose_for_platform(
        novel="EN",
        platform="facebook",
        target=date(2027, 1, 1),
        weekday="Friday",
        newest_chapter=140,
        newest_went_live_at=datetime(2026, 8, 1),
        items=items,
        is_live=lambda _n, chapter: True,
        start=BANK_DAY_START,
        numbered_days=numbered,
    )
    assert day20.bank_day == 20
    assert day20.pick_rule == RULE_BANK_DAY
    assert day20.chapter == 121
    assert day20.copy_source == COPY_BANK_V2_RELATIVE
    day21 = choose_for_platform(
        novel="EN",
        platform="facebook",
        target=date(2027, 1, 4),
        weekday="Monday",
        newest_chapter=140,
        newest_went_live_at=datetime(2026, 8, 1),
        items=items,
        is_live=lambda _n, chapter: True,
        start=BANK_DAY_START,
        numbered_days=numbered,
    )
    assert day21.bank_day == 21
    assert day21.pick_rule == RULE_SUPPLEMENT_DAY
    assert day21.chapter == 139


def test_real_v2_media_not_governed_x_text_only_and_no_shared_copy():
    items = _real_items()
    v1 = [item for item in items if item.source == COPY_BANK_RELATIVE]
    v2 = [item for item in items if item.source == COPY_BANK_V2_RELATIVE]
    assert v1 and v2
    v2_media = [item for item in v2 if item.kind != "X post"]
    v2_x = [item for item in v2 if item.kind == "X post"]
    assert v2_media
    assert all(item.depiction == "not_governed" for item in v2_media), [
        (item.kind, item.novel, item.chapter, item.bank_day, item.depiction) for item in v2_media if item.depiction != "not_governed"
    ]
    assert v2_x
    assert all(item.depiction == "unknown" and item.needs_approval is False for item in v2_x)
    assert all(len(item.text) <= 280 for item in v2_x), [
        (item.novel, item.chapter, item.bank_day, len(item.text), item.text) for item in v2_x if len(item.text) > 280
    ]
    # X posts are body text only: no Visual/Image field and no media platforms.
    assert all(item.visual == "" and item.platforms == ("x",) for item in v2_x)
    v1_texts = {(item.novel, item.chapter, item.kind, item.text) for item in v1}
    v2_texts = {(item.novel, item.chapter, item.kind, item.text) for item in v2}
    shared = v1_texts & v2_texts
    assert shared == set()
    v1_chapters = {(item.novel, item.chapter) for item in v1 if item.bank_day is not None}
    v2_chapters = {(item.novel, item.chapter) for item in v2 if item.bank_day is not None}
    assert v1_chapters.isdisjoint(v2_chapters)
