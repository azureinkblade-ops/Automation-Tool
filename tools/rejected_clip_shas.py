"""Clips that must never be reused or attached to a pack.

Seeded with the SF-127 visual reject (a woman walking into an empty scene)
and the seven weekday clips Social rejected on 2026-12-06 after a frame-by-frame
review ("figure enters frame"). Compare SHA256 hex, case-insensitive.
Fail closed: a match is never returned as reused_existing and never copied into a pack.

The seven Social-review SHAs were read from the locked daily-social pack
manifests (the mp4 each TikTok item lists under media/) on 2026-12-06.
Do not delete those pack files or APPROVED.json; this list only blocks cache reuse.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

REJECTED_CLIP_SHA_PRESENTED = "d03c4748668f93a65934278659063855953038a860f7c65a971835e30cc0d986"
REJECTED_CLIP_SHA_RAW = "07f186b61c62c8ffb97f6def9ba023bd28e1110e06a0de333abae08b52aa7e8e"

REASON_SF127 = "SF-127 visual reject: invented person walking into empty scene"
REASON_SOCIAL_REVIEW_2026_12_06 = "figure enters frame, Social review 2026-12-06"

# Pack-manifest TikTok clip SHAs (presented pack media), Social review 2026-12-06.
SOCIAL_REVIEW_REJECTED_CLIPS: tuple[dict[str, str], ...] = (
    {
        "date": "2026-12-07",
        "novel": "SF",
        "item_id": "SF-tiktok",
        "media": "media/SF-tiktok.mp4",
        "sha256": "b59e98be9439974992b8c023011ea9bab02166a4bcc0629a88f843fb53a0be82",
        "reason": REASON_SOCIAL_REVIEW_2026_12_06,
    },
    {
        "date": "2026-12-07",
        "novel": "HP",
        "item_id": "HP-tiktok",
        "media": "media/HP-tiktok.mp4",
        "sha256": "76ee63bd404a35ca27dcfb7a04a0d8f371b9591527c78b2bd2bf8980fe6ae490",
        "reason": REASON_SOCIAL_REVIEW_2026_12_06,
    },
    {
        "date": "2026-12-08",
        "novel": "HA",
        "item_id": "HA-tiktok",
        "media": "media/HA-tiktok.mp4",
        "sha256": "b5ad78e8a5394e9f548f166c24b327bfadc59fb3c13f45dbda9a55294ce58c2c",
        "reason": REASON_SOCIAL_REVIEW_2026_12_06,
    },
    {
        "date": "2026-12-08",
        "novel": "SF",
        "item_id": "SF-tiktok",
        "media": "media/SF-tiktok.mp4",
        "sha256": "e9561fdc1bb6090450041156c9a367d2f341334ca69911aa0a5681158f0c409f",
        "reason": REASON_SOCIAL_REVIEW_2026_12_06,
    },
    {
        "date": "2026-12-10",
        "novel": "HP",
        "item_id": "HP-tiktok",
        "media": "media/HP-tiktok.mp4",
        "sha256": "24b0db9f296eec5b6a735ab63c22b86d7672e6f6310a304373da19c69a391918",
        "reason": REASON_SOCIAL_REVIEW_2026_12_06,
    },
    {
        "date": "2026-12-11",
        "novel": "EN",
        "item_id": "EN-tiktok",
        "media": "media/EN-tiktok.mp4",
        "sha256": "bebc2403a04bcbba4145341b2cb808d7dc6b9e4c9d186621403ef1736c0c2ba9",
        "reason": REASON_SOCIAL_REVIEW_2026_12_06,
    },
    {
        "date": "2026-12-11",
        "novel": "SF",
        "item_id": "SF-tiktok",
        "media": "media/SF-tiktok.mp4",
        "sha256": "bff9f04921902b2608091e3228caa388ce80bb8bf4bd66d8e5c424af23f2eef4",
        "reason": REASON_SOCIAL_REVIEW_2026_12_06,
    },
)

REJECTED_CLIP_RECORDS: tuple[dict[str, str], ...] = (
    {
        "sha256": REJECTED_CLIP_SHA_PRESENTED,
        "kind": "presented",
        "reason": REASON_SF127,
        "label": "SF-127 presented",
    },
    {
        "sha256": REJECTED_CLIP_SHA_RAW,
        "kind": "raw",
        "reason": REASON_SF127,
        "label": "SF-127 raw Wan",
    },
    *(
        {
            "sha256": row["sha256"],
            "kind": "presented",
            "reason": row["reason"],
            "label": f"{row['date']} {row['novel']}",
            "date": row["date"],
            "novel": row["novel"],
            "item_id": row["item_id"],
            "media": row["media"],
        }
        for row in SOCIAL_REVIEW_REJECTED_CLIPS
    ),
)

REJECTED_CLIP_SHAS = frozenset(row["sha256"].lower() for row in REJECTED_CLIP_RECORDS)

HOLD_REJECTED_CLIP_SHA = "REJECTED_CLIP_SHA"
JOB_STATE_SUPERSEDED = "SUPERSEDED"


def normalize_clip_sha(sha: str | None) -> str:
    return str(sha or "").strip().lower()


def is_rejected_clip_sha(*shas: str | None) -> bool:
    rejected = set(REJECTED_CLIP_SHAS)
    return any(normalize_clip_sha(item) in rejected for item in shas if item)


def any_rejected_clip_sha(shas: Iterable[str | None]) -> bool:
    return is_rejected_clip_sha(*list(shas))


def rejected_clip_reason(sha: str | None) -> str | None:
    """Return the recorded reject reason for a SHA, or None if it is not rejected."""
    key = normalize_clip_sha(sha)
    if not key:
        return None
    for row in REJECTED_CLIP_RECORDS:
        if normalize_clip_sha(row.get("sha256")) == key:
            return str(row.get("reason") or "")
    return None


def rejected_clip_record(sha: str | None) -> Mapping[str, Any] | None:
    key = normalize_clip_sha(sha)
    for row in REJECTED_CLIP_RECORDS:
        if normalize_clip_sha(row.get("sha256")) == key:
            return row
    return None
