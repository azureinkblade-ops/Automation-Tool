from tools import platform_sign_in_check as check


def test_redacted_url_drops_query_fragment_and_userinfo():
    assert check.redacted_url("https://www.patreon.com/login?ru=https://www.patreon.com/posts#x") == "https://www.patreon.com/login"
    assert check.redacted_url("https://user:pass@www.royalroad.com/account/login?ReturnUrl=%2Fauthor-dashboard") == "https://www.royalroad.com/account/login"
    assert check.redacted_url("https://www.royalroad.com/author-dashboard") == "https://www.royalroad.com/author-dashboard"


def test_patreon_signed_in_vs_login_redirect():
    assert check.classify_patreon_signed_in("https://www.patreon.com/posts")
    assert check.classify_patreon_signed_in("https://www.patreon.com/home")
    assert not check.classify_patreon_signed_in("https://www.patreon.com/login")
    assert not check.classify_patreon_signed_in("https://www.patreon.com/login?ru=/posts")
    assert not check.classify_patreon_signed_in("https://login.patreon.com/?redirect=https://www.patreon.com/posts")
    assert not check.classify_patreon_signed_in("https://www.patreon.com/auth/login")


def test_royal_road_signed_in_vs_login_redirect():
    assert check.classify_royal_road_signed_in("https://www.royalroad.com/author-dashboard")
    assert check.classify_royal_road_signed_in("https://www.royalroad.com/author-dashboard/notifications")
    assert not check.classify_royal_road_signed_in("https://www.royalroad.com/account/login")
    assert not check.classify_royal_road_signed_in("https://www.royalroad.com/account/login?ReturnUrl=/author-dashboard")
    assert not check.classify_royal_road_signed_in("https://www.royalroad.com/login")


def test_run_reports_signed_out_without_touching_chrome():
    def fake_check(target):
        url = "https://www.patreon.com/login" if target["id"] == "patreon" else "https://www.royalroad.com/author-dashboard"
        return {
            "id": target["id"],
            "label": target["label"],
            "signedIn": check.classify_signed_in(target["id"], url),
            "url": check.redacted_url(url),
        }

    result = check.run_sign_in_check(available_fn=lambda: True, check_one_fn=fake_check)
    assert result["ok"] is True and result["bridgeReady"] is True
    assert result["signedIn"] is False
    assert result["targets"][0]["signedIn"] is False and result["targets"][0]["url"] == "https://www.patreon.com/login"
    assert result["targets"][1]["signedIn"] is True
    assert "David has to sign in himself" in result["message"]
    assert "Patreon" in result["message"]


def test_run_reports_both_signed_in():
    def fake_check(target):
        url = target["url"]
        return {
            "id": target["id"],
            "label": target["label"],
            "signedIn": True,
            "url": check.redacted_url(url),
        }

    result = check.run_sign_in_check(available_fn=lambda: True, check_one_fn=fake_check)
    assert result["signedIn"] is True and "David has to sign in" not in result["message"]


def test_bridge_down_does_not_open_tabs():
    called = {"n": 0}

    def fake_check(_target):
        called["n"] += 1
        raise AssertionError("must not open a tab when the bridge is down")

    result = check.run_sign_in_check(available_fn=lambda: False, check_one_fn=fake_check)
    assert result["bridgeReady"] is False and result["signedIn"] is False and called["n"] == 0
    assert "David has to start the helper and sign in himself" in result["message"]


def test_check_one_closes_tab_after_classifying():
    closed = []

    def open_tab(_base, url):
        return {"id": "tab-1", "url": url}

    def wait(_base, tab_id):
        assert tab_id == "tab-1"
        return "https://www.patreon.com/login?ru=/posts"

    result = check.check_one(
        check.TARGETS[0],
        open_tab_fn=open_tab,
        wait_fn=wait,
        close_tab_fn=lambda _base, tab_id: closed.append(tab_id),
    )
    assert result["signedIn"] is False and result["url"] == "https://www.patreon.com/login"
    assert closed == ["tab-1"]
