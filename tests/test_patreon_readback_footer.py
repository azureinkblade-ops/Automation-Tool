"""Read-back gate must account for the standard Patreon outro the release pack appends after the chapter text.
Live failure 2026-12-03 (SF-127): saved body 3842 words vs saved chapter count 3638 (accepted 3540..3750) although the post was right."""
import patreon_readback_gate as g

OUTRO = ("If you enjoyed The line before, a quick rating, favorite, or comment on Royal Road helps more readers find the story. Thank you for reading.\n\n"
         "A note from azure inkblade\n\nThanks for reading this chapter of Soul Forge Era!\nhttps://www.royalroad.com/fiction/128962/the-hundredfold-path\n")


def _row(body_words):
    return {"submitResult": {"submitted": True, "persistedVerification": {
        "checks": {k: True for k in g.REQUIRED_CHECKS},
        "readback": {"bodyWords": body_words, "tierStates": {"Inner Disciple": True, "Path Initiate": False}}}}}


def test_footer_words_counts_only_the_outro():
    body = "word " * 100
    assert g.footer_words(body) == 0
    assert g.footer_words(body + OUTRO) == g.words(OUTRO)


def test_body_with_outro_passes_with_footer_and_fails_without():
    foot = g.words(OUTRO)
    row = _row(3638 + foot)
    assert g.evaluate_readback(row, "inner_disciple", {"words": 3638}, footer=foot)["ok"] is True
    big = _row(3842)
    assert g.evaluate_readback(big, "inner_disciple", {"words": 3638})["ok"] is False                # the live failure, no footer allowance
    assert g.evaluate_readback(big, "inner_disciple", {"words": 3638}, footer=204)["ok"] is True       # with the real outro it passes


def test_missing_outro_is_still_caught_when_footer_expected():
    r = g.evaluate_readback(_row(3638), "inner_disciple", {"words": 3638}, footer=204)
    assert r["ok"] is False and "saved body is 3638 words" in "; ".join(r["reasons"])
    assert g.evaluate_readback(_row(5000), "inner_disciple", {"words": 3638}, footer=204)["ok"] is False  # still bounded above
