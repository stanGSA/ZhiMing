"""Two real website sessions, the management console and a temporary SQLite database."""

import time
from contextlib import closing

from memory.accounts import AccountStore
from tests.web.test_web_browser import chromium as chromium
from tests.web.test_web_browser import expect, serve
from web import COOKIE


def test_admin_to_user_delivery_and_recall(project, chromium):
    with closing(AccountStore(project / "data/app.db")) as store:

        def account(email):
            uid = store.create(email, "unused")["user_id"]
            return uid, store.open_session(uid, time.time(), time.time() + 3600)

        admin_id, admin_cookie = account("sender@example.test")
        _, reader_cookie = account("reader@example.test")
        _, member_cookie = account("member@example.test")

    with serve(project, admin_ids=[admin_id]) as (base, _):
        errors = []

        def visit(cookie, path, width, height):
            p = chromium.new_page(
                viewport={"width": width, "height": height}, reduced_motion="reduce"
            )
            p.on("pageerror", lambda exc: errors.append(str(exc)))
            if cookie:
                p.context.add_cookies([{"url": base, "name": COOKIE, "value": cookie}])
            if cookie == reader_cookie:
                p.clock.install()
            p.goto(base + path)
            return p

        with (
            visit(None, "/ask", 375, 790) as guest,
            visit(admin_cookie, "/admin#notifications", 1280, 860) as admin,
            visit(reader_cookie, "/liuyao", 320, 568) as reader,
        ):
            expect(guest.locator("#connection")).to_have_text("离线演示")
            expect(guest.locator("#open-inbox")).to_be_hidden()
            expect(admin.locator("#mail-count")).to_contain_text("3 个账号")
            expect(reader.locator("#open-inbox")).to_be_visible()
            reader.fill("#yao-question", "保留尚未发送的问题")
            reader.click("#open-inbox")
            expect(reader.locator(".inbox-panel")).to_contain_text("暂无站内通知")
            reader.keyboard.press("Escape")
            assert reader.evaluate("document.documentElement.scrollWidth <= innerWidth")
            admin.get_by_role("button", name="功能上线").click()
            admin.click("#mail-preview")
            expect(admin.locator("#mail-reach")).to_contain_text("全部注册账号 · 共 3")
            admin.click("#mail-back")
            admin.get_by_role("button", name="停机维护").click()
            expect(admin.locator("#mail-kind")).to_have_value("系统公告")
            admin.get_by_role("button", name="功能上线").click()
            admin.click("#mail-preview")
            with admin.expect_response("**/api/admin/overview"):
                admin.click("#refresh")
            expect(admin.locator("#mail-subject")).to_have_text("六爻问事上线了")
            admin.click("#mail-send")
            expect(admin.locator("#mail-status")).to_contain_text("已发送至 3")
            expect(admin.locator("#mail-list")).to_contain_text("已读 0 / 3")

            admin.set_viewport_size({"width": 375, "height": 812})
            admin.click("#mail-history")
            admin.get_by_role("button", name="个人通知").click()
            expect(admin.locator('#mail-fields input[value="all"]')).to_be_disabled()
            for query in ["reader", "member"]:
                admin.fill("#mail-query", query)
                with admin.expect_response("**/api/admin/accounts?q=" + query + "&*"):
                    admin.click("#mail-search")
                admin.locator("#mail-results label").filter(
                    has_text=query + "@example.test"
                ).click()
            expect(admin.locator("#mail-count")).to_have_text("已选 2 个账号")
            text = "第一行\n<img src=x onerror=alert(1)>"
            admin.fill("#mail-body", text)
            with admin.expect_response("**/api/admin/overview"):
                admin.click("#refresh")
            expect(admin.locator("#mail-body")).to_have_value(text)
            admin.click("#mail-preview")
            expect(admin.locator("#mail-reach")).to_contain_text("指定账号 · 共 2")
            expect(admin.locator("#mail-content")).to_have_text(text)
            assert not admin.locator("#mail-content img").count()
            assert admin.evaluate("document.documentElement.scrollWidth <= innerWidth")
            admin.click("#mail-send")
            expect(admin.locator(".mail-record")).to_have_count(2)
            assert admin.evaluate("document.documentElement.scrollWidth <= innerWidth")

            # Exercise the visible-page timer without waiting 30 real seconds.
            reader.clock.fast_forward(31000)
            expect(reader.locator(".inbox-count")).to_have_text("2")
            reader.click("#open-inbox")
            expect(reader.locator(".inbox-row")).to_have_count(2)
            expect(reader.locator(".inbox-count")).to_have_text("2")
            expect(reader.locator(".inbox-unread")).to_have_count(2)
            reader.locator(".inbox-row").first.click()
            expect(reader.locator(".inbox-body")).to_have_text(text)
            assert not reader.locator(".inbox-body img").count()
            expect(reader.locator(".inbox-panel a")).to_have_attribute("href", "/quota-request")
            expect(reader.locator(".inbox-count")).to_have_text("1")
            reader.get_by_text("← 返回列表").click()
            expect(reader.locator(".inbox-unread")).to_have_count(1)
            reader.get_by_text("全部标为已读").click()
            expect(reader.locator(".inbox-count")).to_be_hidden()
            expect(reader.locator(".inbox-unread")).to_have_count(0)
            reader.locator(".inbox-row").first.click()
            expect(reader.locator(".inbox-body")).to_be_visible()
            admin.click("#refresh")
            expect(admin.locator(".mail-record").first).to_contain_text("已读 1 / 2")
            admin.once("dialog", lambda dialog: dialog.dismiss())
            admin.locator(".mail-record button").first.click()
            expect(admin.locator(".mail-record").first).to_contain_text("已发送")
            admin.once("dialog", lambda dialog: dialog.accept())
            admin.locator(".mail-record button").first.click()
            expect(admin.locator(".mail-record").first).to_contain_text("已撤回")
            expect(admin.locator(".mail-record").first).to_contain_text("已读 1 / 2")
            reader.clock.fast_forward(31000)
            expect(reader.locator(".inbox-body")).to_have_count(0)
            expect(reader.locator(".inbox-row")).to_have_count(1)
            reader.click(".inbox-close")
            expect(reader.locator("#yao-question")).to_have_value("保留尚未发送的问题")
            reader.goto(base + "/ask")
            reader.click("#open-inbox")
            expect(reader.locator(".inbox-row")).to_have_count(1)
            expect(reader.locator(".inbox-unread")).to_have_count(0)
            reader.click(".inbox-row")
            with reader.context.expect_page() as link:
                reader.click(".inbox-panel a")
            with link.value as destination:
                destination.wait_for_url(base + "/liuyao")
                expect(destination.locator("#open-inbox")).to_be_visible()
            expect(reader.locator(".inbox-body")).to_be_visible()

            # A different login cookie cannot read through an old tab, even without a storage event.
            reader.context.add_cookies([{"url": base, "name": COOKIE, "value": member_cookie}])
            reader.clock.fast_forward(31000)
            expect(reader.locator(".inbox-panel")).to_be_hidden()
            expect(reader.locator(".inbox-body")).to_have_count(0)
            reader.reload()
            expect(reader.locator(".inbox-count")).to_have_text("1")
            reader.route("**/api/inbox?*", lambda route: route.fulfill(status=503), times=1)
            reader.click("#open-inbox")
            reader.get_by_role("button", name="重新加载").click()
            expect(reader.locator(".inbox-unread")).to_have_count(1)
            expect(reader.locator(".inbox-row")).to_have_count(1)
            assert not errors
