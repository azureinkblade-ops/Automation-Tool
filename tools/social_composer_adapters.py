"""Composer adapters for tools/daily_social_poster.py: TikTok Studio, Meta Business Suite
(Facebook + Instagram) and X over the 9222 helper Chrome.

Selectors were read-only verified on 2026-12-13 (composer pages signed in, no clicks):
  TikTok Studio  /tiktokstudio/upload : input[type=file][accept*=".mp4"]; caption editor and
                                        Post button render only after a file is attached.
  Meta Business Suite /latest/composer: caption div[role=combobox][aria-label^="Write into the
                                        dialogue box"]; Publish is div[role=button] "Publish"; the
                                        media file input appears only after "Add photo/video".
  X /compose/post                     : input[data-testid=fileInput], div[data-testid=tweetTextarea_0],
                                        button[data-testid=tweetButton].

Safety: every adapter stages (opens its own tab, attaches media, fills caption) and only clicks the
publish control when live_allowed() is True: --live on the CLI, live_enabled: true in config, the
platform listed in verified_adapters, and for X also auto_post_x: true. The adapter only ever
closes the tab it opened. Nothing here reads cookies or storage.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

COMPOSER_URLS = {
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
    "facebook": "https://business.facebook.com/latest/composer",
    "instagram": "https://business.facebook.com/latest/composer",
    "x": "https://x.com/compose/post",
}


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

POST_URL_MARKERS = {
    "tiktok": ("/tiktokstudio/content", "/video/"),
    "facebook": ("/latest/posts", "/latest/content", "facebook.com/"),
    "instagram": ("/latest/posts", "/latest/content", "instagram.com/p/"),
    "x": ("/status/",),
}


class AdapterError(RuntimeError):
    pass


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
        if sel.add_media:
            page.locator(sel.add_media).first.click(timeout=timeout_ms)
            result.steps.append("add_media")
        page.locator(sel.file_input).first.set_input_files(media_path, timeout=timeout_ms)
        result.steps.append("upload")
        box = page.locator(sel.caption).first
        box.click(timeout=timeout_ms)
        box.fill(caption, timeout=timeout_ms)
        result.steps.append("caption")
        result.staged = True
        allowed, why = live_allowed(platform, config, cli_live)
        if stage_only or not allowed:
            result.reason = "STAGE_ONLY" if stage_only else why
            return result
        page.locator(sel.publish).first.click(timeout=timeout_ms)
        result.steps.append("publish_clicked")
        markers = POST_URL_MARKERS.get(platform, ())
        page.wait_for_url(lambda u: any(m in str(u) for m in markers), timeout=confirm_timeout_ms)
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
