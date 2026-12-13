"""Composer adapters for tools/daily_social_poster.py: TikTok Studio, Meta Business Suite
(Facebook + Instagram) and X over the 9222 helper Chrome.

Selectors were read-only verified on 2026-12-13 (composer pages signed in, no clicks):
  TikTok Studio  /tiktokstudio/upload : input[type=file][accept*=".mp4"]; caption editor and
                                        Post button render only after a file is attached.
  Meta Business Suite /latest/composer: caption div[role=combobox][aria-label^="Write into the
                                        dialogue box"]; Publish is div[role=button] "Publish"; the
                                        media file input appears only after "Add photo/video".
                                        "Post to" is div[role=combobox][aria-haspopup=listbox]; its
                                        multi-select listbox holds role=option rows (aria-selected)
                                        badged with img[alt="Facebook"] / img[alt="Instagram"]
                                        (plus Facebook Group rows, unselected by default). By default
                                        both the Facebook Page and the Instagram account are selected.
  X /compose/post                     : input[data-testid=fileInput], div[data-testid=tweetTextarea_0],
                                        button[data-testid=tweetButton].

Safety: every adapter stages (opens its own tab, attaches media, fills caption) and only clicks the
publish control when live_allowed() is True: --live on the CLI, live_enabled: true in config, the
platform listed in verified_adapters, and for X also auto_post_x: true. For Meta (facebook /
instagram) the shared composer destination is narrowed to ONLY the requested platform before the
post is considered staged; if that cannot be done and verified, the adapter fails closed and never
clicks Publish. The adapter only ever closes the tab it opened. Nothing here reads cookies or storage.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

COMPOSER_URLS = {
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
    "facebook": "https://business.facebook.com/latest/composer",
    "instagram": "https://business.facebook.com/latest/composer",
    "x": "https://x.com/compose/post",
}

META_PLATFORMS = ("facebook", "instagram")


@dataclass(frozen=True)
class Selectors:
    file_input: str
    caption: str
    publish: str
    add_media: str = ""
    login_markers: tuple[str, ...] = ("/login", "/signin", "/i/flow/login", "/accounts/login")


SELECTORS: dict[str, Selectors] = {
    "tiktok": Selectors(
        file_input='input[type="file"][accept*=".mp4"]',
        caption='div[contenteditable="true"]',
        publish='button[data-e2e="post_video_button"], button:has-text("Post")',
    ),
    "facebook": Selectors(
        add_media='div[role="button"]:has-text("Add photo/video")',
        file_input='input[type="file"]',
        caption='div[role="combobox"][aria-label^="Write into the dialogue box"]',
        publish='div[role="button"]:has-text("Publish")',
    ),
    "x": Selectors(
        file_input='input[data-testid="fileInput"]',
        caption='div[data-testid="tweetTextarea_0"]',
        publish='button[data-testid="tweetButton"]',
    ),
}
SELECTORS["instagram"] = SELECTORS["facebook"]

# Meta Business Suite destination picker ("Post to").
META_POST_TO_COMBOBOX = 'div[role="combobox"][aria-haspopup="listbox"]'
META_DESTINATION_OPTIONS = '[role="listbox"] [role="option"]'
META_PLATFORM_BADGE = {"facebook": 'img[alt="Facebook"]', "instagram": 'img[alt="Instagram"]'}

# Genuine post-publish URL markers only. Never include a bare site root such as "facebook.com/":
# it also matches the composer URL (business.facebook.com/latest/composer).
POST_URL_MARKERS = {
    "tiktok": ("/tiktokstudio/content", "/video/"),
    "facebook": ("/latest/posts/published_posts", "/latest/posts", "/latest/content", "/posts/", "/reel/",
                 "/permalink/", "/permalink.php", "story_fbid="),
    "instagram": ("/latest/posts", "/latest/content", "instagram.com/p/", "instagram.com/reel/"),
    "x": ("/status/",),
}

# Any URL still on a composer/upload page is never treated as a published post.
COMPOSER_URL_PATHS = ("/latest/composer", "/compose/post", "/tiktokstudio/upload")


class AdapterError(RuntimeError):
    pass


class DestinationError(AdapterError):
    """Meta destination could not be narrowed to exactly the requested platform."""


def live_allowed(platform: str, config: Mapping[str, Any], cli_live: bool) -> tuple[bool, str]:
    """All gates must pass to click publish. Returns (allowed, reason)."""
    platform = str(platform).lower()
    if not cli_live:
        return False, "NOT_LIVE_CLI"
    if config.get("live_enabled") is not True:
        return False, "LIVE_DISABLED_IN_CONFIG"
    verified = [str(p).lower() for p in (config.get("verified_adapters") or [])]
    if platform not in verified:
        return False, "ADAPTER_NOT_VERIFIED"
    if platform == "x" and config.get("auto_post_x") is not True:
        return False, "AUTO_POST_X_OFF"
    if platform not in SELECTORS:
        return False, "UNKNOWN_PLATFORM"
    return True, ""


def is_published_url(platform: str, url: Any) -> bool:
    """True only if url looks like a post-publish page and is not still a composer page."""
    low = str(url or "").lower()
    if not low or any(p in low for p in COMPOSER_URL_PATHS):
        return False
    return any(m.lower() in low for m in POST_URL_MARKERS.get(str(platform).lower(), ()))


@dataclass
class AdapterResult:
    platform: str
    staged: bool = False
    posted: bool = False
    post_url: str = ""
    reason: str = ""
    steps: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"platform": self.platform, "staged": self.staged, "posted": self.posted,
                "postUrl": self.post_url, "reason": self.reason, "steps": list(self.steps)}


def _is_login(url: str, sel: Selectors) -> bool:
    low = str(url or "").lower()
    return any(m in low for m in sel.login_markers)


def _fill_caption(page: Any, box: Any, caption: str, timeout_ms: int) -> str:
    """Fill the caption. If fill() fails on a contenteditable element (React editors often reject
    fill), fall back to clicking it and typing with keyboard.insert_text. Returns the method used."""
    try:
        box.fill(caption, timeout=timeout_ms)
        return "fill"
    except Exception:
        try:
            editable = box.get_attribute("contenteditable", timeout=timeout_ms)
        except Exception:
            editable = None
        if str(editable or "").lower() != "true":
            raise
        box.click(timeout=timeout_ms)
        page.keyboard.insert_text(caption)
        return "insert_text"


def _count(locator: Any) -> int:
    return int(locator.count())


def _attr(locator: Any, name: str) -> str:
    try:
        return str(locator.get_attribute(name) or "")
    except Exception:
        return ""


def _option_platform(option: Any) -> str:
    hits = [p for p, badge in META_PLATFORM_BADGE.items() if _count(option.locator(badge)) > 0]
    return hits[0] if len(hits) == 1 else ""


def _is_group_option(option: Any) -> bool:
    try:
        text = str(option.inner_text() or "")
    except Exception:
        return True  # unreadable: treat as a group so it is never mistaken for the target
    return "group" in text.lower()


def _selected(option: Any) -> bool | None:
    value = _attr(option, "aria-selected").lower()
    if value == "true":
        return True
    if value == "false":
        return False
    return None


def select_meta_destination(page: Any, platform: str, timeout_ms: int = 60000) -> None:
    """Narrow the shared Meta Business Suite "Post to" picker to ONLY the requested platform.

    Checks the requested platform's destination and unchecks the other platform's (and any selected
    Facebook Group). Raises DestinationError, before anything is published, unless exactly one
    destination option is the requested platform's non-group target, the other platform's option is
    present, and after toggling the selection verifies as exactly the target.
    """
    platform = str(platform).lower()
    if platform not in META_PLATFORMS:
        raise DestinationError(f"META_DESTINATION_UNSUPPORTED:{platform}")
    other = "instagram" if platform == "facebook" else "facebook"

    combo = page.locator(META_POST_TO_COMBOBOX)
    if _count(combo) != 1:
        raise DestinationError("META_DESTINATION_COMBOBOX_NOT_UNIQUE")
    combo = combo.first
    if _attr(combo, "aria-expanded").lower() != "true":
        combo.click(timeout=timeout_ms)

    options = page.locator(META_DESTINATION_OPTIONS)
    deadline = time.monotonic() + max(timeout_ms, 0) / 1000.0
    while _count(options) == 0 and time.monotonic() < deadline:
        time.sleep(0.25)
    n = _count(options)
    if n == 0:
        raise DestinationError("META_DESTINATION_TOGGLES_MISSING")

    rows = []
    for i in range(n):
        opt = options.nth(i)
        rows.append({"opt": opt, "platform": _option_platform(opt), "group": _is_group_option(opt)})
    targets = [r for r in rows if r["platform"] == platform and not r["group"]]
    if len(targets) != 1:
        raise DestinationError("META_DESTINATION_TARGET_NOT_UNIQUE")
    if not any(r["platform"] == other and not r["group"] for r in rows):
        raise DestinationError("META_DESTINATION_OTHER_PLATFORM_MISSING")
    if any(not r["platform"] for r in rows):
        raise DestinationError("META_DESTINATION_UNKNOWN_OPTION")
    target = targets[0]

    if _selected(target["opt"]) is not True:
        target["opt"].click(timeout=timeout_ms)
    for r in rows:
        if r is target:
            continue
        state = _selected(r["opt"])
        if state is None:
            raise DestinationError("META_DESTINATION_STATE_UNREADABLE")
        if state:
            r["opt"].click(timeout=timeout_ms)

    # Verify: exactly the target is selected.
    if _selected(target["opt"]) is not True:
        raise DestinationError("META_DESTINATION_TARGET_NOT_SELECTED")
    for r in rows:
        if r is not target and _selected(r["opt"]) is not False:
            raise DestinationError("META_DESTINATION_OTHER_STILL_SELECTED")

    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    if _attr(combo, "aria-expanded").lower() == "true":
        combo.click(timeout=timeout_ms)


def run_adapter(platform: str, context: Any, media_path: str, caption: str, **kwargs: Any) -> dict[str, Any]:
    """Stage (and, only when every gate passes, publish) one post; see _run_adapter."""
    return _run_adapter(platform, context, media_path, caption, **kwargs).as_dict()


def _run_adapter(
    platform: str,
    context: Any,
    media_path: str,
    caption: str,
    *,
    config: Mapping[str, Any],
    cli_live: bool = False,
    stage_only: bool = False,
    timeout_ms: int = 60000,
    confirm_timeout_ms: int = 120000,
) -> AdapterResult:
    """Open a fresh tab in context, stage media + caption, and publish only if every gate passes.

    context is a Playwright BrowserContext (or a test double with new_page()). The tab this call
    opened is always closed; no other tab is touched.
    """
    platform = str(platform).lower()
    result = AdapterResult(platform=platform)
    sel = SELECTORS.get(platform)
    if sel is None:
        result.reason = "UNKNOWN_PLATFORM"
        return result
    page = context.new_page()
    result.steps.append("open_tab")
    try:
        page.goto(COMPOSER_URLS[platform], wait_until="domcontentloaded", timeout=timeout_ms)
        if _is_login(page.url, sel):
            result.reason = "SIGNED_OUT"
            return result
        result.steps.append("composer_loaded")
        if platform in META_PLATFORMS:
            try:
                select_meta_destination(page, platform, timeout_ms=timeout_ms)
            except DestinationError as exc:
                result.reason = f"DESTINATION_FAILED:{exc}"
                return result
            result.steps.append("destination_" + platform)
        if sel.add_media:
            page.locator(sel.add_media).first.click(timeout=timeout_ms)
            result.steps.append("add_media")
        page.locator(sel.file_input).first.set_input_files(media_path, timeout=timeout_ms)
        result.steps.append("upload")
        box = page.locator(sel.caption).first
        box.click(timeout=timeout_ms)
        method = _fill_caption(page, box, caption, timeout_ms)
        result.steps.append("caption" if method == "fill" else "caption_insert_text")
        allowed, why = live_allowed(platform, config, cli_live)
        if stage_only or not allowed:
            result.staged = True
            result.reason = "STAGE_ONLY" if stage_only else why
            return result
        if platform in META_PLATFORMS:
            # Re-verify right before publishing in case the destination changed while staging.
            try:
                select_meta_destination(page, platform, timeout_ms=timeout_ms)
            except DestinationError as exc:
                result.reason = f"DESTINATION_FAILED:{exc}"
                return result
            result.steps.append("destination_reverified")
        result.staged = True
        page.locator(sel.publish).first.click(timeout=timeout_ms)
        result.steps.append("publish_clicked")
        page.wait_for_url(lambda u: is_published_url(platform, u), timeout=confirm_timeout_ms)
        if not is_published_url(platform, page.url):
            result.reason = "CONFIRMATION_URL_NOT_PUBLISHED"
            return result
        result.post_url = str(page.url)
        result.posted = True
        result.steps.append("confirmed")
        return result
    except Exception as exc:
        result.reason = f"ERROR:{type(exc).__name__}:{str(exc)[:160]}"
        return result
    finally:
        try:
            page.close()
            result.steps.append("tab_closed")
        except Exception:
            pass
