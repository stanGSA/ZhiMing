"""An old tab must never apply an account action to a newly signed-in user."""

import json
from urllib.parse import urlsplit

import pytest

from tests.web.test_web_browser import answered, draw, expect, register_from_entrance
from tests.web.test_web_browser import chromium as chromium
from tests.web.test_web_browser import site as site

FIRST = "first@example.org"
SECOND = "second@example.org"
CONFIRM = "#confirm-dialog button[value=confirm]"


def sign_in_with_records(page, site, email, marker):
    base, _ = site
    register_from_entrance(page, base, email)
    answered(page, lambda: draw(page, marker, 1, 2, 3))
    history = page.request.get(f"{base}/api/session?system=tarot").json()["history"]
    assert len(history) == 1
    return history[0]["reading_id"]


def switch_in_another_tab(page, site):
    base, _ = site
    other = page.context.new_page()
    other.goto(f"{base}/tarot")
    expect(other.locator("#account-button")).to_have_text(FIRST)
    other.click("#account-button")
    other.get_by_role("button", name="退出登录").click()
    other.wait_for_url(f"{base}/login")
    reading_id = sign_in_with_records(other, site, SECOND, "下个月的工作重心")
    return other, reading_id


@pytest.mark.parametrize(
    ("opening", "control", "method", "path"),
    [
        (["#forget"], CONFIRM, "DELETE", "/api/session"),
        (["#account-button"], "#account-dialog a[download]", "GET", "/api/export"),
        (["#open-history"], "#history-export", "GET", "/api/export"),
        (["#open-history", "#history-clear"], CONFIRM, "DELETE", "/api/readings"),
    ],
    ids=["forget", "account-export", "drawer-export", "clear-readings"],
)
def test_pending_action_cannot_follow_cookie_to_another_account(
    site, chromium, opening, control, method, path
):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        first = context.new_page()
        sign_in_with_records(first, site, FIRST, "这周的学习计划")
        for selector in opening:
            first.click(selector)
        action = first.locator(control)
        expect(action).to_be_visible()
        expect(action).to_be_enabled()
        downloads = []
        first.on("download", lambda download: downloads.append(download))
        second, reading_id = switch_in_another_tab(first, site)
        # Exercise the pending click before the focus refresh can replace the old UI.
        # A browser that has already dismissed it has also prevented the action.
        if action.is_visible() and action.is_enabled():
            with first.expect_response(
                lambda r: r.request.method == method and urlsplit(r.url).path == path
            ) as result:
                action.click()
            assert result.value.status == 409
            expect(first.locator("#toast")).to_contain_text("切换")
        assert not downloads
        current = second.request.get(f"{base}/api/session?system=tarot").json()
        assert current["account"]["email"] == SECOND
        assert [r["reading_id"] for r in current["history"]] == [reading_id]


def test_focus_discards_old_account_dialog_even_if_new_revision_is_lower(site, chromium):
    with chromium.new_context(reduced_motion="reduce") as context:
        first = context.new_page()
        sign_in_with_records(first, site, FIRST, "这周的学习计划")
        with first.expect_response(lambda r: r.url.endswith("/api/new")) as result:
            first.click("#new-chat")
        assert result.value.json()["session_revision"] > 0
        first.click("#account-button")
        expect(first.locator("#account-dialog")).to_contain_text(FIRST)
        switch_in_another_tab(first, site)
        first.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(first.locator("#account-button")).to_have_text(SECOND)
        expect(first.locator("#account-dialog")).to_be_hidden()
        first.click("#account-button")
        expect(first.locator("#account-dialog")).to_contain_text(SECOND)
        expect(first.locator("#account-dialog")).not_to_contain_text(FIRST)


def test_current_account_can_export_from_drawer_and_forget(site, chromium):
    base, _ = site
    page = chromium.new_page(reduced_motion="reduce")
    sign_in_with_records(page, site, FIRST, "这周的学习计划")
    page.click("#open-history")
    with page.expect_download() as download:
        page.click("#history-export")
    exported = json.loads(download.value.path().read_text(encoding="utf-8"))
    assert exported["account"]["email"] == FIRST
    page.keyboard.press("Escape")
    page.click("#forget")
    with page.expect_response(
        lambda r: r.request.method == "DELETE" and urlsplit(r.url).path == "/api/session"
    ) as result:
        page.click(CONFIRM)
    assert result.value.status == 200
    assert result.value.json()["history"] == []
    page.close()
