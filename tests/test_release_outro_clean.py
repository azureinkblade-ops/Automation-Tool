"""Post-chapter outro: fixed opener (no {moment} fill that injected a mid-sentence chapter line) and real UTF-8 symbols (no mojibake)."""
import re

import app
import patreon_readback_gate as gate

MOJIBAKE = re.compile("[\u00c2\u00c3\u00e2\u00f0][\u0080-\u00bf\u0152\u0153\u0160\u0161\u0178\u017d\u017e\u2018-\u201e\u2020-\u2022\u2026\u2030\u2039\u203a\u20ac\u2122]")
OPENER = "If you enjoyed this chapter, a quick rating, favorite, or comment on Royal Road helps more readers find the story. Thank you for reading."


def test_author_note_is_clean_utf8():
    note = app.post_chapter_author_note("SF")
    assert "\u2726 Author's Note \u2726" in note and "\u2726 X (Twitter)" in note
    for symbol in ("\u2694\ufe0f", "\U0001f30c", "\U0001f525", "\U0001f320", "\U0001f449", "\U0001f3a5", "\U0001f3b5", "\U0001f4f8", "\u2728", "\u2192"):
        assert symbol in note, symbol
    assert not MOJIBAKE.search(note)


def test_rating_cta_is_the_fixed_sentence_whatever_the_chapter_says(monkeypatch):
    monkeypatch.setattr(app, "google_ai_configured", lambda: False)
    for text in ("", "He stood with one boot on the lowest stair, his red eye weeping a thin line of blood. " * 5):
        assert app.royal_road_chapter_rating_cta("SF", 127, "Chapter 127", text) == OPENER


def test_enhanced_note_carries_the_fixed_opener_and_the_readback_gate_still_finds_the_outro(monkeypatch):
    monkeypatch.setattr(app, "google_ai_configured", lambda: False)
    note = app.enhanced_post_chapter_author_note("SF", 127, "Chapter 127", "Some chapter text. " * 40)
    assert OPENER in note
    assert gate.footer_words("chapter body\n\n" + note) == gate.words(note)
