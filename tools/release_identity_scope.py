# -*- coding: utf-8 -*-
"""Release-path handling of the identity publish gate (same switch as the weekday cadence: social_approves_identity).

With the switch ON (default; env CADENCE_SOCIAL_APPROVES_IDENTITY=0 turns it off) Social approves release images itself:

* scenery-only images are already allowed by publish_identity_check (no lead-character check);
* a governed depiction whose only problem is a missing / not-accepted identity approval is KEPT (not held as
  HELD_IDENTITY) and a review note is recorded;
* anything else (quarantined image, missing image file, unreadable / mismatched / tampered provenance, gate errors,
  generation errors) still fails closed and the image is held exactly as before.

ENABLE_IDENTITY_PRESERVATION itself is never changed.
"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Iterator

# publish_identity_check reasons that only mean "no identity approval is on file for a governed depiction".
APPROVAL_ONLY_REASONS = frozenset({
    "GOVERNED_PUBLISH_SLOT_MISSING_IDENTITY_APPROVAL",
    "GOVERNED_PUBLISH_SLOT_WITHOUT_IDENTITY_APPROVAL_FOR_THESE_BYTES",
    "GOVERNED_PROVENANCE_WITHOUT_IDENTITY_APPROVAL_FOR_THESE_BYTES",
    "IDENTITY_RECORD_FOR_THESE_BYTES_NOT_ACCEPTED",
})

REVIEW_NOTE_SUFFIX = ".identity_review_note.json"
REVIEW_NOTES: dict[str, str] = {}


def social_approves_identity() -> bool:
    from tools.weekday_cadence_config import _social_approves_identity_default

    return bool(_social_approves_identity_default())


def bypass_publish_hold(path: Any, reason: str, *, path_id: str = "", folder: Any = None) -> str:
    """Return a review note (truthy) when the hold must be lifted for this image, or "" to keep failing closed."""
    reason = str(reason or "").strip()
    if reason not in APPROVAL_ONLY_REASONS:
        return ""
    try:
        if not social_approves_identity():
            return ""
    except Exception:  # noqa: BLE001 - cannot read the switch: stay closed
        return ""
    p = Path(str(path))
    if not p.is_file():
        return ""
    note = f"IDENTITY_REVIEW_NOTE:{path_id or 'PUBLISH'}:social_approved:{reason}"
    REVIEW_NOTES[str(p)] = note
    try:
        p.with_name(p.name + REVIEW_NOTE_SUFFIX).write_text(
            json.dumps({"note": note, "reason": reason, "image": p.name, "pathId": path_id, "folder": str(folder or ""),
                        "recordedAt": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=2),
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001 - the note is best effort; the in-memory note still travels with the payload
        pass
    return note


def review_note_for(path: Any) -> str:
    return REVIEW_NOTES.get(str(Path(str(path)))) or ""


def release_generation_scope(notes: list[str] | None = None):
    """Context manager for release-image generation: cadence identity scope (governed depiction kept + note) when the
    switch is ON, otherwise a no-op. A release image has no structured scenery evidence, so it is treated as governed."""
    try:
        if not social_approves_identity():
            return nullcontext()
        from tools.weekday_cadence_stills import cadence_identity_acceptance_scope

        return cadence_identity_acceptance_scope(depiction="governed", notes=notes)
    except Exception:  # noqa: BLE001
        return nullcontext()
