from __future__ import annotations

import pytest

from tools import social_composer_adapters as sca


@pytest.fixture(autouse=True)
def _no_dialog_wait(monkeypatch):
    """The fake DOM never opens the Story confirm dialog late; do not sleep waiting for it."""
    monkeypatch.setattr(sca, "STORY_CONFIRM_WAIT_MS", 0)


class FakeKeyboard:
    def __init__(self, page):
        self.page = page

    def insert_text(self, text):
        self.page.log.append(("insert_text", text))

    def press(self, key):
        self.page.log.append(("key", key))
        if key == "Escape" and self.page.meta is not None:
            self.page.meta["expanded"] = False


class FakeLocator:
    def __init__(self, page, sel, kind="generic", index=None):
        self.page, self.sel, self.kind, self.index = page, sel, kind, index
        self.first = self
        self.last = self

    # --- collection helpers -------------------------------------------------
    def _options(self):
        return self.page.meta["options"] if self.page.meta is not None else []

    def count(self):
        if self.kind == "combo":
            return self.page.meta.get("combos", 1) if self.page.meta is not None else 0
        if self.kind == "options":
            return len(self._options())
        if self.kind == "story":
            return self.page.story["count"]
        if self.kind == "story_heading":
            return 1 if self.page.story.get("dialog") else 0
        if self.kind == "story_dialog":
            return 1 if self.page.story.get("dialog") else 0
        if self.kind in ("story_radio", "story_confirm"):
            return self.page.story.get("dialog_missing", {}).get(self.kind + ":" + self.sel, 1)
        if self.kind == "badge":
            opt = self._options()[self.index]
            return 1 if opt["platform"] == self.sel else 0
        return 1

    def nth(self, i):
        return FakeLocator(self.page, self.sel, "option", i)

    def locator(self, sel):
        if self.kind == "story_dialog":
            if sel in (sca.META_STORY_CONFIRM_ONCE, sca.META_STORY_CONFIRM_ALWAYS):
                return FakeLocator(self.page, sel, "story_radio")
            if sel == sca.META_STORY_CONFIRM_BUTTON:
                return FakeLocator(self.page, sel, "story_confirm")
        if self.kind == "option":
            for plat, badge in sca.META_PLATFORM_BADGE.items():
                if sel == badge:
                    return FakeLocator(self.page, plat, "badge", self.index)
        return FakeLocator(self.page, sel)

    def get_attribute(self, name, timeout=None):
        if self.kind == "combo" and name == "aria-expanded":
            return "true" if self.page.meta["expanded"] else "false"
        if self.kind == "option" and name == "aria-selected":
            opt = self._options()[self.index]
            if opt.get("unreadable"):
                return None
            return "true" if opt["selected"] else "false"
        if self.kind == "story_radio" and name == "aria-checked":
            return "true" if self.page.story["dialog_choice"].get(self.sel) else "false"
        if self.kind == "story" and name == "aria-checked":
            st = self.page.story
            if st.get("unreadable"):
                return None
            if st.get("aria") is not None:
                return st["aria"]
            return "true" if st["checked"] else "false"
        if self.sel == self.page.caption_sel and name == "contenteditable":
            return "true" if self.page.contenteditable else None
        return None

    def is_checked(self, timeout=None):
        if self.kind == "story":
            if self.page.story.get("unreadable"):
                raise RuntimeError("state unreadable")
            return self.page.story["checked"]
        raise RuntimeError("not a checkbox")

    def inner_text(self, timeout=None):
        if self.kind == "option":
            opt = self._options()[self.index]
            return opt["name"] + ("\nPublic group - 341 members" if opt.get("group") else "")
        return ""

    def wait_for(self, state=None, timeout=None):
        return None

    # --- actions ------------------------------------------------------------
    def click(self, timeout=None):
        if self.kind == "story_confirm":
            self.page.log.append(("story_confirm_click",))
            self.page.story["dialog"] = False
            self.page.story["checked"] = False
            return
        if self.kind == "story":
            self.page.log.append(("story_click",))
            hook = self.page.story.get("on_click")
            if hook is not None:
                hook(self.page)
            elif self.page.story.get("needs_confirm") and self.page.story["checked"]:
                self.page.story["dialog"] = True  # the switch stays on until the dialog is confirmed
            elif not self.page.story.get("stuck"):
                self.page.story["checked"] = not self.page.story["checked"]
            return
        if self.kind == "combo":
            self.page.log.append(("click", "post_to_combobox"))
            self.page.meta["expanded"] = not self.page.meta["expanded"]
            return
        if self.kind == "option":
            opt = self._options()[self.index]
            self.page.log.append(("toggle", opt["name"]))
            if not opt.get("stuck"):
                opt["selected"] = not opt["selected"]
            return
        self.page.log.append(("click", self.sel))
        if self.sel in self.page.fail_on:
            raise TimeoutError("selector not found: " + self.sel)
        if self.sel == self.page.publish_sel and self.page.after_publish_url:
            self.page.url = self.page.after_publish_url

    def fill(self, text, timeout=None):
        self.page.log.append(("fill", self.sel, text))
        if self.page.fill_raises and self.sel == self.page.caption_sel:
            raise RuntimeError("Element is not an <input>, <textarea> or [contenteditable] element")

    def set_input_files(self, path, timeout=None):
        self.page.log.append(("upload", self.sel, path))
        if self.sel in self.page.fail_on:
            raise TimeoutError("no file input")


def default_meta():
    return {
        "expanded": False,
        "combos": 1,
        "options": [
            {"name": "Azure Inkblade Stories", "platform": "facebook", "selected": True},
            {"name": "azureinkblade", "platform": "instagram", "selected": True},
            {"name": "Some Group", "platform": "facebook", "selected": False, "group": True},
        ],
    }


class FakePage:
    def __init__(self, landing_url, publish_sel="", after_publish_url="", fail_on=(), meta=None,
                 caption_sel="", fill_raises=False, contenteditable=True, confirm_url_override=None,
                 story=None):
        self.url = ""
        self.landing_url = landing_url
        self.publish_sel = publish_sel
        self.after_publish_url = after_publish_url
        self.fail_on = set(fail_on)
        self.log = []
        self.closed = False
        self.meta = meta
        self.caption_sel = caption_sel
        self.fill_raises = fill_raises
        self.contenteditable = contenteditable
        self.confirm_url_override = confirm_url_override
        self.keyboard = FakeKeyboard(self)
        # Meta "Share to Facebook Story" switch: ON by default, as seen live on 2026-12-13.
        self.story = {"count": 1, "checked": True,
                      "dialog_choice": {sca.META_STORY_CONFIRM_ONCE: True, sca.META_STORY_CONFIRM_ALWAYS: False}}
        if story:
            self.story.update(story)

    def goto(self, url, **kw):
        self.log.append(("goto", url))
        self.url = self.landing_url or url

    def locator(self, sel):
        if sel == sca.META_STORY_CONFIRM_HEADING:
            return FakeLocator(self, sel, "story_heading")
        if sel == sca.META_STORY_CONFIRM_DIALOG:
            return FakeLocator(self, sel, "story_dialog")
        if sel == sca.META_FACEBOOK_STORY_TOGGLE:
            loc = FakeLocator(self, sel, "story")
            return loc
        if self.meta is not None and sel == sca.META_POST_TO_COMBOBOX:
            return FakeLocator(self, sel, "combo")
        if self.meta is not None and sel == sca.META_DESTINATION_OPTIONS:
            loc = FakeLocator(self, sel, "options")
            loc.first = FakeLocator(self, sel, "option", 0)
            return loc
        return FakeLocator(self, sel)

    def expect_file_chooser(self, timeout=None):
        return FakeChooserCtx(self)

    def wait_for_url(self, pred, timeout=None):
        if self.confirm_url_override is not None:
            self.url = self.confirm_url_override
        if not pred(self.url):
            raise TimeoutError("no post url")

    def close(self):
        self.closed = True


class FakeChooser:
    """Meta opens a native file chooser (no <input type=file> in the DOM); uploads go through set_files."""

    def __init__(self, page):
        self.page = page

    def set_files(self, path):
        FakeLocator(self.page, sca.SELECTORS["facebook"].file_input).set_input_files(path)


class FakeChooserCtx:
    def __init__(self, page):
        self.page = page
        self.value = FakeChooser(page)

    def __enter__(self):
        self.page.log.append(("chooser_armed",))
        return self

    def __exit__(self, *exc):
        return False


class FakeContext:
    def __init__(self, page):
        self.page = page
        self.opened = 0

    def new_page(self):
        self.opened += 1
        return self.page


LIVE_CFG = {"live_enabled": True, "verified_adapters": ["tiktok", "facebook", "instagram", "x"], "auto_post_x": True}


def clicked(page, sel):
    return ("click", sel) in page.log


def meta_page(platform, meta=None, **kw):
    sel = sca.SELECTORS[platform]
    return FakePage("", publish_sel=sel.publish, meta=default_meta() if meta is None else meta,
                    caption_sel=sel.caption, **kw)


def selected_names(page):
    return [o["name"] for o in page.meta["options"] if o["selected"]]


# ---------------------------------------------------------------- existing behaviour

def test_gates_require_cli_config_verified_and_x_flag():
    assert sca.live_allowed("tiktok", LIVE_CFG, False) == (False, "NOT_LIVE_CLI")
    assert sca.live_allowed("tiktok", {**LIVE_CFG, "live_enabled": False}, True) == (False, "LIVE_DISABLED_IN_CONFIG")
    assert sca.live_allowed("tiktok", {**LIVE_CFG, "verified_adapters": ["x"]}, True) == (False, "ADAPTER_NOT_VERIFIED")
    assert sca.live_allowed("x", {**LIVE_CFG, "auto_post_x": False}, True) == (False, "AUTO_POST_X_OFF")
    assert sca.live_allowed("tiktok", LIVE_CFG, True) == (True, "")


def test_default_config_never_clicks_publish():
    for platform in ("tiktok", "facebook", "instagram", "x"):
        sel = sca.SELECTORS[platform]
        page = FakePage("", publish_sel=sel.publish, meta=default_meta() if platform in sca.META_PLATFORMS else None)
        ctx = FakeContext(page)
        out = sca.run_adapter(platform, ctx, "C:/m.mp4", "cap", config={"live_enabled": False}, cli_live=True)
        assert out["staged"] is True and out["posted"] is False
        assert out["reason"] == "LIVE_DISABLED_IN_CONFIG"
        assert not clicked(page, sel.publish)
        assert page.closed and ctx.opened == 1 and out["steps"][-1] == "tab_closed"


def test_stage_only_overrides_live():
    sel = sca.SELECTORS["x"]
    page = FakePage("", publish_sel=sel.publish)
    out = sca.run_adapter("x", FakeContext(page), "m.mp4", "hi", config=LIVE_CFG, cli_live=True, stage_only=True)
    assert out["reason"] == "STAGE_ONLY" and not clicked(page, sel.publish)
    assert ("upload", sel.file_input, "m.mp4") in page.log
    assert ("fill", sel.caption, "hi") in page.log


def test_live_post_captures_confirmation_url():
    sel = sca.SELECTORS["x"]
    page = FakePage("", publish_sel=sel.publish, after_publish_url="https://x.com/azureinkblade/status/123")
    out = sca.run_adapter("x", FakeContext(page), "m.mp4", "hi", config=LIVE_CFG, cli_live=True)
    assert out["posted"] is True and out["postUrl"].endswith("/status/123")
    assert out["steps"] == ["open_tab", "composer_loaded", "upload", "caption", "publish_clicked", "confirmed", "tab_closed"]


def test_meta_clicks_add_media_before_upload():
    sel = sca.SELECTORS["facebook"]
    page = meta_page("facebook")
    sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config={})
    kinds = [e[0] + ":" + e[1] for e in page.log if e[0] in ("click", "upload")]
    assert kinds.index("click:" + sel.add_media) < kinds.index("upload:" + sel.file_input)


def test_meta_uploads_through_the_file_chooser_armed_before_the_click():
    sel = sca.SELECTORS["facebook"]
    page = meta_page("facebook")
    out = sca.run_adapter("facebook", FakeContext(page), "m.png", "c", config={}, stage_only=True)
    assert out["staged"] is True and out["steps"].index("add_media") < out["steps"].index("upload")
    log = page.log
    assert log.index(("chooser_armed",)) < log.index(("click", sel.add_media)) < log.index(("upload", sel.file_input, "m.png"))
    assert out["steps"].count("upload") == 1


def test_tiktok_publish_selector_cannot_match_the_posts_nav_button():
    pub = sca.SELECTORS["tiktok"].publish
    assert pub == 'button[data-e2e="post_video_button"]' and "has-text" not in pub


def test_signed_out_stops_before_upload():
    page = FakePage("https://x.com/i/flow/login")
    out = sca.run_adapter("x", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert out["reason"] == "SIGNED_OUT" and out["staged"] is False
    assert not any(e[0] == "upload" for e in page.log) and page.closed


def test_upload_error_reports_and_closes_tab():
    sel = sca.SELECTORS["tiktok"]
    page = FakePage("", fail_on=[sel.file_input])
    out = sca.run_adapter("tiktok", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert out["reason"].startswith("ERROR:TimeoutError") and not out["posted"] and page.closed


def test_missing_confirmation_is_not_posted():
    sel = sca.SELECTORS["tiktok"]
    page = FakePage("", publish_sel=sel.publish, after_publish_url="https://www.tiktok.com/tiktokstudio/upload")
    out = sca.run_adapter("tiktok", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert out["posted"] is False and out["reason"].startswith("ERROR:TimeoutError") and page.closed


def test_unknown_platform_opens_nothing():
    ctx = FakeContext(FakePage(""))
    assert sca.run_adapter("myspace", ctx, "m", "c", config=LIVE_CFG)["reason"] == "UNKNOWN_PLATFORM"
    assert ctx.opened == 0


# ---------------------------------------------------------------- 1. post-URL confirmation

def test_facebook_markers_do_not_include_bare_site_root():
    assert "facebook.com/" not in sca.POST_URL_MARKERS["facebook"]
    assert "/latest/posts/published_posts" in sca.POST_URL_MARKERS["facebook"]


@pytest.mark.parametrize("url", [
    "https://business.facebook.com/latest/composer",
    "https://business.facebook.com/latest/composer/",
    "https://business.facebook.com/latest/composer?asset_id=123",
    "https://www.facebook.com/",
    "https://business.facebook.com/latest/composer/posts/",
])
def test_facebook_composer_url_never_confirms_posted(url):
    assert sca.is_published_url("facebook", url) is False


@pytest.mark.parametrize("url", [
    "https://business.facebook.com/latest/posts/published_posts",
    "https://business.facebook.com/latest/posts/published_posts/?business_id=1",
    "https://www.facebook.com/azureinkbladestories/posts/123456",
    "https://www.facebook.com/reel/987654",
    "https://www.facebook.com/permalink.php?story_fbid=1&id=2",
])
def test_facebook_published_urls_confirm(url):
    assert sca.is_published_url("facebook", url) is True


@pytest.mark.parametrize("platform,url", [
    ("instagram", "https://business.facebook.com/latest/composer"),
    ("x", "https://x.com/compose/post"),
    ("tiktok", "https://www.tiktok.com/tiktokstudio/upload"),
])
def test_other_composer_urls_never_confirm(platform, url):
    assert sca.is_published_url(platform, url) is False


def test_facebook_live_staying_on_composer_is_not_posted():
    sel = sca.SELECTORS["facebook"]
    page = meta_page("facebook", after_publish_url="https://business.facebook.com/latest/composer")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert clicked(page, sel.publish)
    assert out["posted"] is False and out["reason"].startswith("ERROR:TimeoutError") and page.closed


def test_facebook_live_published_posts_url_confirms():
    page = meta_page("facebook", after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert out["posted"] is True and out["postUrl"].endswith("/latest/posts/published_posts")


def test_confirmation_rechecks_final_url():
    # wait_for_url matched, but the page ended back on the composer: must not count as posted.
    page = meta_page("facebook", after_publish_url="https://business.facebook.com/latest/posts/published_posts",
                     confirm_url_override="https://business.facebook.com/latest/composer")
    orig = page.wait_for_url

    def wait_then_bounce(pred, timeout=None):
        assert pred("https://business.facebook.com/latest/posts/published_posts")
        page.url = "https://business.facebook.com/latest/composer"
    page.wait_for_url = wait_then_bounce
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    page.wait_for_url = orig
    assert out["posted"] is False and out["reason"] == "CONFIRMATION_URL_NOT_PUBLISHED"


# ---------------------------------------------------------------- 2. Meta destination selection

def test_facebook_only_destination_selected_and_published():
    sel = sca.SELECTORS["facebook"]
    page = meta_page("facebook", after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert out["posted"] is True
    assert selected_names(page) == ["Azure Inkblade Stories"]
    assert ("toggle", "azureinkblade") in page.log
    assert "destination_facebook" in out["steps"] and "destination_reverified" in out["steps"]
    assert out["steps"].index("destination_facebook") < out["steps"].index("upload")
    assert clicked(page, sel.publish)


def test_instagram_only_destination_selected_and_published():
    page = meta_page("instagram", after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    out = sca.run_adapter("instagram", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert out["posted"] is True
    assert selected_names(page) == ["azureinkblade"]
    assert ("toggle", "Azure Inkblade Stories") in page.log
    assert "destination_instagram" in out["steps"]


def test_staging_meta_also_narrows_destination_without_publishing():
    sel = sca.SELECTORS["instagram"]
    page = meta_page("instagram")
    out = sca.run_adapter("instagram", FakeContext(page), "m.mp4", "c", config={"live_enabled": False}, cli_live=True)
    assert out["staged"] is True and out["posted"] is False
    assert selected_names(page) == ["azureinkblade"]
    assert not clicked(page, sel.publish)


def test_selected_facebook_group_is_unchecked():
    meta = default_meta()
    meta["options"][2]["selected"] = True
    page = meta_page("facebook", meta=meta)
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config={})
    assert out["staged"] is True
    assert selected_names(page) == ["Azure Inkblade Stories"]


def test_target_initially_unselected_gets_checked():
    meta = default_meta()
    meta["options"][1]["selected"] = False
    page = meta_page("instagram", meta=meta)
    sca.run_adapter("instagram", FakeContext(page), "m.mp4", "c", config={})
    assert selected_names(page) == ["azureinkblade"]


def _assert_destination_failed(page, out, platform):
    sel = sca.SELECTORS[platform]
    assert out["staged"] is False and out["posted"] is False
    assert out["reason"].startswith("DESTINATION_FAILED:"), out["reason"]
    assert not clicked(page, sel.publish)
    assert not any(e[0] == "upload" for e in page.log)
    assert page.closed


def test_fail_closed_when_destination_toggles_missing():
    meta = default_meta()
    meta["options"] = []
    page = meta_page("facebook", meta=meta)
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True, timeout_ms=0)
    _assert_destination_failed(page, out, "facebook")
    assert "META_DESTINATION_TOGGLES_MISSING" in out["reason"]


def test_fail_closed_when_post_to_combobox_not_unique():
    meta = default_meta()
    meta["combos"] = 0
    page = meta_page("instagram", meta=meta)
    out = sca.run_adapter("instagram", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True, timeout_ms=0)
    _assert_destination_failed(page, out, "instagram")
    assert "META_DESTINATION_COMBOBOX_NOT_UNIQUE" in out["reason"]


def test_fail_closed_when_other_platform_cannot_be_unchecked():
    meta = default_meta()
    meta["options"][1]["stuck"] = True  # Instagram stays selected after click
    page = meta_page("facebook", meta=meta)
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    _assert_destination_failed(page, out, "facebook")
    assert "META_DESTINATION_OTHER_STILL_SELECTED" in out["reason"]


def test_fail_closed_when_target_cannot_be_checked():
    meta = default_meta()
    meta["options"][1]["selected"] = False
    meta["options"][1]["stuck"] = True
    page = meta_page("instagram", meta=meta)
    out = sca.run_adapter("instagram", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    _assert_destination_failed(page, out, "instagram")
    assert "META_DESTINATION_TARGET_NOT_SELECTED" in out["reason"]


def test_fail_closed_when_target_platform_option_ambiguous():
    meta = default_meta()
    meta["options"].append({"name": "Second Page", "platform": "facebook", "selected": False})
    page = meta_page("facebook", meta=meta)
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    _assert_destination_failed(page, out, "facebook")
    assert "META_DESTINATION_TARGET_NOT_UNIQUE" in out["reason"]


def test_fail_closed_when_other_platform_option_missing():
    meta = default_meta()
    meta["options"] = [meta["options"][0]]
    page = meta_page("facebook", meta=meta)
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    _assert_destination_failed(page, out, "facebook")
    assert "META_DESTINATION_OTHER_PLATFORM_MISSING" in out["reason"]


def test_fail_closed_when_destination_changes_before_publish():
    sel = sca.SELECTORS["facebook"]
    page = meta_page("facebook", after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    orig_upload = FakeLocator.set_input_files

    def upload_and_reselect_instagram(self, path, timeout=None):
        orig_upload(self, path, timeout)
        for o in page.meta["options"]:
            if o["platform"] == "instagram":
                o["selected"] = True
                o["stuck"] = True
    FakeLocator.set_input_files = upload_and_reselect_instagram
    try:
        out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    finally:
        FakeLocator.set_input_files = orig_upload
    assert out["staged"] is False and out["posted"] is False
    assert out["reason"].startswith("DESTINATION_FAILED:")
    assert not clicked(page, sel.publish) and page.closed


def test_non_meta_platforms_skip_destination_step():
    for platform in ("tiktok", "x"):
        page = FakePage("")
        out = sca.run_adapter(platform, FakeContext(page), "m.mp4", "c", config={})
        assert not any(s.startswith("destination") for s in out["steps"])


def test_x_may_stage_a_text_only_post_but_other_platforms_still_upload():
    out = sca.run_adapter("x", FakeContext(FakePage("")), "", "c", config={}, stage_only=True)
    assert out["staged"] is True and "text_only" in out["steps"] and "upload" not in out["steps"]
    out = sca.run_adapter("tiktok", FakeContext(FakePage("")), "", "c", config={}, stage_only=True)
    assert "upload" in out["steps"] and "text_only" not in out["steps"]


def test_staging_reports_informational_caption_readback_and_publish_presence_without_clicking():
    page = FakePage("")
    out = sca.run_adapter("tiktok", FakeContext(page), "m.mp4", "c", config={}, stage_only=True)
    assert out["staged"] is True and not out["posted"]
    assert any(s.startswith("caption_readback_") for s in out["steps"])
    assert any(s.startswith("publish_control_") for s in out["steps"])
    assert not clicked(page, sca.SELECTORS["tiktok"].publish)


# ---------------------------------------------------------------- 3. contenteditable caption fallback

def test_caption_fill_failure_falls_back_to_insert_text_on_contenteditable():
    sel = sca.SELECTORS["facebook"]
    page = meta_page("facebook", fill_raises=True, contenteditable=True)
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "hello world", config={})
    assert out["staged"] is True and out["reason"] == "NOT_LIVE_CLI"
    assert ("fill", sel.caption, "hello world") in page.log
    assert ("insert_text", "hello world") in page.log
    assert "caption_insert_text" in out["steps"]
    fill_i = page.log.index(("fill", sel.caption, "hello world"))
    ins_i = page.log.index(("insert_text", "hello world"))
    assert ("click", sel.caption) in page.log[fill_i:ins_i]


def test_caption_fill_failure_on_non_contenteditable_is_an_error():
    sel = sca.SELECTORS["x"]
    page = FakePage("", caption_sel=sel.caption, fill_raises=True, contenteditable=False)
    out = sca.run_adapter("x", FakeContext(page), "m.mp4", "hi", config=LIVE_CFG, cli_live=True)
    assert out["staged"] is False and out["reason"].startswith("ERROR:RuntimeError")
    assert not any(e[0] == "insert_text" for e in page.log)
    assert not clicked(page, sel.publish) and page.closed


def test_caption_fill_success_does_not_type():
    page = meta_page("facebook")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config={})
    assert "caption" in out["steps"]
    assert not any(e[0] == "insert_text" for e in page.log)


# ---------------------------------------------------------------- 4. Facebook "Share to Facebook Story"

def story_clicks(page):
    return sum(1 for e in page.log if e[0] == "story_click")


def test_story_selector_matches_live_dom():
    assert sca.META_FACEBOOK_STORY_TOGGLE == (
        'input[type="checkbox"][role="switch"][aria-label="Share to Facebook Story"]')


def test_story_default_turns_off_checked_toggle_during_staging_and_before_publish():
    sel = sca.SELECTORS["facebook"]
    page = meta_page("facebook", after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert out["posted"] is True
    assert page.story["checked"] is False
    assert story_clicks(page) == 1  # turned off once; re-verify before Publish does not click again
    assert out["steps"].index("destination_facebook") < out["steps"].index("story_off") < out["steps"].index("upload")
    assert out["steps"].index("story_reverified") < out["steps"].index("publish_clicked")
    assert clicked(page, sel.publish)


def test_story_default_staging_only_also_turns_toggle_off():
    sel = sca.SELECTORS["facebook"]
    page = meta_page("facebook")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config={})
    assert out["staged"] is True and out["posted"] is False
    assert page.story["checked"] is False and "story_off" in out["steps"]
    assert "story_reverified" not in out["steps"]
    assert not clicked(page, sel.publish)


def test_story_already_unchecked_stays_unchecked_without_click():
    page = meta_page("facebook", story={"checked": False},
                     after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert out["posted"] is True
    assert page.story["checked"] is False and story_clicks(page) == 0


def test_story_state_read_from_is_checked_when_aria_checked_absent():
    page = meta_page("facebook", story={"aria": ""})
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config={})
    assert out["staged"] is True and page.story["checked"] is False and story_clicks(page) == 1


def test_story_override_true_per_call_keeps_story_enabled():
    page = meta_page("facebook", after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True,
                          share_to_facebook_story=True)
    assert out["posted"] is True
    assert page.story["checked"] is True and story_clicks(page) == 0
    assert "story_on" in out["steps"]


def test_story_override_true_in_config_keeps_story_enabled():
    page = meta_page("facebook")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config={"share_to_facebook_story": True})
    assert out["staged"] is True and page.story["checked"] is True and story_clicks(page) == 0


def test_story_override_true_turns_unchecked_toggle_on():
    page = meta_page("facebook", story={"checked": False})
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config={}, share_to_facebook_story=True)
    assert out["staged"] is True and page.story["checked"] is True and story_clicks(page) == 1


def test_story_call_override_false_beats_config_true():
    page = meta_page("facebook")
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c",
                          config={"share_to_facebook_story": True}, share_to_facebook_story=False)
    assert out["staged"] is True and page.story["checked"] is False


def test_story_override_true_accepts_absent_toggle():
    page = meta_page("facebook", story={"count": 0})
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config={}, share_to_facebook_story=True,
                           timeout_ms=0)
    assert out["staged"] is True and "story_toggle_absent" in out["steps"]


def _assert_story_failed(page, out, code):
    sel = sca.SELECTORS["facebook"]
    assert out["staged"] is False and out["posted"] is False
    assert out["reason"].startswith("STORY_TOGGLE_FAILED:"), out["reason"]
    assert code in out["reason"]
    assert not clicked(page, sel.publish)
    assert page.closed


def test_story_fail_closed_when_toggle_missing():
    page = meta_page("facebook", story={"count": 0})
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True, timeout_ms=0)
    _assert_story_failed(page, out, "STORY_TOGGLE_MISSING")
    assert not any(e[0] == "upload" for e in page.log)


def test_story_fail_closed_when_toggle_ambiguous():
    page = meta_page("facebook", story={"count": 2})
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    _assert_story_failed(page, out, "STORY_TOGGLE_AMBIGUOUS")
    assert story_clicks(page) == 0


@pytest.mark.parametrize("story", [{"unreadable": True}, {"aria": "mixed"}])
def test_story_fail_closed_when_toggle_unreadable(story):
    page = meta_page("facebook", story=story)
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    _assert_story_failed(page, out, "STORY_TOGGLE_UNREADABLE")
    assert story_clicks(page) == 0


def test_story_fail_closed_when_toggle_stays_checked_after_click():
    page = meta_page("facebook", story={"stuck": True})
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    _assert_story_failed(page, out, "STORY_TOGGLE_STILL_CHECKED")
    assert story_clicks(page) == 1 and page.story["checked"] is True


def test_story_fail_closed_when_override_true_but_toggle_will_not_turn_on():
    page = meta_page("facebook", story={"checked": False, "stuck": True})
    out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True,
                          share_to_facebook_story=True)
    _assert_story_failed(page, out, "STORY_TOGGLE_NOT_CHECKED")


def test_story_fail_closed_when_toggle_turned_back_on_before_publish():
    sel = sca.SELECTORS["facebook"]
    page = meta_page("facebook", after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    orig_fill = FakeLocator.fill

    def fill_and_reenable_story(self, text, timeout=None):
        orig_fill(self, text, timeout)
        if self.sel == sel.caption:
            page.story["checked"] = True
            page.story["stuck"] = True
    FakeLocator.fill = fill_and_reenable_story
    try:
        out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    finally:
        FakeLocator.fill = orig_fill
    _assert_story_failed(page, out, "STORY_TOGGLE_STILL_CHECKED")
    assert "story_off" in out["steps"] and "story_reverified" not in out["steps"]


def test_story_reenabled_before_publish_is_turned_off_again_then_published():
    page = meta_page("facebook", after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    sel = sca.SELECTORS["facebook"]
    orig_fill = FakeLocator.fill

    def fill_and_reenable_story(self, text, timeout=None):
        orig_fill(self, text, timeout)
        if self.sel == sel.caption:
            page.story["checked"] = True
    FakeLocator.fill = fill_and_reenable_story
    try:
        out = sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    finally:
        FakeLocator.fill = orig_fill
    assert out["posted"] is True and page.story["checked"] is False and story_clicks(page) == 2


@pytest.mark.parametrize("platform", ["instagram", "tiktok", "x"])
def test_story_toggle_untouched_on_non_facebook_platforms(platform):
    sel = sca.SELECTORS[platform]
    if platform == "instagram":
        page = meta_page("instagram", after_publish_url="https://business.facebook.com/latest/posts/published_posts")
    else:
        page = FakePage("", publish_sel=sel.publish,
                        after_publish_url="https://x.com/a/status/1" if platform == "x"
                        else "https://www.tiktok.com/tiktokstudio/content")
    out = sca.run_adapter(platform, FakeContext(page), "m.mp4", "c", config=LIVE_CFG, cli_live=True)
    assert out["posted"] is True
    assert story_clicks(page) == 0 and page.story["checked"] is True
    assert not any(s.startswith("story") for s in out["steps"])


def test_story_helper_direct_default_and_override():
    page = meta_page("facebook")
    assert sca.ensure_facebook_story_toggle(page) == "story_off"
    assert page.story["checked"] is False
    assert sca.ensure_facebook_story_toggle(page, share_to_story=True) == "story_on"
    assert page.story["checked"] is True
    with pytest.raises(sca.StoryToggleError):
        bad = meta_page("facebook", story={"count": 0})
        sca.ensure_facebook_story_toggle(bad, timeout_ms=0)


# ---------------------------------------------------------------- Story confirm dialog (live DOM 2026-12-13)

def test_story_off_confirms_the_dialog_for_this_post_only_then_verifies_off():
    page = meta_page("facebook", story={"needs_confirm": True})
    out = sca.run_adapter("facebook", FakeContext(page), "m.png", "c", config={}, stage_only=True)
    assert out["staged"] is True and "story_off" in out["steps"]
    assert ("story_confirm_click",) in page.log and page.story["checked"] is False and page.story["dialog"] is False


@pytest.mark.parametrize("choice", [
    {sca.META_STORY_CONFIRM_ONCE: False, sca.META_STORY_CONFIRM_ALWAYS: False},
    {sca.META_STORY_CONFIRM_ONCE: True, sca.META_STORY_CONFIRM_ALWAYS: True},
    {sca.META_STORY_CONFIRM_ONCE: False, sca.META_STORY_CONFIRM_ALWAYS: True},
])
def test_story_confirm_never_applied_when_always_or_wrong_choice_is_selected(choice):
    page = meta_page("facebook", story={"needs_confirm": True, "dialog_choice": choice})
    out = sca.run_adapter("facebook", FakeContext(page), "m.png", "c", config=LIVE_CFG, cli_live=True, timeout_ms=0)
    _assert_story_failed(page, out, "STORY_CONFIRM_WRONG_CHOICE")
    assert ("story_confirm_click",) not in page.log


@pytest.mark.parametrize("missing", [
    "story_radio:" + sca.META_STORY_CONFIRM_ONCE,
    "story_radio:" + sca.META_STORY_CONFIRM_ALWAYS,
    "story_confirm:" + sca.META_STORY_CONFIRM_BUTTON,
])
def test_story_confirm_fails_closed_when_the_dialog_layout_is_unexpected(missing):
    page = meta_page("facebook", story={"needs_confirm": True, "dialog_missing": {missing: 0}})
    out = sca.run_adapter("facebook", FakeContext(page), "m.png", "c", config=LIVE_CFG, cli_live=True, timeout_ms=0)
    _assert_story_failed(page, out, "STORY_CONFIRM_DIALOG_UNEXPECTED")
    assert ("story_confirm_click",) not in page.log


def test_story_confirm_selectors_never_target_the_always_radio_for_clicks():
    assert 'value="Once"' in sca.META_STORY_CONFIRM_ONCE and 'value="Always"' in sca.META_STORY_CONFIRM_ALWAYS
    assert sca.META_STORY_CONFIRM_BUTTON == 'div[role="button"]:has-text("Confirm")'
