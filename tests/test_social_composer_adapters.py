from __future__ import annotations

from tools import social_composer_adapters as sca


class FakeLocator:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel
        self.first = self

    def click(self, timeout=None):
        self.page.log.append(("click", self.sel))
        if self.sel in self.page.fail_on:
            raise TimeoutError("selector not found: " + self.sel)
        if self.sel == self.page.publish_sel and self.page.after_publish_url:
            self.page.url = self.page.after_publish_url

    def fill(self, text, timeout=None):
        self.page.log.append(("fill", self.sel, text))

    def set_input_files(self, path, timeout=None):
        self.page.log.append(("upload", self.sel, path))
        if self.sel in self.page.fail_on:
            raise TimeoutError("no file input")


class FakePage:
    def __init__(self, landing_url, publish_sel="", after_publish_url="", fail_on=()):
        self.url = ""
        self.landing_url = landing_url
        self.publish_sel = publish_sel
        self.after_publish_url = after_publish_url
        self.fail_on = set(fail_on)
        self.log = []
        self.closed = False

    def goto(self, url, **kw):
        self.log.append(("goto", url))
        self.url = self.landing_url or url

    def locator(self, sel):
        return FakeLocator(self, sel)

    def wait_for_url(self, pred, timeout=None):
        if not pred(self.url):
            raise TimeoutError("no post url")

    def close(self):
        self.closed = True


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


def test_gates_require_cli_config_verified_and_x_flag():
    assert sca.live_allowed("tiktok", LIVE_CFG, False) == (False, "NOT_LIVE_CLI")
    assert sca.live_allowed("tiktok", {**LIVE_CFG, "live_enabled": False}, True) == (False, "LIVE_DISABLED_IN_CONFIG")
    assert sca.live_allowed("tiktok", {**LIVE_CFG, "verified_adapters": ["x"]}, True) == (False, "ADAPTER_NOT_VERIFIED")
    assert sca.live_allowed("x", {**LIVE_CFG, "auto_post_x": False}, True) == (False, "AUTO_POST_X_OFF")
    assert sca.live_allowed("tiktok", LIVE_CFG, True) == (True, "")


def test_default_config_never_clicks_publish():
    for platform in ("tiktok", "facebook", "instagram", "x"):
        sel = sca.SELECTORS[platform]
        page = FakePage("", publish_sel=sel.publish)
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
    page = FakePage("", publish_sel=sel.publish)
    sca.run_adapter("facebook", FakeContext(page), "m.mp4", "c", config={})
    kinds = [e[0] + ":" + e[1] for e in page.log if e[0] in ("click", "upload")]
    assert kinds.index("click:" + sel.add_media) < kinds.index("upload:" + sel.file_input)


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
