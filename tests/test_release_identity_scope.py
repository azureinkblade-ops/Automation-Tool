"""Release-path identity scope: same social_approves_identity switch as the weekday cadence."""
import json
from pathlib import Path

import pytest

from tools import release_identity_scope as ris


def _img(tmp_path, name="SF_127_release.png"):
    p = tmp_path / name
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    return p


def test_switch_on_keeps_governed_image_and_records_note(tmp_path, monkeypatch):
    monkeypatch.delenv("CADENCE_SOCIAL_APPROVES_IDENTITY", raising=False)
    p = _img(tmp_path)
    note = ris.bypass_publish_hold(p, "GOVERNED_PUBLISH_SLOT_MISSING_IDENTITY_APPROVAL", path_id="PUBLISH:patreon_media", folder=tmp_path)
    assert note.startswith("IDENTITY_REVIEW_NOTE:PUBLISH:patreon_media:social_approved:")
    side = json.loads((tmp_path / (p.name + ris.REVIEW_NOTE_SUFFIX)).read_text(encoding="utf-8"))
    assert side["reason"] == "GOVERNED_PUBLISH_SLOT_MISSING_IDENTITY_APPROVAL"
    assert ris.review_note_for(p) == note


def test_switch_off_keeps_hold(tmp_path, monkeypatch):
    monkeypatch.setenv("CADENCE_SOCIAL_APPROVES_IDENTITY", "0")
    p = _img(tmp_path)
    assert ris.bypass_publish_hold(p, "GOVERNED_PUBLISH_SLOT_MISSING_IDENTITY_APPROVAL") == ""
    assert not (tmp_path / (p.name + ris.REVIEW_NOTE_SUFFIX)).exists()


@pytest.mark.parametrize("reason", [
    "QUARANTINED_IDENTITY_REVIEW_IMAGE", "PUBLISH_IMAGE_MISSING", "IDENTITY_RECORD_UNREADABLE",
    "IDENTITY_RECORD_SHA256_MISMATCH", "IMAGE_PROVENANCE_MALFORMED", "IMAGE_PROVENANCE_INVALID:x",
    "IDENTITY_GATE_ERROR:ValueError:boom", "",
])
def test_everything_else_still_fails_closed(tmp_path, monkeypatch, reason):
    monkeypatch.delenv("CADENCE_SOCIAL_APPROVES_IDENTITY", raising=False)
    assert ris.bypass_publish_hold(_img(tmp_path), reason) == ""


def test_missing_media_file_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("CADENCE_SOCIAL_APPROVES_IDENTITY", raising=False)
    assert ris.bypass_publish_hold(tmp_path / "nope.png", "GOVERNED_PUBLISH_SLOT_MISSING_IDENTITY_APPROVAL") == ""


def test_patreon_media_identity_hold_end_to_end(tmp_path, monkeypatch):
    import app
    from tools import aivsb_prompt_provenance as prov

    monkeypatch.setattr(app, "_identity_flag_on", lambda: True)
    p = _img(tmp_path)
    monkeypatch.setattr(prov, "publish_identity_check", lambda *a, **k: (False, "GOVERNED_PUBLISH_SLOT_MISSING_IDENTITY_APPROVAL"))
    monkeypatch.delenv("CADENCE_SOCIAL_APPROVES_IDENTITY", raising=False)
    assert app.patreon_media_identity_hold(p, tmp_path, {}) == {}
    monkeypatch.setenv("CADENCE_SOCIAL_APPROVES_IDENTITY", "0")
    held = app.patreon_media_identity_hold(p, tmp_path, {})
    assert held["mediaStatus"] == "HELD_IDENTITY" and held["reason"] == "GOVERNED_PUBLISH_SLOT_MISSING_IDENTITY_APPROVAL"
    # errors / quarantine hold even with the switch on
    monkeypatch.delenv("CADENCE_SOCIAL_APPROVES_IDENTITY", raising=False)
    monkeypatch.setattr(prov, "publish_identity_check", lambda *a, **k: (False, "QUARANTINED_IDENTITY_REVIEW_IMAGE"))
    assert app.patreon_media_identity_hold(p, tmp_path, {})["mediaStatus"] == "HELD_IDENTITY"

    def boom(*a, **k):
        raise RuntimeError("gate down")
    monkeypatch.setattr(prov, "publish_identity_check", boom)
    assert app.patreon_media_identity_hold(p, tmp_path, {})["reason"].startswith("IDENTITY_GATE_ERROR")


def test_missing_media_returns_no_hold_but_attach_fails_closed(tmp_path):
    import app
    # no media path => nothing to hold; the attach step then reports 'media missing' and verification fails (media check)
    assert app.patreon_media_identity_hold(None, tmp_path, {}) == {}


def test_generation_scope_is_noop_when_off_and_scoped_when_on(monkeypatch):
    from contextlib import nullcontext
    monkeypatch.setenv("CADENCE_SOCIAL_APPROVES_IDENTITY", "0")
    assert isinstance(ris.release_generation_scope(), type(nullcontext()))
    monkeypatch.delenv("CADENCE_SOCIAL_APPROVES_IDENTITY", raising=False)
    from tools import identity_preservation as ip
    original = ip.enforce_identity_acceptance
    notes = []
    with ris.release_generation_scope(notes):
        assert ip.enforce_identity_acceptance is not original
    assert ip.enforce_identity_acceptance is original
