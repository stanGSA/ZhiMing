"""Real browser interaction with loopback server and isolated fixtures."""

import json
from contextlib import closing

import pytest

from memory.accounts import AccountStore
from tests.web.test_billing_browser import make_billing_config
from tests.web.test_web_browser import chromium as chromium
from tests.web.test_web_browser import expect, serve
from tests.web.test_web_browser import site as site


def test_coins_no_double_throw_and_network_retry(site, chromium):
    base, _ = site
    with chromium.new_page(viewport={"width": 1280, "height": 860}) as page:
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(base + "/liuyao?provider=demo")
        toss = page.locator("#toss")
        toss.click()
        expect(page.locator("#yao-question")).to_be_focused()
        page.fill("#yao-question", "这次面试该准备什么？")
        toss.dblclick()
        expect(page.locator("#cast-count")).to_have_text("1 / 6")
        expect(page.locator("#figure-lines li").last).to_contain_text("初爻")
        expect(page.locator("#yao-question")).not_to_be_editable()
        for i in range(2, 7):
            toss.click()
            expect(page.locator("#cast-count")).to_have_text(f"{i} / 6")
        expect(toss).to_be_disabled()
        expect(page.locator("#hexagrams")).to_be_visible()
        old = page.inner_text("#hex-pair")
        before = board_rects(page)
        settled = page.locator("canvas").evaluate("c => c.toDataURL()")
        page.route("**/api/chat", lambda route: route.abort(), times=1)
        page.click("#interpret")
        expect(page.locator("#cast-error")).to_contain_text("六爻已保留")
        visible_in_viewport(page, "#interpret")
        visible_in_viewport(page, "#cast-error")
        assert board_rects(page) == pytest.approx(before, abs=0.5)
        assert page.locator("canvas").evaluate("c => c.toDataURL()") == settled
        with page.expect_request("**/api/chat") as req:
            page.click("#interpret")
        cast = json.loads(req.value.post_data)
        assert "birth" not in cast and len(cast["cast"]["values"]) == 6
        assert cast["cast"]["cast_at"]
        expect(page.locator("#reading")).to_be_visible()
        assert page.inner_text("#hex-pair") == old
        assert page.locator("#reading").bounding_box()["width"] > 450
        assert not errors


def test_mobile_edit_followup_journal_and_history(site, chromium):
    base, _ = site
    with chromium.new_page(
        viewport={"width": 375, "height": 812}, has_touch=True, reduced_motion="reduce"
    ) as page:
        page.goto(base + "/ask?provider=demo")
        expect(page.locator("#connection")).to_have_text("离线演示")
        page.locator('[data-art="liuyao"]').tap()
        expect(page.locator("#connection")).to_have_text("离线演示")
        page.fill("#yao-question", "这个月推进合作要注意什么？")
        page.tap('[data-mode="manual"]')
        before = board_rects(page)
        for i in range(6):
            page.tap(f'[data-index="{i}"][data-value="7"]')
        expect(page.locator("#moving")).to_contain_text("静卦")
        visible_in_viewport(page, "#edit-cast")
        assert_docked(page, before)
        page.tap("#edit-cast")
        expect(page.locator("#answers")).to_be_hidden()
        page.tap('[data-index="0"][data-value="9"]')
        page.fill("#cast-at", "2026-12-25T13:02")
        page.tap("#finish-edit")
        expect(page.locator("#moving")).to_contain_text("初爻")
        expect(page.locator("#calendar")).to_contain_text("2026-12-25 13:02")
        expect(page.locator("#hex-pair")).to_contain_text("天风姤")
        assert_docked(page, before)
        page.tap("#interpret")
        expect(page.locator("#journal")).to_be_visible()
        assert_docked(page, before)
        expect(page.locator("#cast-at")).to_be_disabled()
        assert page.locator("#reading").bounding_box()["width"] >= 320
        page.fill("#outcome", "约好了第一次交付。")
        page.tap("#save-outcome")
        expect(page.locator("#save-status")).to_contain_text("已随本卦保存")
        page.fill("#message", "动爻怎么理解？")
        with page.expect_request("**/api/chat") as req:
            page.tap("#send")
        sent = json.loads(req.value.post_data)
        assert sent["reading_id"] and "cast" not in sent and "birth" not in sent
        expect(page.locator(".reading-responses")).to_contain_text("动爻怎么理解")
        page.tap("#reset-cast")
        expect(page.locator("#toss")).to_be_enabled()
        page.tap("#open-history")
        page.select_option("#history-filter", "liuyao")
        page.locator(".history-item").first.tap()
        expect(page.locator("#outcome")).to_have_value("约好了第一次交付。")
        page.reload()
        expect(page.locator("#hex-pair")).to_contain_text("天风姤")
        expect(page.locator("#manual-panel")).to_be_visible()
        expect(page.locator("#figure-lines li.cast")).to_have_count(6)
        expect(page.locator(".reading-responses")).to_contain_text("动爻怎么理解")
        # After reopening history the browser must acknowledge the actual delivered text.
        page.fill("#message", "现在怎么开始？")
        with page.expect_request("**/api/chat/receipt") as receipt:
            page.tap("#send")
        assert receipt.value.post_data_json["result"] == "shown"
        page.tap("#more-facts summary")
        assert page.evaluate("document.documentElement.scrollWidth") == 375
        page.tap("#reset-cast")
        expect(page.locator("#yao-question")).to_be_editable()
        expect(page.locator("#yao-question")).to_have_value("")
        page.reload()
        expect(page.locator("#toss")).to_be_enabled()


def known_cast(page):
    # Deterministic coins only. Session and progress identifiers still use the browser RNG.
    page.add_init_script("""{
        const random = crypto.getRandomValues.bind(crypto);
        const draws = [0, 1, 3, 7, 2, 5];
        crypto.getRandomValues = bytes => {
            if (bytes.length !== 3) return random(bytes);
            if (!draws.length) throw Error("unexpected seventh draw");
            const bits = draws.shift();
            bytes.set([bits & 1, (bits >> 1) & 1, (bits >> 2) & 1]);
            return bytes;
        };
    }""")


def visible_in_viewport(page, selector):
    expect(page.locator(selector)).to_be_in_viewport(ratio=0.98, timeout=3000)


def board_rects(page):
    """Document coordinates stay fixed even when the viewport moves."""
    return page.evaluate("""() => {
        const parts = ['.yao-board', '#coin-panel', '.coins', '#manual-panel', '.figure',
                       ...Array.from({length: 6}, (_, i) => '#figure-lines li:nth-child(' + (i+1) + ')')];
        return parts.flatMap(s => {
            const r = document.querySelector(s).getBoundingClientRect();
            return [r.x, r.y + (r.height ? scrollY : 0), r.width, r.height];
        });
    }""")


def assert_docked(page, before):
    assert board_rects(page) == pytest.approx(before, abs=0.5)
    expect(page.locator("#figure-lines li.cast")).to_have_count(6)
    board = page.locator(".yao-board").bounding_box()
    chat = page.locator("#dialog").bounding_box()
    assert 0 <= chat["y"] - (board["y"] + board["height"]) <= 20
    assert (chat["x"], chat["width"]) == pytest.approx((board["x"], board["width"]))
    # Leave actual chart content above the chat, even on a 320x568 phone.
    visible_in_viewport(page, "#figure-lines li:last-child")
    visible_in_viewport(page, "#dialog")
    if page.viewport_size["width"] >= 901:
        canvas = page.locator("canvas").bounding_box()
        assert canvas["y"] + canvas["height"] >= 140


@pytest.mark.parametrize(
    "width,height", [(1280, 620), (1366, 768), (1600, 900), (390, 844), (320, 568)]
)
def test_continuous_cast_keeps_dialog_visible(site, chromium, width, height):
    base, _ = site
    with chromium.new_page(
        viewport={"width": width, "height": height}, has_touch=width < 600, reduced_motion="reduce"
    ) as page:
        known_cast(page)
        errors, chats, previews = [], [], []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on(
            "request",
            lambda r: chats.append(r.post_data_json) if r.url.endswith("/api/chat") else None,
        )
        page.on(
            "request",
            lambda r: previews.append(r.post_data_json) if r.url.endswith("/api/liuyao") else None,
        )
        page.goto(base + "/liuyao?provider=demo")
        expect(page.locator(".toss-controls button")).to_have_text(["掷一次", "连掷六次"])
        visible_in_viewport(page, ".toss-controls")
        visible_in_viewport(page, ".coins canvas")
        buttons = page.locator(".toss-controls").bounding_box()
        scene = page.locator(".coins canvas").bounding_box()
        assert buttons["y"] + buttons["height"] <= scene["y"]
        page.fill("#yao-question", "下个月打算办一场读书会，先准备什么？")
        before = board_rects(page)
        idle = page.locator("canvas").evaluate("c => c.toDataURL()")
        if width < 600:
            page.tap("#toss-all")
        else:
            page.click("#toss-all")
        expect(page.locator("#interpret")).to_be_visible(timeout=8000)
        assert len(previews) == 1 and previews[0]["values"] == [6, 7, 8, 9, 7, 8]
        assert not chats
        expect(page.locator("#faces")).to_contain_text("背 正 背 = 8 少阴")
        expect(page.locator("#cast-count")).to_have_text("6 / 6")
        expect(page.locator("#toss")).to_be_disabled()
        expect(page.locator("#toss-all")).to_be_disabled()
        assert page.evaluate("scrollY") > 0
        assert_docked(page, before)
        settled = page.locator("canvas").evaluate("c => c.toDataURL()")
        assert settled != idle
        for selector in ["#hex-pair", "#interpret", "#dialog-title"]:
            visible_in_viewport(page, selector)

        def check_wait(route):
            assert_docked(page, before)
            visible_in_viewport(page, "#message")
            visible_in_viewport(page, "#thinking .track-now")
            route.continue_()

        page.route("**/api/chat", check_wait)
        page.click("#interpret")
        expect(page.locator("#reading")).to_be_visible()
        assert_docked(page, before)
        assert page.locator("canvas").evaluate("c => c.toDataURL()") == settled
        scroll = page.evaluate("scrollY")
        for selector in ["#hex-pair", "#message", "#send", ".msg-assistant .msg-text"]:
            visible_in_viewport(page, selector)
        page.fill("#message", "人数不够该怎么办？")
        page.click("#send")
        expect(page.locator(".reading-responses")).to_be_attached()
        assert_docked(page, before)
        assert page.evaluate("scrollY") == scroll
        assert page.locator("canvas").evaluate("c => c.toDataURL()") == settled
        visible_in_viewport(page, "#message")
        visible_in_viewport(page, ".msg-assistant:last-child .msg-text")
        assert len(chats) == 2 and chats[0]["cast"] == previews[0]
        assert "cast" not in chats[1] and chats[1]["reading_id"]
        assert page.evaluate("document.documentElement.scrollWidth") == width
        assert not errors


def test_stop_after_current_resume_and_no_overlapping_rolls(site, chromium):
    base, _ = site
    with chromium.new_page(viewport={"width": 390, "height": 844}) as page:
        known_cast(page)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/liuyao?provider=demo")
        page.fill("#yao-question", "先筹备哪一步？")
        page.dblclick("#toss-all")
        expect(page.locator("#toss-all")).to_have_text("停止连掷")
        expect(page.locator("#toss")).to_be_disabled()
        expect(page.locator("#reset-cast")).to_be_disabled()
        expect(page.locator('[data-mode="manual"]')).to_be_disabled()
        page.click("#toss-all")
        expect(page.locator("#toss")).to_be_enabled()
        expect(page.locator("#cast-count")).to_have_text("1 / 6")
        expect(page.locator("#toss-step")).to_have_text("已掷 1 / 6")
        visible_in_viewport(page, ".toss-controls")
        visible_in_viewport(page, ".coins canvas")
        expect(page.locator("#faces")).to_contain_text("正 正 正 = 6 老阴")
        page.click("#toss")
        expect(page.locator("#toss-all")).to_be_disabled()
        expect(page.locator("#cast-count")).to_have_text("2 / 6")
        expect(page.locator("#faces")).to_contain_text("背 正 正 = 7 少阳")
        with page.expect_request("**/api/liuyao", timeout=12000) as preview:
            page.click("#toss-all")
        assert preview.value.post_data_json["values"] == [6, 7, 8, 9, 7, 8]
        expect(page.locator("#interpret")).to_be_enabled()
        expect(page.locator("#figure-lines li.cast")).to_have_count(6)
        page.click("#reset-cast")
        page.get_by_role("button", name="放弃", exact=True).click()
        expect(page.locator("#cast-count")).to_have_text("0 / 6")
        expect(page.locator(".toss-controls button")).to_have_text(["掷一次", "连掷六次"])
        assert not errors


def test_scroll_only_to_reveal_actions_and_leave_reader_in_control(site, chromium):
    base, _ = site
    with chromium.new_page(
        viewport={"width": 1280, "height": 620}, reduced_motion="no-preference"
    ) as page:
        page.goto(base + "/liuyao?provider=demo")
        page.fill("#yao-question", "这个月的读书会怎么筹备？")
        page.click('[data-mode="manual"]')
        for i in range(5):
            page.click(f'[data-index="{i}"][data-value="9"]')
        page.evaluate("""() => {
            window.positions = [];
            addEventListener("scroll", () => positions.push(scrollY));
        }""")
        page.click('[data-index="5"][data-value="9"]')
        visible_in_viewport(page, "#interpret")
        visible_in_viewport(page, "#figure-lines li:last-child")
        assert len(set(page.evaluate("positions"))) > 1

        def look_back(route):
            visible_in_viewport(page, "#message")
            # The input becomes visible just before the native smooth scroll finishes.
            page.locator("#dialog").evaluate("""dialog => {
                const gap = parseFloat(getComputedStyle(dialog).scrollMarginBottom);
                if (dialog.getBoundingClientRect().bottom > innerHeight - gap + 1)
                    return new Promise(resolve => addEventListener("scrollend", () => resolve(), {once: true}));
            }""")
            page.mouse.move(10, 10)
            page.mouse.wheel(0, -1000)
            expect(page.locator(".zm-header")).to_be_in_viewport(ratio=0.99)
            route.continue_()

        page.route("**/api/chat", look_back)
        page.click("#interpret")
        expect(page.locator("#reading")).to_be_visible()
        visible_in_viewport(page, "#yao-question + #original-question")
        assert page.evaluate("scrollY") == 0

    with chromium.new_page(
        viewport={"width": 1600, "height": 1300}, reduced_motion="reduce"
    ) as page:
        page.goto(base + "/liuyao?provider=demo")
        page.fill("#yao-question", "如何规划这个月的活动？")
        page.click("#toss-all")
        visible_in_viewport(page, "#interpret")
        assert page.evaluate("scrollY") == 0


def test_server_login_quota_and_return_to_cast(project, chromium):
    with (
        serve(project, afdian_config=make_billing_config()) as (base, runtimes),
        chromium.new_page(viewport={"width": 320, "height": 568}, reduced_motion="reduce") as page,
    ):
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(base + "/login")
        page.locator('.arts-bar a[href="/liuyao"]').click()
        expect(page.locator("#guest-billing-link")).to_have_attribute(
            "href", "/billing?from=%2Fliuyao"
        )
        expect(page.locator("#connection")).to_have_text("离线演示")
        expect(page.locator('#provider option[value="configured"]')).to_have_js_property(
            "disabled", True
        )
        page.click("#account-button")
        page.locator('#account-dialog a[href*="next="]').click()
        page.wait_for_url("**/login?tab=account&next=%2Fliuyao")
        page.click("#tab-register")
        page.fill("#account-name", "casting-reader@example.test")
        page.fill("#account-password", "StrongPass123")
        page.fill("#account-confirm", "StrongPass123")
        page.check("#accept-privacy")
        page.click("#account-submit")
        page.wait_for_url(base + "/liuyao")
        expect(page.locator("#connection")).to_have_text("真实模型")
        expect(page.locator("#account-quota")).to_contain_text("250,000")
        expect(page.locator("#account-sponsor-btn")).to_be_visible()
        visible_in_viewport(page, "canvas")
        assert page.evaluate("document.documentElement.scrollWidth") == 320
        page.set_viewport_size({"width": 1280, "height": 620})
        visible_in_viewport(page, "canvas")
        visible_in_viewport(page, "#account-sponsor-btn")
        page.set_viewport_size({"width": 320, "height": 568})
        page.click("#account-sponsor-btn")
        page.wait_for_url(base + "/billing?from=%2Fliuyao")
        page.click("#billing-back-btn")
        page.wait_for_url(base + "/liuyao")
        expect(page.locator("#toss")).to_be_enabled()
        uid = runtimes[-1].session.user_id
        with closing(AccountStore(project / "data/app.db")) as store:
            remaining = store.quota(uid)["remaining"]
            call_id, _ = store.reserve_tokens(uid, remaining, 0)
            store.settle_tokens(call_id, remaining, 0)
        page.fill("#yao-question", "如何准备下周的分享？")
        page.click("#toss-all")
        expect(page.locator("#interpret")).to_be_visible(timeout=10000)
        before = page.inner_text("#hex-pair")
        assert before
        page.click("#interpret")
        expect(page.locator("#cast-error")).to_contain_text("六爻已保留")
        expect(page.locator("#account-quota")).to_contain_text("剩余 0")
        expect(page.locator("#interpret")).to_be_enabled()
        page.get_by_role("button", name="切换离线演示", exact=True).click()
        expect(page.locator("#connection")).to_have_text("离线演示")
        assert page.inner_text("#hex-pair") == before
        with page.expect_request("**/api/chat/receipt") as receipt:
            page.click("#interpret")
        assert receipt.value.post_data_json["result"] == "shown"
        expect(page.locator("#journal")).to_be_visible()
        assert not errors
