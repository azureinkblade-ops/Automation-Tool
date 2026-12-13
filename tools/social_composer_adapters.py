"""Composer adapters for tools/daily_social_poster.py: TikTok Studio, Meta Business Suite
(Facebook + Instagram) and X over the 9222 helper Chrome.

Selectors were read-only verified on 2026-12-13 (composer pages signed in, no clicks):
  TikTok Studio  /tiktokstudio/upload : input[type=file][accept*=".mp4"]; caption editor and
                                        Post button render only after a file is attached.
  Meta Business Suite /latest/composer: caption div[role=combobox][aria-label^="Write into the
                                        dialogue box"]; Publish is div[role=button] "Publish"; there is
                                        NO file input: "Add photo/video" opens the native file chooser
                                        (page.expect_file_chooser) and a one-time "Include more media"
                                        dialog.
                                        "Post to" is div[role=combobox][aria-haspopup=listbox]; its
                                        multi-select listbox holds role=option rows (aria-selected)
                                        badged with img[alt="Facebook"] / img[alt="Instagram"]
                                        (plus Facebook Group rows, unselected by default). By default
                                        both the Facebook Page and the Instagram account are selected.
                                        "Share to Facebook Story" is input[type=checkbox][role=switch]
                                        [aria-label="Share to Facebook Story"] (state in aria-checked /
                                        checked); it was ON (aria-checked="true") by default.
  X /compose/post                     : input[data-testid=fileInput], div[data-testid=tweetTextarea_0],
                                        button[data-testid=tweetButton].

Safety: every adapter stages (opens its own tab, attaches media, fills caption) and only clicks the
publish control when live_allowed() is True: --live on the CLI, live_enabled: true in config, the
platform listed in verified_adapters, and for X also auto_post_x: true. For Meta (facebook /
instagram) the shared composer destination is narrowed to ONLY the requested platform before the
post is considered staged; if that cannot be done and verified, the adapter fails closed and never
clicks Publish. The adapter only ever closes the tab it opened. Nothing here reads cookies or storage.

Facebook feed posts do not also share to the Facebook Story by default (share_to_facebook_story:
false, overridable per call or in config). For facebook the "Share to Facebook Story" switch is
turned off (confirming the "Stop sharing to Facebook Story" dialog for this post only) and verified off during staging (after destination selection) and again right before
Publish on live runs; if it is missing, ambiguous, unreadable or stays on, the adapter fails closed
(STORY_TOGGLE_FAILED:...) and never clicks Publish.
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
        # Live DOM 2026-12-13: `button:has-text("Post")` also matches the "Posts" nav button, which comes first in
        # document order, so only the data-e2e button is safe to click.
        publish='button[data-e2e="post_video_button"]',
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

# Meta Business Suite "Share to Facebook Story" switch (read-only verified 2026-12-13, ON by default).
META_FACEBOOK_STORY_TOGGLE = 'input[type="checkbox"][role="switch"][aria-label="Share to Facebook Story"]'

# Turning that switch OFF opens a confirm dialog (verified live 2026-12-13) and the switch stays on until it is
# confirmed: heading "Stop sharing to Facebook Story", a radiogroup with value="Once" ("Don't share this post",
# the default) and value="Always" ("Stop sharing all posts": a persistent account setting, never chosen here), and
# Cancel / Confirm buttons.
META_STORY_CONFIRM_HEADING = 'div[role="heading"]:has-text("Stop sharing to Facebook Story")'
META_STORY_CONFIRM_DIALOG = 'div[aria-labelledby]:has(div[role="heading"]:has-text("Stop sharing to Facebook Story"))'
META_STORY_CONFIRM_ONCE = 'input[type="radio"][value="Once"]'
META_STORY_CONFIRM_ALWAYS = 'input[type="radio"][value="Always"]'
META_STORY_CONFIRM_BUTTON = 'div[role="button"]:has-text("Confirm")'
STORY_CONFIRM_WAIT_MS = 3000  # how long to wait for that dialog to open / close (it opens in ~1s live)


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


class StoryToggleError(AdapterError):
    """Facebook "Share to Facebook Story" switch could not be set/verified."""


def resolve_share_to_facebook_story(config: Mapping[str, Any], override: bool | None = None) -> bool:
    """Per-call override wins; else config["share_to_facebook_story"]; default False."""
    if override is not None:
        return override is True
    return config.get("share_to_facebook_story") is True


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


def _caption_readback(box: Any, caption: str) -> str:
    """Informational: does the caption box now hold the start of the caption? Never raises."""
    try:
        try:
            text = str(box.inner_text(timeout=2000) or "")
        except Exception:
            text = str(box.input_value(timeout=2000) or "")
    except Exception:
        return "caption_readback_unavailable"
    want = " ".join(str(caption).split())[:20]
    return "caption_readback_ok" if want and want in " ".join(text.split()) else "caption_readback_mismatch"


def _publish_control_probe(page: Any, sel: Selectors) -> str:
    """Informational: how many publish controls the selector matches after staging (no click)."""
    try:
        return f"publish_control_x{int(page.locator(sel.publish).count())}"
    except Exception:
        return "publish_control_unreadable"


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
    # The composer renders after domcontentloaded: wait for the picker before judging it (live 2026-12-13).
    combo_deadline = time.monotonic() + max(timeout_ms, 0) / 1000.0
    while _count(combo) == 0 and time.monotonic() < combo_deadline:
        time.sleep(0.25)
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


def _switch_state(toggle: Any) -> bool | None:
    """True/False from aria-checked (falling back to is_checked()); None if unreadable."""
    aria = _attr(toggle, "aria-checked").strip().lower()
    if aria in ("true", "false"):
        return aria == "true"
    if aria:
        return None  # e.g. "mixed"
    try:
        checked = toggle.is_checked()
    except Exception:
        return None
    return checked if isinstance(checked, bool) else None


def _confirm_story_off_dialog(page: Any, timeout_ms: int) -> bool:
    """Confirm the "Stop sharing to Facebook Story" dialog for THIS post only. Returns False if no dialog showed.

    Fail closed (StoryToggleError) unless the dialog has exactly one "Once" radio that is selected, exactly one
    "Always" radio that is NOT selected (so "Stop sharing all posts" is never applied) and exactly one Confirm button.
    """
    heading = page.locator(META_STORY_CONFIRM_HEADING)
    deadline = time.monotonic() + max(STORY_CONFIRM_WAIT_MS, 0) / 1000.0
    while _count(heading) == 0 and time.monotonic() < deadline:
        time.sleep(0.25)
    if _count(heading) == 0:
        return False
    dialog = page.locator(META_STORY_CONFIRM_DIALOG)
    dialog = dialog.last if hasattr(dialog, "last") else dialog
    once = dialog.locator(META_STORY_CONFIRM_ONCE)
    always = dialog.locator(META_STORY_CONFIRM_ALWAYS)
    confirm = dialog.locator(META_STORY_CONFIRM_BUTTON)
    if _count(once) != 1 or _count(always) != 1 or _count(confirm) != 1:
        raise StoryToggleError("STORY_CONFIRM_DIALOG_UNEXPECTED")
    if _attr(once, "aria-checked").lower() != "true" or _attr(always, "aria-checked").lower() != "false":
        raise StoryToggleError("STORY_CONFIRM_WRONG_CHOICE")
    confirm.first.click(timeout=timeout_ms)
    gone = time.monotonic() + max(STORY_CONFIRM_WAIT_MS, 0) / 1000.0
    while _count(heading) > 0 and time.monotonic() < gone:
        time.sleep(0.25)
    if _count(heading) > 0:
        raise StoryToggleError("STORY_CONFIRM_STILL_OPEN")
    return True


def ensure_facebook_story_toggle(page: Any, *, share_to_story: bool = False, timeout_ms: int = 60000) -> str:
    """Set and verify the Meta composer "Share to Facebook Story" switch for a Facebook post.

    share_to_story=False (default): the switch must exist exactly once, is clicked off if it is on,
    and must then read off. Missing, ambiguous, unreadable or still-on raises StoryToggleError.
    share_to_story=True: an existing single switch is left on / turned on and verified on; if the
    switch is absent nothing is shared to Story anyway, so that is accepted. Returns a step label.
    Never touches Publish.
    """
    loc = page.locator(META_FACEBOOK_STORY_TOGGLE)
    deadline = time.monotonic() + max(timeout_ms, 0) / 1000.0
    while _count(loc) == 0 and time.monotonic() < deadline:
        time.sleep(0.25)
    n = _count(loc)
    if n == 0:
        if share_to_story:
            return "story_toggle_absent"
        raise StoryToggleError("STORY_TOGGLE_MISSING")
    if n != 1:
        raise StoryToggleError("STORY_TOGGLE_AMBIGUOUS")
    toggle = loc.first if hasattr(loc, "first") else loc
    state = _switch_state(toggle)
    if state is None:
        raise StoryToggleError("STORY_TOGGLE_UNREADABLE")
    want = bool(share_to_story)
    if state != want:
        toggle.click(timeout=timeout_ms)
        if not want:
            _confirm_story_off_dialog(page, timeout_ms)
        state = _switch_state(toggle)
        if state is None:
            raise StoryToggleError("STORY_TOGGLE_UNREADABLE")
    if state != want:
        raise StoryToggleError("STORY_TOGGLE_STILL_CHECKED" if not want else "STORY_TOGGLE_NOT_CHECKED")
    return "story_on" if want else "story_off"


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
    share_to_facebook_story: bool | None = None,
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
        share_story = resolve_share_to_facebook_story(config, share_to_facebook_story)
        if platform == "facebook":
            try:
                result.steps.append(ensure_facebook_story_toggle(page, share_to_story=share_story,
                                                                 timeout_ms=timeout_ms))
            except StoryToggleError as exc:
                result.reason = f"STORY_TOGGLE_FAILED:{exc}"
                return result
        if sel.add_media:
            # Meta has no persistent <input type=file>: clicking "Add photo/video" opens the native chooser
            # (verified live 2026-12-13: 0 file inputs before and after the click). Intercept it instead.
            with page.expect_file_chooser(timeout=timeout_ms) as chooser_info:
                page.locator(sel.add_media).first.click(timeout=timeout_ms)
            chooser_info.value.set_files(media_path)
            result.steps.append("add_media")
            result.steps.append("upload")
        elif media_path or platform != "x":
            page.locator(sel.file_input).first.set_input_files(media_path, timeout=timeout_ms)
            result.steps.append("upload")
        else:
            result.steps.append("text_only")  # only X may stage a text-only post
        box = page.locator(sel.caption).first
        box.click(timeout=timeout_ms)
        method = _fill_caption(page, box, caption, timeout_ms)
        result.steps.append("caption" if method == "fill" else "caption_insert_text")
        allowed, why = live_allowed(platform, config, cli_live)
        if stage_only or not allowed:
            result.steps.append(_caption_readback(box, caption))  # informational, staging runs only
            result.steps.append(_publish_control_probe(page, sel))  # presence only; never clicked here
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
        if platform == "facebook":
            # Re-verify the Story switch right before publishing in case it changed while staging.
            try:
                ensure_facebook_story_toggle(page, share_to_story=share_story, timeout_ms=timeout_ms)
            except StoryToggleError as exc:
                result.reason = f"STORY_TOGGLE_FAILED:{exc}"
                return result
            result.steps.append("story_reverified")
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
