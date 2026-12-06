"""MEDIA_PIPELINE_INTEGRATION — approved still → I2V → presentation → social record.

Bounded lane: no Patreon / Royal Road / social publishing / chapter wiring.
Restart-safe, idempotent, hash-bound.

Video-required (default): when I2V / presentation / validity does not yield a
valid clip (ComfyUI unreachable, timeout, PARTIAL, VIDEO_REVIEW_REQUIRED, empty
or missing video, invalid presented mp4) the pipeline fails closed to
MEDIA_HOLD -- no asset, failure_reason "VIDEO_REQUIRED_MISSING:<why>". The
static still is NOT reported as success. Legacy static-still fallback only when
the caller explicitly sets video_required=False.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Protocol

from tools.i2v_presentation_adapter import DEFAULT_SOCIAL_HEIGHT, DEFAULT_SOCIAL_WIDTH
from tools.media_validity import (
    MEDIA_VALIDITY_PREFIX,
    MIN_PRESENTED_VIDEO_BYTES,
    MediaValidityResult,
    validate_presented_social_video,
)

MEDIA_VALIDITY_PREFIX_FALLBACK = MEDIA_VALIDITY_PREFIX


VIDEO_CREATES_IDENTITY_CANON = False
PIPELINE_VERSION = "media_pipeline_v2_prompt_profile"


class PipelineState(str, Enum):
    QUEUED = "QUEUED"
    STILL_BOUND = "STILL_BOUND"
    I2V = "I2V"
    PRESENTING = "PRESENTING"
    READY = "READY"
    STATIC_FALLBACK = "STATIC_FALLBACK"
    MEDIA_HOLD = "MEDIA_HOLD"
    FAILED = "FAILED"
    SUPERSEDED = "SUPERSEDED"


class PipelineOutcome(str, Enum):
    SOCIAL_READY = "SOCIAL_READY"
    STATIC_FALLBACK = "STATIC_FALLBACK"
    MEDIA_HOLD = "MEDIA_HOLD"
    FAILED = "FAILED"


# Prefix on failure_reason for every held (video-required-but-missing) result.
MEDIA_HOLD_REASON_PREFIX = "VIDEO_REQUIRED_MISSING"


@dataclass
class ApprovedStillRef:
    image_path: str
    source_image_sha256: str
    image_source_approved: bool = True
    source_character_intent: str = "INTENT_NO"
    source_character_id_or_na: str = "n/a"
    asset_role: str = ""
    source_width: int = 768
    source_height: int = 1344


@dataclass
class SocialMediaRecord:
    media_record_id: str
    workflow_id: str
    idempotency_key: str
    state: str
    outcome: str
    source_image_sha256: str
    raw_video_sha256: Optional[str] = None
    presented_video_sha256: Optional[str] = None
    asset_path: Optional[str] = None
    asset_sha256: Optional[str] = None
    asset_kind: str = "none"  # presented_mp4 | static_still
    video_creates_identity_canon: bool = False
    failure_reason: Optional[str] = None
    i2v_job_id: Optional[str] = None
    presentation_job_id: Optional[str] = None
    result: Optional[Dict[str, Any]] = None
    updated_at: float = field(default_factory=time.time)
    prompt_profile: Optional[str] = None
    prompt_hash: Optional[str] = None
    superseded_reason: Optional[str] = None
    superseded_at: Optional[str] = None


class MediaRecordStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path:
        safe = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self.root / f"{safe}.json"

    def get(self, key: str) -> Optional[SocialMediaRecord]:
        path = self._path(key)
        if not path.exists():
            return None
        return SocialMediaRecord(**json.loads(path.read_text(encoding="utf-8")))

    def save(self, record: SocialMediaRecord) -> None:
        record.updated_at = time.time()
        path = self._path(record.idempotency_key)
        tmp = path.with_suffix(".tmp")
        with self._lock:
            tmp.write_text(json.dumps(asdict(record), indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)

    def verify_ready_asset(self, record: SocialMediaRecord) -> bool:
        if record.state not in {PipelineState.READY.value, PipelineState.STATIC_FALLBACK.value}:
            return False
        if not record.asset_sha256 or not record.asset_path:
            return False
        path = Path(record.asset_path)
        if not path.is_file():
            return False
        return _sha256_file(path) == record.asset_sha256


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_pipeline_idempotency_key(
    *,
    workflow_id: str,
    source_image_sha256: str,
    seed: int,
    profile: str = "",
    prompt_hash: str = "",
) -> str:
    raw = (
        f"{PIPELINE_VERSION}|{workflow_id}|still={source_image_sha256}|seed={seed}"
        f"|profile={profile}|prompts={prompt_hash}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class I2VPort(Protocol):
    def generate_video(self, still: ApprovedStillRef, *, seed: int, workflow_id: str, force: bool = False) -> Any: ...


class PresentationPort(Protocol):
    def present_video(self, raw_video_path: str, video_sha256: str, source_image_sha256: str, *, workflow_id: str, force: bool = False) -> Any: ...


@dataclass
class PipelineResult:
    workflow_id: str
    media_record_id: str
    idempotency_key: str
    outcome: str
    state: str
    source_image_sha256: str
    asset_path: Optional[str]
    asset_sha256: Optional[str]
    asset_kind: str
    raw_video_sha256: Optional[str]
    presented_video_sha256: Optional[str]
    video_creates_identity_canon: bool
    failure_reason: Optional[str]
    reused_existing: bool = False
    i2v_job_id: Optional[str] = None
    presentation_job_id: Optional[str] = None
    # "" (no retry needed) | "recovered" | "failed" | "skipped:<why>" -- see MediaPipeline.presentation_retries
    presentation_retry: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MediaPipeline:
    store: MediaRecordStore
    i2v: I2VPort
    presentation: PresentationPort
    clock: Callable[[], float] = time.time
    # Optional injectable validator; None → default validate_presented_social_video
    media_validator: Optional[Callable[..., MediaValidityResult]] = None
    expected_social_width: int = DEFAULT_SOCIAL_WIDTH
    expected_social_height: int = DEFAULT_SOCIAL_HEIGHT
    min_presented_bytes: int = MIN_PRESENTED_VIDEO_BYTES
    # True (default): a missing/invalid clip -> MEDIA_HOLD (fail closed).
    # False: legacy behaviour, static approved still -> STATIC_FALLBACK.
    video_required: bool = True
    # >0: presented clip must be at least this many seconds (fail closed -> MEDIA_HOLD
    # when video_required). 0 (default): no duration floor (library back-compat);
    # tools.chapter_video_wiring always sets the platform floor (3.0 s).
    min_duration_seconds: float = 0.0
    # Presentation-only retry: when the raw clip passed and only the presentation encode failed, re-run the
    # presentation from the saved raw clip (no new I2V render, no ComfyUI). 0 (default) = no retry.
    presentation_retries: int = 0
    # Called before each retry: True -> go; anything else (e.g. "cancelled", "no_time_left") -> skip, recorded.
    presentation_retry_allowed: Optional[Callable[[], Any]] = None

    def produce_social_media(
        self,
        still: ApprovedStillRef,
        *,
        workflow_id: Optional[str] = None,
        seed: int = 0,
        force: bool = False,
    ) -> PipelineResult:
        if not still.image_source_approved:
            raise ValueError("approved still required")
        if not still.source_image_sha256:
            raise ValueError("source_image_sha256 required")

        # Bind still bytes when path present
        still_path = Path(still.image_path) if still.image_path else None
        if still_path is not None and still_path.is_file():
            actual = _sha256_file(still_path)
            if actual != still.source_image_sha256:
                return self._failed(
                    workflow_id or str(uuid.uuid4()),
                    still,
                    seed,
                    "source_image_sha256 mismatch",
                )

        wf_id = workflow_id or str(uuid.uuid4())
        from tools.i2v_production_adapter import SourceImageRef, resolve_prompt_fingerprint
        from tools.rejected_clip_shas import HOLD_REJECTED_CLIP_SHA, is_rejected_clip_sha
        from tools import i2v_backend_registry as _reg
        backend_id = _reg.get_i2v_backend()
        src = SourceImageRef(
            source_image_sha256=still.source_image_sha256,
            image_generation_complete=True,
            image_validation_complete=True,
            image_source_approved=bool(still.image_source_approved),
            source_width=int(still.source_width),
            source_height=int(still.source_height),
            source_character_intent=still.source_character_intent,
            source_character_id_or_na=still.source_character_id_or_na,
            asset_role=str(getattr(still, "asset_role", "") or ""),
        )
        _pos, _neg, prompt_profile, prompt_hash = resolve_prompt_fingerprint(src, None, backend_id)
        idem = compute_pipeline_idempotency_key(
            workflow_id=wf_id,
            source_image_sha256=still.source_image_sha256,
            seed=seed,
            profile=prompt_profile,
            prompt_hash=prompt_hash,
        )

        existing = None if force else self.store.get(idem)
        if existing and existing.state in {PipelineState.READY.value, PipelineState.STATIC_FALLBACK.value}:
            rec_profile = existing.prompt_profile
            rec_hash = existing.prompt_hash
            if rec_profile is None and isinstance(existing.result, dict):
                rec_profile = existing.result.get("prompt_profile") if "prompt_profile" in existing.result else None
            if rec_hash is None and isinstance(existing.result, dict):
                rec_hash = existing.result.get("prompt_hash") if "prompt_hash" in existing.result else None
            rejected = is_rejected_clip_sha(
                existing.asset_sha256,
                existing.presented_video_sha256,
                existing.raw_video_sha256,
            )
            fingerprint_ok = rec_profile is not None and bool(str(rec_hash or "").strip()) and str(rec_profile) == str(prompt_profile) and str(rec_hash).lower() == str(prompt_hash).lower()
            if rejected or not fingerprint_ok:
                existing = None
            elif self.store.verify_ready_asset(existing) and existing.result:
                reused = PipelineResult(**existing.result)
                reused.reused_existing = True
                return reused
            else:
                existing.state = PipelineState.QUEUED.value
                existing.failure_reason = "READY_ASSET_HASH_MISMATCH"
                self.store.save(existing)

        record_id = existing.media_record_id if existing else str(uuid.uuid4())
        record = SocialMediaRecord(
            media_record_id=record_id,
            workflow_id=wf_id,
            idempotency_key=idem,
            state=PipelineState.QUEUED.value,
            outcome=PipelineOutcome.FAILED.value,
            source_image_sha256=still.source_image_sha256,
            video_creates_identity_canon=VIDEO_CREATES_IDENTITY_CANON,
            prompt_profile=prompt_profile,
            prompt_hash=prompt_hash,
        )
        self.store.save(record)

        record.state = PipelineState.STILL_BOUND.value
        self.store.save(record)

        # --- I2V ---
        record.state = PipelineState.I2V.value
        self.store.save(record)
        raw_path = None
        raw_sha = None
        i2v_job_id = None
        try:
            i2v_result = self.i2v.generate_video(still, seed=seed, workflow_id=wf_id, **({"force": True} if force else {}))
            status = getattr(i2v_result, "validation_status", None) or (i2v_result.get("validation_status") if isinstance(i2v_result, dict) else None)
            if status not in {"PASS", "PARTIAL", "VIDEO_REVIEW_REQUIRED"}:
                raise RuntimeError(f"i2v_status={status}")
            raw_path = getattr(i2v_result, "video_path", None) or (i2v_result.get("video_path") if isinstance(i2v_result, dict) else None)
            raw_sha = getattr(i2v_result, "video_sha256", None) or (i2v_result.get("video_sha256") if isinstance(i2v_result, dict) else None)
            i2v_job_id = getattr(i2v_result, "video_job_id", None) or (i2v_result.get("video_job_id") if isinstance(i2v_result, dict) else None)
            if not raw_sha:
                raise RuntimeError("i2v missing video_sha256")
            if not raw_path or not Path(raw_path).is_file():
                raise RuntimeError("i2v video file missing")
            if Path(raw_path).stat().st_size <= 0:
                raise RuntimeError("i2v video file empty")
            if is_rejected_clip_sha(raw_sha):
                raise RuntimeError(f"{HOLD_REJECTED_CLIP_SHA}:{raw_sha}")
            record.raw_video_sha256 = raw_sha
            record.i2v_job_id = i2v_job_id
            self.store.save(record)
        except Exception as exc:  # noqa: BLE001
            return self._video_missing(record, still, reason=f"i2v_failed:{exc}")

        # Fail closed: PARTIAL / VIDEO_REVIEW_REQUIRED clips need human review and
        # must never be auto-promoted to SOCIAL_READY. Skip presentation and hold
        # (raw sha / i2v job id kept on record for review).
        if status != "PASS":
            return self._video_missing(record, still, reason=f"i2v_review_required:{status}")

        # --- Presentation ---
        record.state = PipelineState.PRESENTING.value
        self.store.save(record)
        presentation_retry = ""

        def _with_retry(res: PipelineResult) -> PipelineResult:
            if presentation_retry:
                res.presentation_retry = presentation_retry
                if isinstance(record.result, dict):
                    record.result["presentation_retry"] = presentation_retry
                    self.store.save(record)
            return res

        try:
            pres_try = 0
            while True:
                pres_try += 1
                try:
                    pres = self.presentation.present_video(
                        str(raw_path or ""),
                        str(raw_sha),
                        still.source_image_sha256,
                        workflow_id=wf_id,
                        **({"force": True} if force else {}),
                    )
                    p_status = getattr(pres, "validation_status", None) or (pres.get("validation_status") if isinstance(pres, dict) else None)
                    if p_status != "PASS":
                        detail = getattr(pres, "failure_reason", None) or (pres.get("failure_reason") if isinstance(pres, dict) else None)
                        raise RuntimeError(f"presentation_status={p_status}" + (f":{str(detail)[-300:]}" if detail else ""))
                    break
                except Exception:
                    if pres_try > int(self.presentation_retries or 0):
                        if presentation_retry == "attempting":
                            presentation_retry = "failed"
                        raise
                    verdict = self.presentation_retry_allowed() if self.presentation_retry_allowed else True
                    if verdict is not True:
                        presentation_retry = f"skipped:{verdict or 'not_allowed'}"
                        raise
                    presentation_retry = "attempting"
            if pres_try > 1:
                presentation_retry = "recovered"
            asset_path = getattr(pres, "presented_video_path", None) or (pres.get("presented_video_path") if isinstance(pres, dict) else None)
            asset_sha = getattr(pres, "presented_video_sha256", None) or (pres.get("presented_video_sha256") if isinstance(pres, dict) else None)
            pres_job = getattr(pres, "presentation_job_id", None) or (pres.get("presentation_job_id") if isinstance(pres, dict) else None)
            if not asset_sha or not asset_path:
                raise RuntimeError("presentation missing asset identity")
            # Prefer rehash of file when present
            if Path(asset_path).is_file() and _sha256_file(Path(asset_path)) != asset_sha:
                raise RuntimeError("presented asset hash mismatch")
            if is_rejected_clip_sha(asset_sha, raw_sha):
                raise RuntimeError(f"{HOLD_REJECTED_CLIP_SHA}:{asset_sha}")
            record.presented_video_sha256 = asset_sha
            record.presentation_job_id = pres_job
            record.asset_path = asset_path
            record.asset_sha256 = asset_sha
            record.asset_kind = "presented_mp4"

            # Media validity gate — must pass before SOCIAL_READY
            validator = self.media_validator or validate_presented_social_video
            validator_kwargs: Dict[str, Any] = dict(
                min_bytes=self.min_presented_bytes,
                expected_width=self.expected_social_width,
                expected_height=self.expected_social_height,
            )
            if self.min_duration_seconds and self.min_duration_seconds > 0:
                validator_kwargs["min_duration"] = float(self.min_duration_seconds)
            validity = validator(asset_path, **validator_kwargs)
            if not getattr(validity, "ok", False):
                reason = getattr(validity, "failure_reason", None) or f"{MEDIA_VALIDITY_PREFIX_FALLBACK}:unknown"
                return _with_retry(self._video_missing(record, still, reason=reason))

            record.state = PipelineState.READY.value
            record.outcome = PipelineOutcome.SOCIAL_READY.value
            result = PipelineResult(
                workflow_id=wf_id,
                media_record_id=record.media_record_id,
                idempotency_key=idem,
                outcome=record.outcome,
                state=record.state,
                source_image_sha256=still.source_image_sha256,
                asset_path=asset_path,
                asset_sha256=asset_sha,
                asset_kind="presented_mp4",
                raw_video_sha256=raw_sha,
                presented_video_sha256=asset_sha,
                video_creates_identity_canon=VIDEO_CREATES_IDENTITY_CANON,
                failure_reason=None,
                i2v_job_id=i2v_job_id,
                presentation_job_id=pres_job,
                presentation_retry=presentation_retry,
            )
            record.result = result.to_dict()
            self.store.save(record)
            return result
        except Exception as exc:  # noqa: BLE001
            suffix = f"|presentation_retry={presentation_retry}" if presentation_retry else ""
            return _with_retry(self._video_missing(record, still, reason=f"presentation_failed:{exc}{suffix}"))

    def _video_missing(self, record: SocialMediaRecord, still: ApprovedStillRef, *, reason: str) -> PipelineResult:
        if self.video_required:
            return self._media_hold(record, still, reason=reason)
        return self._static_fallback(record, still, reason=reason)

    def _media_hold(self, record: SocialMediaRecord, still: ApprovedStillRef, *, reason: str) -> PipelineResult:
        """Fail closed: no usable clip. No asset is attached; never SOCIAL_READY,
        never the static still. Not reused on retry (a later tick re-attempts)."""
        held_reason = f"{MEDIA_HOLD_REASON_PREFIX}:{reason}"
        record.state = PipelineState.MEDIA_HOLD.value
        record.outcome = PipelineOutcome.MEDIA_HOLD.value
        record.asset_path = None
        record.asset_sha256 = None
        record.asset_kind = "none"
        record.presented_video_sha256 = None
        record.failure_reason = held_reason
        record.video_creates_identity_canon = VIDEO_CREATES_IDENTITY_CANON
        result = PipelineResult(
            workflow_id=record.workflow_id,
            media_record_id=record.media_record_id,
            idempotency_key=record.idempotency_key,
            outcome=record.outcome,
            state=record.state,
            source_image_sha256=still.source_image_sha256,
            asset_path=None,
            asset_sha256=None,
            asset_kind="none",
            raw_video_sha256=record.raw_video_sha256,
            presented_video_sha256=None,
            video_creates_identity_canon=VIDEO_CREATES_IDENTITY_CANON,
            failure_reason=held_reason,
            i2v_job_id=record.i2v_job_id,
            presentation_job_id=record.presentation_job_id,
        )
        record.result = result.to_dict()
        self.store.save(record)
        return result

    def _static_fallback(self, record: SocialMediaRecord, still: ApprovedStillRef, *, reason: str) -> PipelineResult:
        asset_path = still.image_path
        asset_sha = still.source_image_sha256
        if asset_path and Path(asset_path).is_file():
            asset_sha = _sha256_file(Path(asset_path))
        record.state = PipelineState.STATIC_FALLBACK.value
        record.outcome = PipelineOutcome.STATIC_FALLBACK.value
        record.asset_path = asset_path
        record.asset_sha256 = asset_sha
        record.asset_kind = "static_still"
        record.failure_reason = reason
        record.video_creates_identity_canon = VIDEO_CREATES_IDENTITY_CANON
        result = PipelineResult(
            workflow_id=record.workflow_id,
            media_record_id=record.media_record_id,
            idempotency_key=record.idempotency_key,
            outcome=record.outcome,
            state=record.state,
            source_image_sha256=still.source_image_sha256,
            asset_path=asset_path,
            asset_sha256=asset_sha,
            asset_kind="static_still",
            raw_video_sha256=record.raw_video_sha256,
            presented_video_sha256=None,
            video_creates_identity_canon=VIDEO_CREATES_IDENTITY_CANON,
            failure_reason=reason,
            i2v_job_id=record.i2v_job_id,
            presentation_job_id=record.presentation_job_id,
        )
        record.result = result.to_dict()
        self.store.save(record)
        return result

    def _failed(self, wf_id: str, still: ApprovedStillRef, seed: int, reason: str) -> PipelineResult:
        idem = compute_pipeline_idempotency_key(
            workflow_id=wf_id, source_image_sha256=still.source_image_sha256 or "missing", seed=seed
        )
        return PipelineResult(
            workflow_id=wf_id,
            media_record_id=str(uuid.uuid4()),
            idempotency_key=idem,
            outcome=PipelineOutcome.FAILED.value,
            state=PipelineState.FAILED.value,
            source_image_sha256=still.source_image_sha256,
            asset_path=None,
            asset_sha256=None,
            asset_kind="none",
            raw_video_sha256=None,
            presented_video_sha256=None,
            video_creates_identity_canon=VIDEO_CREATES_IDENTITY_CANON,
            failure_reason=reason,
        )
