"""Produce weekday-cadence stills through the existing chapter-release image pipeline.

Native generation uses app.generate_promo_image_v2 with the Main Posts profile,
the same seam chapter releases use. It does not add a model. Structured
depiction is passed as ImageIntentRequest context, never as prompt wording.
A blocked governed generation never falls back to an old, stock, or banked image.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from tools.weekday_cadence_config import (
    DEPICTION_GOVERNED,
    DEPICTION_NOT_GOVERNED,
    DEPICTION_SCENERY_ONLY,
    DEPICTION_UNKNOWN,
)

# Main Posts / chapter-release default (tools/main_posts_pipeline_v2.py).
STILL_SIZE_FB_IG = (1024, 1024)
# Wan 2.2 native frame size (tools.i2v_production_adapter.WAN22_NATIVE_WIDTH/HEIGHT).
# Generated natively; never letterboxed or padded from the square still.
STILL_SIZE_TIKTOK = (720, 1280)
STILL_STYLE = "main-posts"

NOVEL_TITLES = {
    "EN": "Eternal Nexus",
    "HA": "Heavenly Ascension System",
    "SF": "Soul Forge Era",
    "HP": "The Hundredfold Path",
}

GeneratePromo = Callable[..., Any]
ChapterLoader = Callable[[str, int], Mapping[str, Any] | None]


class StillGenerationBlocked(RuntimeError):
    """Raised when the production pipeline refuses a still. Never fall back."""


def novel_title(abbr: str) -> str:
    return NOVEL_TITLES.get(str(abbr).strip().upper(), str(abbr).strip())


def build_still_prompt(
    *,
    novel: str,
    chapter: int | None,
    visual: str = "",
    title: str = "",
) -> str:
    """Prompt from the bank visual line plus chapter context only.

    Does not mention approval, governed characters, or depiction labels.
    """
    parts: list[str] = []
    visual = " ".join(str(visual or "").split())
    if visual:
        parts.append(visual)
    name = novel_title(novel)
    if chapter is not None:
        ctx = f"{name} chapter {int(chapter)}"
    else:
        ctx = name
    if title:
        ctx = f"{ctx}: {str(title).strip()}"
    if ctx:
        parts.append(ctx)
    parts.append("No text or typography.")
    return " ".join(parts).strip()


def scenery_only_image_intent() -> Any:
    """Environment-only still intent that keeps the explicit scenery_only depiction.

    Field-for-field the same still request as the not_governed ENVIRONMENT_ONLY
    intent (so the Main Posts canon gate and identity review behave exactly as
    before), plus source_character_intent="scenery_only" so the V2 provenance
    writer (structured_intent_fields_from_image_intent, called from
    app.generate_promo_image_v2) records scenery_only instead of collapsing
    background_only to not_governed. It is an ImageIntentRequest subclass because
    app._v2_identity_intent coerces the explicit intent and only accepts an
    ImageIntentRequest or a Mapping.
    """
    from dataclasses import make_dataclass

    from tools.identity_preservation import ImageIntentRequest

    cls = globals().get("_SCENERY_ONLY_INTENT_CLS")
    if cls is None:
        def to_dict(self) -> dict[str, Any]:
            from dataclasses import asdict

            d = asdict(self)
            d["depicted_characters"] = list(self.depicted_characters)
            return d

        cls = make_dataclass(
            "SceneryOnlyImageIntent",
            [("source_character_intent", str, "scenery_only")],
            bases=(ImageIntentRequest,),
            frozen=True,
            namespace={"to_dict": to_dict},
        )
        globals()["_SCENERY_ONLY_INTENT_CLS"] = cls
    return cls(
        depicted_characters=(),
        background_only=True,
        requested_asset_type="ENVIRONMENT_ONLY",
        origin="weekday_cadence_bank",
    )


def structured_image_intent(
    *,
    depiction: str,
    novel: str = "",
    visual: str = "",
    caption: str = "",
) -> Any | None:
    """Structured depiction evidence for the stills pipeline. Never prompt text."""
    try:
        from tools.identity_preservation import (
            ImageIntentRequest,
            governed_character_keys_for_novel,
            governed_characters_in_text,
        )
    except Exception:
        ImageIntentRequest = None  # type: ignore
    evidence = str(depiction or DEPICTION_UNKNOWN).strip() or DEPICTION_UNKNOWN
    if ImageIntentRequest is None:
        if evidence == DEPICTION_GOVERNED:
            return {
                "depicted_characters": [],
                "origin": "weekday_cadence_bank",
            }
        if evidence == DEPICTION_SCENERY_ONLY:
            return {
                "depicted_characters": [],
                "background_only": True,
                "requested_asset_type": "ENVIRONMENT_ONLY",
                "origin": "weekday_cadence_bank",
                "source_character_intent": "scenery_only",
            }
        if evidence == DEPICTION_NOT_GOVERNED:
            # not_governed still mapping: dropping ENVIRONMENT_ONLY
            # would let the Main Posts canon gate bind the novel lead into the
            # still, and cadence_identity_acceptance_scope would still skip
            # identity review for not_governed — a governed character could be
            # generated and auto-accepted. Wan classification is independent
            # (preserve_frame). See the report on this change.
            return {
                "depicted_characters": [],
                "background_only": True,
                "requested_asset_type": "ENVIRONMENT_ONLY",
                "origin": "weekday_cadence_bank",
            }
        return None
    if evidence == DEPICTION_GOVERNED:
        keys = tuple(governed_characters_in_text(f"{visual} {caption}"))
        if not keys:
            try:
                from tools.novel_id import normalize_novel_id
                nid = normalize_novel_id(novel)
            except Exception:
                nid = str(novel or "").strip().casefold()
            keys = tuple(governed_character_keys_for_novel(nid) or ())
        return ImageIntentRequest(
            depicted_characters=keys,
            origin="weekday_cadence_bank",
        )
    if evidence == DEPICTION_SCENERY_ONLY:
        # Same ENVIRONMENT_ONLY still request as not_governed, but carries the
        # explicit scenery_only depiction into .v2provenance.json so the Wan clip
        # routes to static_scene instead of preserve_frame.
        return scenery_only_image_intent()
    if evidence == DEPICTION_NOT_GOVERNED:
        # Keep not_governed on ENVIRONMENT_ONLY for still generation only.
        # Changing it would weaken the identity gate (lead bound + acceptance skipped).
        # Wan clips classify not_governed as preserve_frame independently.
        return ImageIntentRequest(
            depicted_characters=(),
            background_only=True,
            requested_asset_type="ENVIRONMENT_ONLY",
            origin="weekday_cadence_bank",
        )
    return None


def load_chapter_context(
    novel: str,
    chapter: int | None,
    *,
    loader: ChapterLoader | None = None,
) -> dict[str, str]:
    if chapter is None:
        return {"title": "", "text": ""}
    load = loader
    if load is None:
        def load(abbr: str, number: int) -> Mapping[str, Any] | None:
            try:
                from app import docs_chapter_text
                return docs_chapter_text(abbr, int(number))
            except Exception:
                return None
    try:
        data = load(str(novel).strip().upper(), int(chapter)) or {}
    except Exception:
        data = {}
    if not isinstance(data, Mapping):
        return {"title": "", "text": ""}
    title = str(data.get("title") or data.get("heading") or "").strip()
    text = str(data.get("text") or data.get("raw_text") or "").strip()
    return {"title": title, "text": text[:800]}


def letterbox_to_size(
    source: Path,
    destination: Path,
    size: tuple[int, int] = STILL_SIZE_TIKTOK,
    *,
    fill: tuple[int, int, int] = (0, 0, 0),
) -> Path:
    """Letterbox helper kept for tests only. Cadence TikTok stills are generated natively and must not use this."""
    from PIL import Image

    src = Path(source)
    dest = Path(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as image:
        frame = image.convert("RGB")
        target_w, target_h = int(size[0]), int(size[1])
        scale = min(target_w / frame.width, target_h / frame.height)
        new_w = max(1, int(frame.width * scale))
        new_h = max(1, int(frame.height * scale))
        resized = frame.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), fill)
    canvas.paste(resized, ((target_w - new_w) // 2, (target_h - new_h) // 2))
    canvas.save(dest)
    return dest


def spec_with_resolution(spec: Any, size: tuple[int, int]) -> Any:
    """Return a copy of a frozen GenerationSpec with model_execution.resolution set."""
    width, height = int(size[0]), int(size[1])
    execution = getattr(spec, "model_execution", None)
    if execution is None:
        return spec
    current = tuple(getattr(execution, "resolution", ()) or ())
    if current == (width, height):
        return spec
    return replace(spec, model_execution=replace(execution, resolution=(width, height)))


@contextmanager
def override_main_posts_resolution(size: tuple[int, int]) -> Iterator[None]:
    """Ask the Main Posts pipeline for a non-default size without editing app.py.

    generate_promo_image_v2 does not take a size argument. It builds the spec
    through tools.main_posts_pipeline_v2.build_main_posts_generation_spec, and
    run_main_posts_resolution copies spec.model_execution.resolution onto the
    Comfy EmptyLatent node. This wrapper intercepts that builder, leaving the
    1024x1024 default unchanged for every other caller.
    """
    from tools import main_posts_pipeline_v2 as main_posts

    original = main_posts.build_main_posts_generation_spec

    def build_with_size(**kwargs: Any):
        return spec_with_resolution(original(**kwargs), size)

    main_posts.build_main_posts_generation_spec = build_with_size  # type: ignore[assignment]
    try:
        yield
    finally:
        main_posts.build_main_posts_generation_spec = original


IDENTITY_NOTE_SCENERY_SKIPPED = "IDENTITY_CHECK_SKIPPED:SCENERY_ONLY"                 # structured evidence says the still is true scenery
IDENTITY_NOTE_NOT_GOVERNED_SKIPPED = "IDENTITY_CHECK_SKIPPED:NOT_GOVERNED_DEPICTION"   # not a governed character; may still show a person
IDENTITY_NOTE_REVIEW = "IDENTITY_REVIEW_NOTE"


@contextmanager
def cadence_identity_acceptance_scope(
    *,
    depiction: str,
    notes: list[str] | None = None,
    scenery: bool = False,
) -> Iterator[None]:
    """Cadence-only handling of the V2 identity acceptance check (Social approves media itself).

    generate_promo_image_v2 runs enforce_identity_acceptance on every V2 still. The cadence prompt
    has no durable AIVSB provenance, so a bank still is forced to "potentially governed" and bound to the
    novel's lead (kael_veyra, liang, kai, jarek) even when the structured intent is ENVIRONMENT_ONLY, and
    the spec carries no lead contract, so the check fails closed. Inside this scope only:

    * structured not-governed depiction: the lead-character check is skipped and recorded as NOT_GOVERNED_DEPICTION (the still may
      show a person who is not a governed character).  Only when the caller passes ``scenery=True`` (structured scenery evidence)
      is the note labelled SCENERY_ONLY.  The behavior is the same either way; only the label differs.
    * governed depiction: the check still runs and is written to its sidecar, but the image is kept in place
      (no quarantine move) and the block is recorded as an identity-review note instead of raising.

    Generation errors and missing media are untouched, and ENABLE_IDENTITY_PRESERVATION is never changed,
    so every non-cadence caller keeps the fail-closed behavior.
    """
    from tools import identity_preservation as ip

    original = ip.enforce_identity_acceptance
    sink = notes if notes is not None else []

    def scoped(image_path, *, path_id, error_cls=None, **kwargs):
        depiction_token = str(depiction or "").strip()
        scenery_skip = bool(scenery) or depiction_token == DEPICTION_SCENERY_ONLY
        if depiction_token in {DEPICTION_NOT_GOVERNED, DEPICTION_SCENERY_ONLY}:
            note = IDENTITY_NOTE_SCENERY_SKIPPED if scenery_skip else IDENTITY_NOTE_NOT_GOVERNED_SKIPPED
            sink.append(f"{note}:{path_id}")
            return ip.IdentityGateResult(
                "NO", "BYPASS", True, False,
                "CADENCE_SCENERY_ONLY" if scenery_skip else "CADENCE_NOT_GOVERNED_DEPICTION", path_id, str(image_path or "")
            )
        kwargs["quarantine"] = False
        try:
            return original(image_path, path_id=path_id, error_cls=error_cls, **kwargs)
        except Exception as exc:  # noqa: BLE001
            if not ip.is_identity_block(exc):
                raise
            result = getattr(exc, "identity_result", None)
            reasons = getattr(result, "fail_reason", "") if result is not None else str(exc)
            decision = getattr(result, "decision", "") if result is not None else ""
            sink.append(f"{IDENTITY_NOTE_REVIEW}:{path_id}:decision={decision}:reasons={reasons}")
            if result is None:
                result = ip.IdentityGateResult(
                    "YES", decision or "REJECT_REVIEW", True, True, str(reasons), path_id, str(image_path or "")
                )
            return result

    ip.enforce_identity_acceptance = scoped  # type: ignore[assignment]
    try:
        yield
    finally:
        ip.enforce_identity_acceptance = original  # type: ignore[assignment]


def generate_cadence_still(
    novel: str,
    chapter: int | None,
    *,
    target: Path,
    visual: str = "",
    depiction: str = DEPICTION_UNKNOWN,
    caption: str = "",
    chapter_loader: ChapterLoader | None = None,
    generate_promo: GeneratePromo | None = None,
    style: str = STILL_STYLE,
    size: tuple[int, int] = STILL_SIZE_FB_IG,
    social_approves_identity: bool = False,
    identity_notes: list[str] | None = None,
) -> Path:
    """Generate one still with generate_promo_image_v2. No stock/old/banked fallback.

    social_approves_identity (config switch, set by the runner): see cadence_identity_acceptance_scope.

    ``size`` is applied by overriding Main Posts spec resolution for this call
    when it differs from the 1024x1024 profile default. It is never passed as
    a keyword to generate_promo_image_v2 (that function has no size parameter).
    """
    if depiction not in {DEPICTION_GOVERNED, DEPICTION_NOT_GOVERNED, DEPICTION_SCENERY_ONLY}:
        raise StillGenerationBlocked("NO_STRUCTURED_DEPICTION_EVIDENCE")
    context = load_chapter_context(novel, chapter, loader=chapter_loader)
    prompt = build_still_prompt(
        novel=novel,
        chapter=chapter,
        visual=visual,
        title=context.get("title") or "",
    )
    lowered = prompt.lower()
    for banned in ("[approval:", "no governed characters", "scenery only", "needs david's approval"):
        if banned in lowered:
            prompt = prompt.replace("[APPROVAL:", "").replace("[no governed characters]", "").replace("[scenery only]", "")
            # Strip label tokens if a bank visual accidentally included the tag; the
            # visual line itself should already be clean.
    intent = structured_image_intent(
        depiction=depiction,
        novel=novel,
        visual=visual,
        caption=caption,
    )
    scene_text = visual or context.get("text") or ""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    generate = generate_promo
    if generate is None:
        try:
            from app import generate_promo_image_v2 as generate
        except Exception as exc:
            raise StillGenerationBlocked(f"STILL_PIPELINE_UNAVAILABLE:{type(exc).__name__}") from exc
    def _invoke():
        return generate(
            style,
            prompt,
            target,
            abbr=str(novel).strip().upper(),
            index=int(chapter or 0),
            novel=novel_title(novel),
            chapter=chapter,
            scene_text=scene_text or None,
            image_intent=intent,
        )

    def _invoke_scoped():
        if social_approves_identity:
            with cadence_identity_acceptance_scope(
                depiction=depiction,
                notes=identity_notes,
                scenery=(depiction == DEPICTION_SCENERY_ONLY),
            ):
                return _invoke_intent_scoped()
        return _invoke_intent_scoped()

    def _invoke_intent_scoped():
        # generate_promo_image_v2 builds its spec without the intent argument, so
        # bind the same structured intent as the ambient one for the Main Posts
        # canon gate. Structured evidence only; never prompt text.
        if intent is None:
            return _invoke()
        try:
            from tools.identity_preservation import image_intent_scope
        except Exception:
            return _invoke()
        with image_intent_scope(intent):
            return _invoke()

    try:
        if tuple(size) != tuple(STILL_SIZE_FB_IG):
            with override_main_posts_resolution(size):
                source = _invoke_scoped()
        else:
            source = _invoke_scoped()
    except Exception as exc:
        raise StillGenerationBlocked(f"STILL_GENERATION_BLOCKED:{type(exc).__name__}:{exc}") from exc
    if not source:
        raise StillGenerationBlocked("STILL_GENERATION_EMPTY:generate_promo_image_v2 returned no source")
    if not target.is_file():
        raise StillGenerationBlocked("STILL_GENERATION_MISSING_ARTIFACT")
    return target


_COMFY_DOWN_MARKERS = ("unreachable", "comfy_not_ready", "comfy_start", "comfy_restart", "connection refused", "comfytransportunavailable")


def _comfy_unreachable(reason: Any) -> bool:
    text = str(reason or "").lower()
    return any(marker in text for marker in _COMFY_DOWN_MARKERS)


_MANIFEST_SCENERY_SIDECAR_INTENTS = frozenset({
    "not_governed", "not_governed_depiction", "depiction_not_governed",
    "intent_ungoverned_present_or_scene",
})
_BLANK_CHARACTER_IDS = frozenset({"", "n/a", "na", "none", "unknown", "null"})


def _tiktok_still_name_matches(still_name: str, item: Mapping[str, Any]) -> bool:
    novel = str(item.get("novel") or "").strip()
    chapter = item.get("source_chapter")
    if not novel:
        return False
    if still_name == f"{novel}-tiktok.png":
        return True
    return chapter is not None and still_name == f"{novel}-{chapter}-tiktok.png"


def scenery_declared_by_manifest(
    still: Path,
    *,
    sidecar_intent: Any,
    character_id: Any = "",
    depicted_characters: Any = (),
) -> bool:
    """True only for the narrow legacy case: sidecar intent is not_governed, no
    character id / depicted character, and the pack manifest's structured
    depiction for this exact TikTok still is scenery_only.

    Looks for manifest.json in the still's pack folder (<pack>/media/<still>)
    or, for a pack being built in staging, the sibling <day>.staging-* folders.
    Every manifest found that names this still must say scenery_only.
    Structured fields only; never prompt text.
    """
    token = str(sidecar_intent or "").strip().lower().replace("-", "_").replace(" ", "_")
    if token not in _MANIFEST_SCENERY_SIDECAR_INTENTS:
        return False
    ids = [str(character_id or "").strip(), *(str(c or "").strip() for c in (depicted_characters or ()))]
    if any(i.lower() not in _BLANK_CHARACTER_IDS for i in ids):
        return False
    image = Path(still)
    pack_dir = image.parent.parent
    candidates = [pack_dir / "manifest.json"]
    try:
        candidates += sorted(pack_dir.parent.glob(f"{pack_dir.name}.staging-*/daily-social/{pack_dir.name}/manifest.json"))
        candidates += sorted(pack_dir.parent.glob(f"{pack_dir.name}.staging-*/manifest.json"))
    except OSError:
        pass
    verdicts: list[bool] = []
    for man in candidates:
        if not man.is_file():
            continue
        try:
            data = json.loads(man.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict):
            return False
        for item in data.get("items") or ():
            if not isinstance(item, dict) or str(item.get("platform") or "") != "tiktok":
                continue
            if _tiktok_still_name_matches(image.name, item):
                verdicts.append(str(item.get("depiction") or "").strip().lower() == DEPICTION_SCENERY_ONLY)
    return bool(verdicts) and all(verdicts)


def cadence_clip_structured_intent(still: Path) -> tuple[str, str, str]:
    """(intent, character_id, asset_role) from the still sidecar. Never from prompt text.

    Missing or corrupt structured intent fails closed with INTENT_MISSING, not INTENT_NO.
    """
    from tools.wan_clip_profile import (
        HOLD_INTENT_MISSING,
        PROFILE_INTENT_MISSING,
        PROFILE_STATIC_SCENE,
        canonical_clip_intent,
        classify_wan_profile,
        structured_fields_from_mapping,
    )
    from tools.weekday_cadence_media import depiction_from_still
    data: dict = {}
    image = Path(still)
    corrupt = False
    for cand in (
        image.with_name(image.name + ".identity_preservation.json"),
        image.with_name(image.name + ".provider.json"),
        image.with_name(image.name + ".v2provenance.json"),
    ):
        if cand.is_file():
            try:
                rec = json.loads(cand.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                corrupt = True
                rec = None
            if rec is not None and not isinstance(rec, dict):
                corrupt = True
                rec = None
            if isinstance(rec, dict):
                data.update(rec)
                nested = rec.get("v2Provenance") if isinstance(rec.get("v2Provenance"), dict) else {}
                data.update({k: v for k, v in nested.items() if k not in data})
    if corrupt:
        return HOLD_INTENT_MISSING, "n/a", ""
    fields = structured_fields_from_mapping(data)
    character_id = fields["character_id"] or "n/a"
    asset_role = fields["asset_role"]
    # depiction_from_still reads the identity sidecar (structured), never prompt wording.
    structured_intent = fields["intent"] or depiction_from_still(image)
    profile = classify_wan_profile(
        intent=structured_intent,
        character_id=character_id,
        asset_role=asset_role,
        depicted_characters=fields["depicted_characters"],
    )
    if profile == PROFILE_INTENT_MISSING:
        return HOLD_INTENT_MISSING, character_id, asset_role
    if profile != PROFILE_STATIC_SCENE and scenery_declared_by_manifest(
        image,
        sidecar_intent=structured_intent,
        character_id=character_id,
        depicted_characters=fields["depicted_characters"],
    ):
        # Legacy still (written before scenery_only was persisted): the sidecar says
        # not_governed only because scenery_only and not_governed shared the
        # ENVIRONMENT_ONLY still request. The structured manifest depiction for this
        # exact still says scenery_only. Never applied to governed / missing intent.
        structured_intent = "scenery_only"
        profile = classify_wan_profile(
            intent=structured_intent,
            character_id=character_id,
            asset_role=asset_role,
            depicted_characters=fields["depicted_characters"],
        )
    intent = canonical_clip_intent(
        intent=structured_intent,
        character_id=character_id,
        asset_role=asset_role,
        depicted_characters=fields["depicted_characters"],
    )
    if (
        profile == PROFILE_STATIC_SCENE
        and intent == "INTENT_NO"
        and classify_wan_profile(
            intent="INTENT_NO",
            character_id=character_id,
            asset_role=asset_role,
            depicted_characters=fields["depicted_characters"],
        ) != PROFILE_STATIC_SCENE
    ):
        # INTENT_NO is also the historical canonical for not_governed, and the Wan
        # adapter re-classifies it as preserve_frame unless the role is a scenery
        # role (cadence stills carry asset_role ENVIRONMENT_ONLY). Hand the adapter
        # the explicit scenery token so a static_scene decision survives.
        intent = "scenery_only"
    return intent, character_id, asset_role


@dataclass
class CadenceClipAdapter:
    """Map produce_chapter_clip (603cbeb Wan chain) onto ClipResult.

    Cadence is Wan only: the SVD fallback is switched off (``svd_fallback=False``) unless CHAPTER_VIDEO_BACKEND=svd_xt_1_1 is set
    explicitly (that opt-in still produces an SVD-only clip, which stays held for Social).  When Wan reports ComfyUI unreachable the
    adapter waits for /system_stats and retries once.  When Wan really fails the result carries no clip and a ``CLIP_MISSING:...``
    hold reason; the runner keeps the item's 720x1280 still attached so Social can post the still instead."""

    store_root: Path
    produce: Callable[..., Any] | None = None
    wait_ready: Callable[[], bool] | None = None
    cfg: Any = None
    # One run, one clip per input: prepare_media renders each TikTok still, then apply_stage asks for the same clips again
    # (7 raw Wan clips for 4 unique inputs on 2026-12-03).  Key = sha256(still bytes) + the clip parameters.
    _cache: dict = field(default_factory=dict, repr=False, compare=False)
    renders: int = 0

    def _cache_key(self, still: Path, cfg: Any) -> str:
        import hashlib

        digest = hashlib.sha256(Path(still).read_bytes()).hexdigest()
        params = "|".join(str(x) for x in (cfg.backend, tuple(cfg.backend_order), cfg.frames, cfg.fps, cfg.min_seconds, cfg.loop_fallback,
                                           cadence_clip_structured_intent(still)))
        return f"{digest}:{params}"

    def _config(self):
        from dataclasses import replace as _replace
        from tools.chapter_video_wiring import ChapterVideoConfig
        from tools import i2v_backend_registry as reg

        cfg = self.cfg or ChapterVideoConfig.from_env()
        if cfg.backend == reg.BACKEND_ID_WAN_22:
            cfg = _replace(cfg, svd_fallback=False)
        return cfg

    def _wait(self) -> bool:
        waiter = self.wait_ready
        if waiter is None:
            from tools.weekday_cadence_media import wait_for_comfy_stats as waiter
        try:
            return bool(waiter())
        except Exception:
            return False

    def __call__(self, still: Path, *, novel: str = "", chapter: int | None = None, force: bool = False, **_kwargs: Any):
        from tools.weekday_cadence_config import HOLD_CLIP_MISSING
        from tools.weekday_cadence_posts import ClipResult

        produce = self.produce
        if produce is None:
            from tools.chapter_video_wiring import produce_chapter_clip as produce
        cfg = self._config()
        try:
            key = self._cache_key(still, cfg)
        except OSError:
            key = ""
        cached = None if force else (self._cache.get(key) if key else None)
        if cached is not None and (cached.path is None or Path(cached.path).is_file()):
            from dataclasses import replace as _clip_replace

            return _clip_replace(cached, reused_existing=True)   # same still + same clip parameters already rendered in this run

        intent, character_id, asset_role = cadence_clip_structured_intent(still)
        if intent == "INTENT_MISSING":
            clip_result = ClipResult(outcome="MEDIA_HOLD", hold_reason="INTENT_MISSING", path=None)
            if key:
                self._cache[key] = clip_result
            return clip_result

        def _run(suffix: str = ""):
            return produce(
                still,
                workflow_id=f"cadence-{novel}-{chapter}{suffix}",
                store_root=self.store_root,
                still_approved=True,
                source_character_intent=intent,
                source_character_id_or_na=character_id,
                asset_role=asset_role,
                cfg=cfg,
                force=force,
            )

        self.renders += 1
        result = _run()
        if str(getattr(result, "outcome", "") or "") != "SOCIAL_READY" and _comfy_unreachable(getattr(result, "hold_reason", "")):
            if self._wait():
                result = _run("-wan-retry")
        path = getattr(result, "asset_path", None)
        outcome = str(getattr(result, "outcome", "") or "MEDIA_HOLD")
        hold_reason = getattr(result, "hold_reason", None)
        if outcome != "SOCIAL_READY" and not path:
            hold_reason = f"{HOLD_CLIP_MISSING}:WAN_FAILED:{str(hold_reason or 'no clip produced')[:300]}"
        clip_result = ClipResult(
            outcome=outcome,
            backend=getattr(result, "backend_used", None),
            social_hold=bool(getattr(result, "social_hold", False)),
            hold_reason=hold_reason,
            frame_count=int(getattr(result, "frame_count", 0) or 0),
            duration_seconds=float(getattr(result, "duration_seconds", 0) or 0),
            width=int(getattr(result, "width", 0) or 0),
            height=int(getattr(result, "height", 0) or 0),
            path=Path(path) if path else None,
            fallback_used=bool(getattr(result, "fallback_used", False)),
            probe_ok=True if str(getattr(result, "outcome", "")) == "SOCIAL_READY" else None,
            reused_existing=bool(getattr(result, "reused_existing", False)),
        )
        if key:
            self._cache[key] = clip_result
        return clip_result
