"""An old tab must never apply an account action to a newly signed-in user."""

import json
from contextlib import closing
from urllib.parse import urlsplit

import pytest

from memory.store import Store
from tests.test_memory_storage import add_fact, add_reading
from tests.web.test_web_browser import chromium as chromium
from tests.web.test_web_browser import expect, register_from_entrance
from tests.web.test_web_browser import site as site

FIRST = "first@example.org"
SECOND = "second@example.org"
CONFIRM = "#confirm-dialog button[value=confirm]"


def sign_in_with_records(page, site, project, email, marker):
    base, runtimes = site
    register_from_entrance(page, base, email)
    user = runtimes[-1].session.user_id
    # No writer in phase one. The browser and this independent connection share
    # only the temporary database created by the project fixture.
    with closing(Store(project / "data/app.db")) as store:
        add_fact(store, user, marker)
        add_reading(store, user, f"reading-{marker}")
    page.reload()
    expect(page.locator("#account-button")).to_have_text(email)
    page.click("#account-button")
    page.click("#account-memory summary")
    controls = page.locator("#account-memory")
    controls.get_by_role("button", name="同意并开启").click()
    expect(controls).to_contain_text("长期记忆已开启")
    expect(controls).to_contain_text(f"value-{marker}")
    page.keyboard.press("Escape")


def switch_in_another_tab(page, site, project):
    base, _ = site
    other = page.context.new_page()
    other.goto(f"{base}/tarot")
    expect(other.locator("#account-button")).to_have_text(FIRST)
    other.click("#account-button")
    other.get_by_role("button", name="退出登录").click()
    other.wait_for_url(f"{base}/login")
    sign_in_with_records(other, site, project, SECOND, "second")
    return other


@pytest.mark.parametrize(
    ("opening", "control", "method", "path"),
    [
        (["#forget"], CONFIRM, "DELETE", "/api/session"),
        (
            [
                "#account-button",
                "#account-memory summary",
                '#account-memory button:has-text("关闭并清空")',
            ],
            CONFIRM,
            "PUT",
            "/api/memory/settings",
        ),
        (["#account-button"], "#account-dialog a[download]", "GET", "/api/export"),
        (["#open-history"], "#history-export", "GET", "/api/export"),
        (["#open-history", "#history-clear"], CONFIRM, "DELETE", "/api/readings"),
    ],
    ids=["forget", "clear-memory", "account-export", "drawer-export", "clear-readings"],
)
def test_pending_action_cannot_follow_cookie_to_another_account(
    site, chromium, project, opening, control, method, path
):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        first = context.new_page()
        sign_in_with_records(first, site, project, FIRST, "first")
        for selector in opening:
            first.click(selector)
        action = first.locator(control)
        expect(action).to_be_visible()
        expect(action).to_be_enabled()
        downloads = []
        first.on("download", lambda download: downloads.append(download))
        second = switch_in_another_tab(first, site, project)
        # Exercise the pending click before the focus refresh can replace the old UI.
        # A browser that has already dismissed it has also prevented the action.
        if action.is_visible() and action.is_enabled():
            with first.expect_response(
                lambda r: r.request.method == method and urlsplit(r.url).path == path
            ) as result:
                action.click()
            assert result.value.status == 409
            feedback = first.locator(
                "#toast:visible, #account-memory [role=status]:visible"
            ).filter(has_text="切换")
            expect(feedback.first).to_be_visible()
        assert not downloads
        memory = second.request.get(f"{base}/api/memory").json()
        assert memory["settings"]["enabled"]
        assert [f["fact_id"] for f in memory["facts"]] == ["second"]
        current = second.request.get(f"{base}/api/session?system=tarot").json()
        assert current["account"]["email"] == SECOND
        assert [r["reading_id"] for r in current["history"]] == ["reading-second"]


def test_focus_discards_old_account_dialog_even_if_new_revision_is_lower(site, chromium, project):
    with chromium.new_context(reduced_motion="reduce") as context:
        first = context.new_page()
        sign_in_with_records(first, site, project, FIRST, "first")
        with first.expect_response(lambda r: r.url.endswith("/api/new")) as result:
            first.click("#new-chat")
        assert result.value.json()["session_revision"] > 0
        first.click("#account-button")
        first.click("#account-memory summary")
        expect(first.locator("#account-memory")).to_contain_text("value-first")
        switch_in_another_tab(first, site, project)
        first.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(first.locator("#account-button")).to_have_text(SECOND)
        expect(first.locator("#account-dialog")).to_be_hidden()
        first.click("#account-button")
        first.click("#account-memory summary")
        expect(first.locator("#account-memory")).to_contain_text("value-second")
        expect(first.locator("#account-memory")).not_to_contain_text("value-first")


def test_current_account_can_export_from_drawer_and_forget(site, chromium, project):
    base, _ = site
    page = chromium.new_page(reduced_motion="reduce")
    sign_in_with_records(page, site, project, FIRST, "first")
    page.click("#open-history")
    with page.expect_download() as download:
        page.click("#history-export")
    exported = json.loads(download.value.path().read_text(encoding="utf-8"))
    assert exported["account"]["email"] == FIRST
    assert exported["memory"]["facts"][0]["fact_id"] == "first"
    page.keyboard.press("Escape")
    page.click("#forget")
    with page.expect_response(
        lambda r: r.request.method == "DELETE" and urlsplit(r.url).path == "/api/session"
    ) as result:
        page.click(CONFIRM)
    assert result.value.status == 200
    assert result.value.json()["history"] == []
    memory = page.request.get(f"{base}/api/memory").json()
    assert not memory["settings"]["enabled"]
    assert memory["facts"] == []
    page.close()
