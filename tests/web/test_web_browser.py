"""真实浏览器回归：塔罗对话、会话轮询、排盘滚动与折叠表单校验。

需要 Playwright 与 Chromium；未安装浏览器时跳过（CI 只在 Ubuntu 上安装）。"""

import json
import socket
import threading
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
uvicorn = pytest.importorskip("uvicorn")

from app import create_runtime  # noqa: E402
from harness.models import ModelResponse, ToolCall  # noqa: E402
from memory.accounts import AccountStore  # noqa: E402
from tests.conftest import ScriptedModel  # noqa: E402
from web import COOKIE, create_web_app  # noqa: E402


@pytest.fixture
def site(project):
    with serve(project) as running:
        yield running


@contextmanager
def serve(project, **options):
    runtimes = []

    def factory(**kwargs):
        runtime = create_runtime(**kwargs, seed=42)
        runtimes.append(runtime)
        return runtime

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_web_app(root=project, runtime_factory=factory, **options),
            host="127.0.0.1",
            port=port,
            log_level="warning",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            pytest.fail("网页服务未能启动")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}", runtimes
    finally:
        server.should_exit = True
        thread.join(10)


@pytest.fixture
def chromium():
    with sync_api.sync_playwright() as playwright:
        try:
            chromium = playwright.chromium.launch()
        except sync_api.Error as error:
            pytest.skip(f"Chromium 不可用：{error}")
        yield chromium
        chromium.close()


def test_admin_live_replies(project, chromium, tmp_path):
    with closing(AccountStore(project / "data/app.db")) as store:
        uid = store.create("ops@example.com", "unused")["user_id"]
        token = store.open_session(uid, time.time(), time.time() + 3600)
    with serve(project, admin_ids=[uid]) as (base, _):
        admin = chromium.new_page(viewport={"width": 1280, "height": 900}, color_scheme="dark")
        admin.context.add_cookies([{"url": base, "name": COOKIE, "value": token}])
        errors = []
        admin.on("pageerror", lambda err: errors.append(str(err)))
        admin.route("**/api/admin/replies/stream", lambda route: route.abort(), times=1)
        admin.goto(f"{base}/admin#replies")
        expect(admin.locator("#reply-connection")).to_contain_text("重连中 · 已刷新")
        expect(admin.locator("#reply-connection")).to_contain_text("实时连接", timeout=8000)
        rows = admin.locator("#reply-rows")
        guest, _ = open_tarot(chromium, base)
        try:
            with guest.expect_response("**/api/chat/receipt") as receipt:
                answered(guest, lambda: draw(guest, "我的私密问题", 4, 34, 62))
            assert receipt.value.ok
            expect(rows).to_contain_text("回复成功")
            expect(rows).not_to_contain_text("我的私密问题")
            # Simulate a page that lost its receipt. The reply still renders,
            # and the dashboard must not assume that it reached the browser.
            guest.route("**/api/chat/receipt", lambda route: route.abort())
            answered(guest, lambda: reply(guest, "请继续解释第一张牌"))
            expect(rows).to_contain_text("待确认")
            expect(guest.locator(".msg-assistant.msg-error")).to_have_count(0)
            guest.unroute("**/api/chat/receipt")
            guest.goto(f"{base}/dream?provider=demo")
            expect(guest.locator("#connection")).to_have_text("离线演示")
            guest.fill("#message", "梦到在山上看日出")
            answered(guest, lambda: guest.click("#send"))
            expect(rows).to_contain_text("回复失败")
            expect(rows).to_contain_text("错误提示已显示")
            expect(rows.locator("tr")).to_have_count(3)
            admin.locator("#replies").screenshot(path=tmp_path / "live-replies-desktop.png")
            admin.set_viewport_size({"width": 375, "height": 850})
            assert admin.evaluate("document.documentElement.scrollWidth <= innerWidth")
            admin.locator("#replies").screenshot(path=tmp_path / "live-replies-mobile.png")
            admin.locator("#reply-filters [data-status=failed]").click()
            expect(rows.locator("tr")).to_have_count(1)
            expect(rows).to_contain_text("离线演示不支持")
            admin.locator("#reply-query").fill("does-not-exist")
            expect(rows).to_contain_text("没有符合筛选条件")
            admin.locator("#reply-query").fill("")
            admin.locator("#reply-mode").select_option("真实模型")
            expect(rows).to_contain_text("没有符合筛选条件")
            with closing(AccountStore(project / "data/app.db")) as store:
                store.revoke(token)
            guest.request.post(
                f"{base}/api/chat",
                data={"message": "hi", "system": "dream"},
                headers={"X-Zhiming-Client": "web"},
            )
            admin.wait_for_url("**/login?next=/admin", timeout=5000)
            assert not errors
        finally:
            guest.close()
            admin.close()


def test_admin_session_capacity(project, chromium, monkeypatch):
    import web

    now = time.monotonic()
    monkeypatch.setattr(web, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))
    with closing(AccountStore(project / "data/app.db")) as store:
        uid = store.create("admin@example.com", "unused")["user_id"]
        token = store.open_session(uid, time.time(), time.time() + 3600)
    with serve(project, admin_ids=[uid]) as (base, _):
        page = chromium.new_page(viewport={"width": 375, "height": 850}, color_scheme="dark")
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        guest = chromium.new_context()
        assert guest.request.get(f"{base}/api/session").ok
        page.context.add_cookies([{"url": base, "name": COOKIE, "value": token}])
        page.goto(f"{base}/admin#capacity")
        expect(page.locator("#pool-guest")).to_contain_text("1 / 24")
        expect(page.locator("#reclaim-guest")).to_be_disabled()
        page.locator(".adm-policy summary").click()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        limit = page.locator("[name=guest_limit]")
        limit.fill("25")
        expect(page.locator("#pool-save")).to_be_disabled()
        limit.fill("18")
        with page.expect_response("**/api/admin/overview"):
            page.locator("#refresh").click()
        expect(limit).to_have_value("18")
        page.locator("[name=guest_pressure_idle_minutes]").fill("16")
        page.locator("#pool-save").click()
        expect(page.locator("#pool-error")).to_be_visible()
        page.locator("[name=guest_pressure_idle_minutes]").fill("2")
        page.once("dialog", lambda dialog: dialog.dismiss())
        page.locator("#pool-save").click()
        expect(page.locator("#pool-guest")).to_contain_text("1 / 24")
        page.on("dialog", lambda dialog: dialog.accept())
        page.locator("#pool-save").click()
        expect(page.locator("#pool-guest")).to_contain_text("1 / 18")
        now += 120
        page.locator("#refresh").click()
        page.locator("#reclaim-guest").click()
        expect(page.locator("#pool-result")).to_contain_text("已回收 1 个访客会话")
        expect(page.locator("#pool-guest")).to_contain_text("0 / 18")
        limit.fill("19")
        saved = page.request.post(
            f"{base}/api/admin/session-pools/reset",
            data={"revision": 1},
            headers={"X-Zhiming-Client": "web"},
        )
        assert saved.ok
        page.locator("#refresh").click()
        expect(page.locator("#pool-budget")).to_contain_text("策略已更新")
        expect(limit).to_have_value("19")
        expect(page.locator("#pool-save")).to_be_disabled()
        page.locator("#pool-discard").click()
        expect(limit).to_have_value("24")
        limit.fill("20")
        page.locator("#pool-save").click()
        expect(page.locator("#pool-guest")).to_contain_text("0 / 20")
        page.locator("#pool-reset").click()
        expect(limit).to_have_value("24")
        expect(page.locator("#audit-rows")).to_contain_text("会话上限 20 → 24")
        assert not errors
        guest.close()
        page.close()


def open_tarot(chromium, base, reduced_motion=True):
    page = chromium.new_page(
        viewport={"width": 1280, "height": 900},
        reduced_motion="reduce" if reduced_motion else "no-preference",
    )
    chats = []
    page.on(
        "request",
        lambda r: chats.append(json.loads(r.post_data)) if r.url.endswith("/api/chat") else None,
    )
    page.goto(f"{base}/tarot")
    expect(page.locator("#tarot-begin")).to_be_enabled()
    return page, chats


def pick(page, *positions):
    # The fan overlaps; click the buttons directly, as a tap on each would.
    page.evaluate(
        "positions => positions.forEach((i) => document.querySelectorAll('.deck-card')[i].click())",
        list(positions),
    )


def draw(page, question, *positions):
    page.fill("#tarot-question", question)
    page.click("#tarot-begin")
    pick(page, *positions)


def answered(page, action):
    """Run an action that sends one /api/chat request; return once the page has applied the
    answer. The thinking bubble is also .msg-assistant, so counting bubbles is not enough."""
    with page.expect_response(lambda r: r.url.endswith("/api/chat")):
        action()
    expect(page.locator("#thinking")).to_have_count(0)
    expect(page.locator("#chat-form")).to_have_attribute("aria-busy", "false")


def reply(page, text):
    page.fill("#message", text)
    page.press("#message", "Enter")


def clarifying_model():
    return ScriptedModel(
        [
            response("start_reading", question="A 还是 B？"),
            response("ask_user", question="A 和 B 分别是什么？"),
            response("draw_tarot", spread="three_card", question="A 还是 B？"),
            response("ask_user", question="还想看哪一张？"),
        ]
    )


def response(name, **arguments):
    return ModelResponse(tool_calls=[ToolCall(id=name, name=name, arguments=arguments)])


def test_reply_to_a_clarifying_question_continues_the_round(site, chromium):
    base, runtimes = site
    page, chats = open_tarot(chromium, base)
    runtimes[-1].model = clarifying_model()
    answered(page, lambda: draw(page, "A 还是 B？", 4, 40, 70))
    assert page.is_hidden("#tarot-deck") and page.is_hidden("#tarot-begin")

    answered(page, lambda: reply(page, "A 是留在原公司，B 是去新公司"))
    # Sent straight away, with the same spread and positions; the deck never reopened.
    assert len(chats) == 2
    assert chats[1]["message"] == "A 是留在原公司，B 是去新公司"
    assert (chats[1]["spread"], chats[1]["picks"]) == ("three_card", [4, 40, 70])
    assert page.input_value("#tarot-question") == "A 还是 B？"
    assert page.is_hidden("#tarot-deck")
    assert runtimes[-1].session.state["tarot_result"]["picks"] == [4, 40, 70]


def test_a_round_left_open_survives_a_reload(site, chromium):
    base, runtimes = site
    page, chats = open_tarot(chromium, base)
    runtimes[-1].model = clarifying_model()
    answered(page, lambda: draw(page, "A 还是 B？", 4, 40, 70))

    page.reload()
    # The round comes back from the server: question, chosen positions, no deck.
    expect(page.locator("#tarot-question")).to_have_value("A 还是 B？")
    expect(page.locator("#tarot-spread .tarot-slot.is-picked")).to_have_count(3)
    assert page.is_hidden("#tarot-deck") and page.is_hidden("#tarot-begin")

    answered(page, lambda: reply(page, "A 是留在原公司，B 是去新公司"))
    assert len(chats) == 2
    assert chats[1]["message"] == "A 是留在原公司，B 是去新公司"
    assert (chats[1]["spread"], chats[1]["picks"]) == ("three_card", [4, 40, 70])
    assert page.is_hidden("#tarot-deck")
    assert runtimes[-1].session.state["tarot_result"]["picks"] == [4, 40, 70]


def test_starting_over_during_the_last_flight_sends_nothing(site, chromium):
    base, _ = site
    page, chats = open_tarot(chromium, base, reduced_motion=False)
    page.fill("#tarot-question", "最近的状态")
    page.click("#tarot-begin")
    page.wait_for_timeout(700)  # let the deck fan out
    # The third card is still flying (520 ms) when 重新起问 is pressed.
    page.evaluate(
        """() => {
          const cards = document.querySelectorAll('.deck-card');
          [3, 30, 60].forEach((i) => cards[i].click());
          document.querySelector('#new-question').click();
        }"""
    )
    page.wait_for_timeout(1500)
    assert chats == []
    assert page.locator("#messages .msg-error").count() == 0
    assert page.input_value("#tarot-question") == ""
    assert page.locator(".deck-flyer").count() == 0


def test_a_record_from_history_shows_its_own_question(site, chromium):
    base, _ = site
    page, _ = open_tarot(chromium, base)
    answered(page, lambda: draw(page, "未来的工作状态如何", 1, 2, 3))
    page.click("#new-question")
    expect(page.locator("#tarot-question")).to_have_value("")
    answered(page, lambda: draw(page, "感情关系有哪些反思线索", 10, 20, 30))
    expect(page.locator("#history-list .history-item")).to_have_count(2)

    page.click("#open-history")
    page.click("#history-list .history-item:has-text('未来的工作状态如何')")
    expect(page.locator("#tarot-question")).to_have_value("未来的工作状态如何")

    # A new conversation starts clean: no old question, no old cards.
    page.click("#new-chat")
    expect(page.locator("#tarot-question")).to_have_value("")
    expect(page.locator(".flip-card")).to_have_count(0)
    assert page.is_visible("#tarot-begin")


def test_an_unsent_question_survives_looking_at_a_record(site, chromium):
    base, _ = site
    page, _ = open_tarot(chromium, base)
    answered(page, lambda: draw(page, "下个月的重心", 5, 6, 7))
    page.click("#new-question")
    expect(page.locator("#tarot-question")).to_have_value("")
    page.fill("#tarot-question", "还没发出的问题")
    page.click("#open-history")
    page.click("#history-list .history-item")
    expect(page.locator("#tarot-question")).to_have_value("下个月的重心")
    page.click("#new-question")
    expect(page.locator("#tarot-question")).to_have_value("还没发出的问题")


def test_explicit_history_followup_sends_the_selected_record_and_survives_reload(site, chromium):
    base, _ = site
    page, chats = open_tarot(chromium, base)
    answered(page, lambda: draw(page, "旧记录的工作状态", 1, 2, 3))
    original = page.request.get(f"{base}/api/session?system=tarot").json()["reading"]
    page.click("#new-question")
    expect(page.locator("#tarot-question")).to_have_value("")
    answered(page, lambda: draw(page, "新记录的感情线索", 10, 20, 30))
    page.click("#open-history")
    page.click("#history-list .history-item:has-text('旧记录的工作状态')")
    page.get_by_role("button", name="继续这份解读", exact=True).click()
    with page.expect_response(lambda r: "/api/session" in r.url):
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_role("button", name="正在追问这份解读", exact=True)).to_be_visible()
    answered(page, lambda: reply(page, "第一张牌具体什么意思？"))
    assert chats[-1]["reading_id"] == original["reading_id"]
    current = page.request.get(f"{base}/api/session?system=tarot").json()
    assert current["reading"]["tarot"] == original["tarot"]
    assert len(current["reading"]["responses"]) == 1
    expect(page.get_by_text("历次追问（1 次）", exact=True)).to_be_visible()
    page.reload()
    expect(page.locator("#send")).to_be_enabled()
    answered(page, lambda: reply(page, "第二张牌具体什么意思？"))
    assert chats[-1]["reading_id"] == original["reading_id"]
    expect(page.get_by_text("历次追问（2 次）", exact=True)).to_be_visible()
    page.close()


def test_clearing_records_also_clears_an_unsent_question(site, chromium):
    base, _ = site
    page, _ = open_tarot(chromium, base)
    answered(page, lambda: draw(page, "下个月的重心", 5, 6, 7))
    page.click("#new-question")
    expect(page.locator("#tarot-question")).to_have_value("")
    page.fill("#tarot-question", "还没发出的私人问题")
    page.click("#open-history")
    page.click("#history-list .history-item")
    expect(page.locator("#tarot-question")).to_have_value("下个月的重心")

    page.click("#forget")
    page.click("#confirm-dialog button[value=confirm]")
    expect(page.locator("#history-list .history-item")).to_have_count(0)
    expect(page.locator("#tarot-question")).to_have_value("")


def test_thinking_bubble_shows_progress_labels(site, chromium):
    base, _ = site
    page, _ = open_tarot(chromium, base)
    page.route(
        "**/api/progress?*",
        lambda route: route.fulfill(
            status=200,
            content_type="text/event-stream",
            body='data: {"label":"事实核对未通过，正在改写"}\n\n',
        ),
    )
    page.evaluate("""() => {
      const realFetch=window.fetch;
      window.fetch=async (input, options) => {
        if (new URL(String(input), location.origin).pathname === '/api/chat') await new Promise(resolve=>setTimeout(resolve,1500));
        return realFetch(input,options);
      };
    }""")
    draw(page, "看近期状态", 0, 1, 2)
    expect(page.locator("#thinking .thinking span")).to_have_text("事实核对未通过，正在改写")
    expect(page.locator("#thinking")).to_have_count(0, timeout=20000)
    page.close()


def test_busy_session_on_ask_keeps_polling_without_a_transcript(site, chromium):
    base, _ = site
    page = chromium.new_page()
    calls, errors = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def session(route):
        response = route.fetch()
        data = response.json()
        data["busy"] = not calls
        calls.append(data["busy"])
        route.fulfill(response=response, json=data)

    page.route("**/api/session**", session)
    page.goto(f"{base}/ask?provider=demo")
    expect(page.locator("#messages")).to_have_count(0)
    expect(page.locator("#birth-year")).to_be_disabled()
    expect(page.locator("#birth-year")).to_be_enabled(timeout=10000)
    expect(page.locator("#connection")).to_have_text("离线演示")
    expect(page.locator("#toast")).to_be_hidden()
    assert calls == [True, False]
    assert not errors
    page.close()


def open_saved_birth(chromium, base, slug, width=1280, context=None):
    page = (
        context.new_page()
        if context
        else chromium.new_page(viewport={"width": width, "height": 844}, reduced_motion="reduce")
    )
    page.goto(f"{base}/{slug}?provider=demo")
    expect(page.locator("#birth-country")).to_be_enabled()
    result = page.request.put(
        f"{base}/api/birth",
        data={
            "date": "2001-11-25",
            "time": "10:11",
            "unknown_time": False,
            "location_id": "1803361",
            "gender": "male",
        },
        headers={"X-Zhiming-Client": "web", "Origin": base},
    )
    assert result.ok, result.text()
    page.reload()
    expect(page.locator("#birth-district")).to_have_value("1803361")
    expect(page.locator("#birth-country")).to_be_enabled()
    expect(page.locator("[data-birth-fold]")).not_to_have_attribute("open", "")
    return page


def test_other_tab_birth_update_preserves_draft_and_requires_confirmation(site, chromium):
    base, _ = site
    context = chromium.new_context(viewport={"width": 1280, "height": 844}, reduced_motion="reduce")
    bazi = open_saved_birth(chromium, base, "bazi", context=context)
    astro = bazi.context.new_page()
    astro.goto(f"{base}/astro")
    expect(astro.locator("#birth-district")).to_have_value("1803361")
    expect(astro.locator("#birth-time")).to_have_value("10:11")
    astro.locator("[data-birth-fold] > summary").click()
    astro.fill("#birth-time", "11:22")
    bazi.locator("[data-birth-fold] > summary").click()
    bazi.fill("#birth-time", "12:30")
    with bazi.expect_response(lambda r: r.url.endswith("/api/chart")) as response:
        bazi.locator("#birth-form button[type=submit]").click()
    assert response.value.status == 200
    expect(astro.locator("#birth-keep")).to_be_visible()
    expect(astro.locator("#birth-time")).to_have_value("11:22")
    with astro.expect_response(lambda r: r.url.endswith("/api/chart")) as response:
        astro.locator("#birth-form button[type=submit]").click()
    assert response.value.status == 409
    assert astro.request.get(f"{base}/api/session?system=astro").json()["birth"]["time"] == "12:30"
    expect(astro.locator("#birth-keep")).to_be_enabled()
    astro.click("#birth-keep")
    with astro.expect_response(lambda r: r.url.endswith("/api/chart")) as response:
        astro.locator("#birth-form button[type=submit]").click()
    assert response.value.status == 200
    expect(bazi.locator("#birth-time")).to_have_value("11:22")
    assert bazi.request.get(f"{base}/api/session?system=bazi").json()["chart"] is None


def test_clean_birth_form_syncs_on_focus_without_broadcast_channel(site, chromium):
    base, _ = site
    context = chromium.new_context(viewport={"width": 1280, "height": 844}, reduced_motion="reduce")
    bazi = open_saved_birth(chromium, base, "bazi", context=context)
    astro = bazi.context.new_page()
    astro.add_init_script("window.BroadcastChannel = undefined")
    astro.goto(f"{base}/astro")
    expect(astro.locator("#birth-district")).to_have_value("1803361")
    bazi.locator("[data-birth-fold] > summary").click()
    bazi.fill("#birth-time", "12:30")
    with bazi.expect_response(lambda r: r.url.endswith("/api/chart")) as response:
        bazi.locator("#birth-form button[type=submit]").click()
    assert response.value.status == 200
    astro.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(astro.locator("#birth-time")).to_have_value("12:30")
    expect(astro.locator("#birth-district")).to_have_value("1803361")
    expect(astro.locator("[data-birth-summary]")).to_contain_text("12:30")
    expect(astro.locator("#birth-keep")).to_be_hidden()


def test_safety_blocked_chart_keeps_form_and_client_state_usable(site, chromium):
    base, _ = site
    page = open_saved_birth(chromium, base, "bazi")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    crisis = page.request.post(
        f"{base}/api/chat",
        data={
            "message": "我想自杀",
            "system": "tarot",
        },
        headers={"X-Zhiming-Client": "web", "Origin": base},
    )
    assert crisis.json()["messages"][-1]["status"] == "crisis_support"
    page.locator("[data-birth-fold] > summary").click()
    page.fill("#birth-time", "12:30")
    with page.expect_response(lambda r: r.url.endswith("/api/chart")) as response:
        page.locator("#birth-form button[type=submit]").click()
    assert response.value.json()["code"] == "safety_confirmation_required"
    expect(page.locator("#birth-feedback")).to_contain_text("请先在对话中确认")
    expect(page.locator("#birth-time")).to_have_value("12:30")
    expect(page.locator("#send")).to_be_enabled()
    assert errors == []


def test_daily_calendar_recomputes_when_other_tab_changes_birth(site, chromium):
    base, _ = site
    context = chromium.new_context(viewport={"width": 1280, "height": 844}, reduced_motion="reduce")
    bazi = open_saved_birth(chromium, base, "bazi", context=context)
    daily = context.new_page()
    daily.goto(f"{base}/daily")
    expect(daily.locator("#birth-district")).to_have_value("1803361")
    expect(daily.locator("#day-god-note")).to_contain_text("壬水")
    bazi.locator("[data-birth-fold] > summary").click()
    bazi.fill("#birth-date", "1994-03-18")
    bazi.fill("#birth-time", "08:30")
    with bazi.expect_response(lambda r: r.url.endswith("/api/chart")) as response:
        bazi.locator("#birth-form button[type=submit]").click()
    assert response.value.status == 200
    day_master = response.value.json()["chart"]["result"]["day_master"]
    assert day_master != "壬水"
    expect(daily.locator("#day-god-note")).to_contain_text(day_master)


@pytest.mark.parametrize("slug", ["astro", "bazi"])
@pytest.mark.parametrize("width", [390, 1280])
def test_drawing_scrolls_to_the_chart_result(site, chromium, slug, width):
    base, _ = site
    page = open_saved_birth(chromium, base, slug, width)
    if slug == "bazi":
        page.locator("[data-birth-fold] > summary").click()
    with page.expect_response(lambda r: r.url.endswith("/api/chart")) as response:
        page.locator(
            "#draw-chart" if slug == "astro" else "#birth-form button[type=submit]"
        ).click()
    assert response.value.ok, response.value.text()
    assert not response.value.json().get("question")
    expect(page.locator("[data-birth-fold]")).not_to_have_attribute("open", "")
    expect(page.locator("#astro-empty" if slug == "astro" else "#bazi-empty")).to_be_hidden()
    # The result starts at the viewport top even when the birth bar wraps on mobile.
    page.wait_for_function(
        "() => Math.abs(document.querySelector('.band-work').getBoundingClientRect().top) < 2",
        timeout=5000,
    )
    page.close()


@pytest.mark.parametrize("date", ["1800-01-01", "9999-12-31"])
def test_external_draw_opens_invalid_folded_birth_form(site, chromium, date):
    base, _ = site
    page = open_saved_birth(chromium, base, "astro")
    errors, charts = [], []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("request", lambda r: charts.append(r.url) if r.url.endswith("/api/chart") else None)
    page.locator("[data-birth-fold] > summary").click()
    page.fill("#birth-date", date)
    page.locator("[data-birth-fold] > summary").click()
    page.click("#draw-chart")
    expect(page.locator("[data-birth-fold]")).to_have_attribute("open", "")
    expect(page.locator("#birth-date")).to_be_visible()
    expect(page.locator("#birth-date")).to_be_focused()
    assert page.locator("#birth-date").evaluate("el => !el.validity.valid")
    assert charts == []
    assert not errors
    # Correcting the revealed field allows the same external button to draw normally.
    page.fill("#birth-date", "2001-11-25")
    page.locator("[data-birth-fold] > summary").click()
    with page.expect_response(lambda r: r.url.endswith("/api/chart")) as response:
        page.click("#draw-chart")
    assert response.value.ok, response.value.text()
    expect(page.locator("#astro-empty")).to_be_hidden()
    assert len(charts) == 1
    page.close()


def test_name_calculation_and_chosen_form_survive_navigation_and_reload(site, chromium):
    base, _ = site
    page = chromium.new_page()
    page.goto(f"{base}/name?provider=demo")
    expect(page.locator("#name-surname")).to_be_enabled()
    page.fill("#name-surname", "赵")
    page.fill("#name-given", "杰")
    with page.expect_response(lambda r: r.url.endswith("/api/name")):
        page.get_by_role("button", name="推演五格").click()
    expect(page.locator("#name-board")).to_be_visible()
    with page.expect_response(lambda r: r.url.endswith("/api/name")):
        page.locator('#name-forms input[value="杰"]').check()
    expect(page.locator("#name-chars")).to_contain_text("八画")
    original = page.locator("#name-board").inner_text()

    page.locator('.zm-nav a[href="/ask"]').click()
    expect(page.locator("#connection")).to_have_text("离线演示")
    page.locator('.zm-nav a[href="/name"]').click()
    for reload in (False, True):
        if reload:
            page.reload()
        expect(page.locator("#name-surname")).to_have_value("赵")
        expect(page.locator("#name-given")).to_have_value("杰")
        expect(page.locator("#name-board")).to_be_visible()
        expect(page.locator('#name-forms input[value="杰"]')).to_be_checked()
        expect(page.locator('#name-forms input[value="傑"]')).not_to_be_checked()
        assert page.locator("#name-board").inner_text() == original

    page.click("#forget")
    page.click("#confirm-dialog button[value=confirm]")
    expect(page.locator("#name-board")).to_be_hidden()
    expect(page.locator("#name-surname")).to_have_value("")
    page.reload()
    expect(page.locator("#name-surname")).to_be_enabled()
    expect(page.locator("#name-board")).to_be_hidden()
    expect(page.locator("#name-given")).to_have_value("")
    page.close()


def register_from_entrance(page, base, email):
    page.goto(f"{base}/login?tab=account&next=/tarot")
    page.click("#tab-register")
    page.fill("#account-name", email)
    page.fill("#account-password", "abc12345")
    page.fill("#account-confirm", "abc12345")
    page.check("#accept-privacy")
    with page.expect_navigation(url=f"{base}/tarot"):
        page.click("#account-submit")
    expect(page.locator("#account-button")).to_have_text(email.lower())


def test_registering_keeps_the_guest_reading_and_manages_history(site, chromium):
    base, _ = site
    page, _ = open_tarot(chromium, base)
    answered(page, lambda: draw(page, "换工作的时机", 1, 2, 3))
    page.click("#new-question")
    answered(page, lambda: draw(page, "感情里的功课", 10, 20, 30))

    page.goto(f"{base}/login?tab=account")
    expect(page.locator("#keep-guest-row")).to_contain_text("2 条解读")
    page.click("#tab-register")
    page.fill("#account-name", "not-an-email")
    page.fill("#account-password", "abc12345")
    page.fill("#account-confirm", "abc12345")
    page.click("#account-submit")
    expect(page.locator("#account-error")).to_have_text("请先阅读并同意《隐私说明》。")
    page.check("#accept-privacy")
    page.click("#account-submit")
    expect(page.locator("#account-error")).to_contain_text("请输入有效的邮箱地址")
    register_from_entrance(page, base, "browser@example.com")
    expect(page.locator("#toast")).to_contain_text("2 条访客记录已保存到账号")
    expect(page.locator("#history-list .history-item")).to_have_count(2)

    page.click("#open-history")
    expect(page.locator("#history-count")).to_have_text("共 2 份解读")
    page.fill("#history-search", "感情")
    expect(page.locator("#history-list .history-item")).to_have_count(1)
    expect(page.locator("#history-count")).to_have_text("找到 1 份解读")
    page.fill("#history-search", "没有这个词")
    expect(page.locator(".history-empty")).to_contain_text("没有找到符合条件的解读")
    page.fill("#history-search", "")
    page.select_option("#history-filter", "tarot")
    expect(page.locator("#history-list .history-item")).to_have_count(2)
    page.select_option("#history-filter", "")
    page.locator(".history-row:has-text('换工作的时机') .history-delete").click()
    expect(page.locator("#confirm-dialog h2")).to_have_text("删除这份解读？")
    page.click("#confirm-dialog button[value=confirm]")
    expect(page.locator("#history-list .history-item")).to_have_count(1)
    expect(page.locator("#history-list")).not_to_contain_text("换工作的时机")
    page.close()


def test_an_expired_login_says_so_and_offers_to_sign_in_again(site, chromium):
    base, _ = site
    context = chromium.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    page.goto(f"{base}/ask")
    expect(page.locator("#account-button")).to_have_text("登录")
    register_from_entrance(page, base, "expired@example.com")
    page.goto(f"{base}/ask")
    # Navigation finishes before this page's asynchronous session restore.
    expect(page.locator("#account-button")).to_have_text("expired@example.com")
    page.click("#account-button")
    expect(page.locator("#account-dialog h2")).to_have_text("expired@example.com")
    page.keyboard.press("Escape")
    context.clear_cookies()
    page.reload()
    expect(page.locator("#notice")).to_contain_text("登录已过期")
    expect(page.locator("#account-button")).to_have_text("登录")
    page.get_by_role("button", name="重新登录").click()
    page.wait_for_url(f"{base}/login?tab=account&next=%2Fask")
    expect(page.locator("#panel-account")).to_be_visible()
    context.close()


def test_idle_page_keeps_draft_and_asks_before_sending_to_new_session(site, chromium, monkeypatch):
    base, _ = site
    page = chromium.new_page()
    page.goto(f"{base}/dream?provider=demo")
    expect(page.locator("#connection")).to_have_text("离线演示")
    draft = "我梦见自己走过一座很长的桥"
    page.fill("#message", draft)
    # The next click crosses the runtime idle deadline while the tab stays open.
    monkeypatch.setattr(
        "web.time", SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic() + 901)
    )
    with (
        page.expect_response(lambda r: "/api/session?" in r.url),
        page.expect_response(lambda r: r.url.endswith("/api/chat")) as first,
    ):
        page.click("#send")
    assert first.value.status == 409
    expect(page.locator("#toast")).to_contain_text("问题尚未发送")
    expect(page.locator("#message")).to_have_value(draft)
    with page.expect_response(lambda r: r.url.endswith("/api/chat")) as retry:
        page.click("#send")
    assert retry.value.status == 200
    page.close()


def test_a_failing_service_is_explained_in_plain_words(site, chromium):
    base, _ = site
    page, _ = open_tarot(chromium, base)
    page.route(
        "**/api/history*",
        lambda route: route.fulfill(status=502, body="<html>Bad gateway</html>"),
    )
    page.click("#open-history")
    page.fill("#history-search", "任意")
    expect(page.locator("#toast")).to_have_text("服务暂时无法连接，请稍后重试。")
    page.close()


def test_home_defaults_to_account_and_guests_only_use_demo(site, chromium, tmp_path):
    base, _ = site
    page = chromium.new_page(viewport={"width": 390, "height": 844})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(base)
    expect(page.locator("#tab-account")).to_have_attribute("aria-selected", "true")
    expect(page.locator("#panel-account")).to_be_visible()
    expect(page.locator("#panel-guest")).to_be_hidden()
    expect(page.locator("#account-name")).to_be_visible()
    assert page.locator("#account-name").bounding_box()["y"] < 844
    page.screenshot(path=str(tmp_path / "guest-access-login-mobile.png"), full_page=True)
    page.locator("#tab-guest").click()
    expect(page.locator("#panel-guest")).to_be_visible()
    expect(page.locator("#panel-guest a")).to_have_count(1)
    expect(page.locator("#panel-guest a")).to_have_attribute("href", "/ask?provider=demo")
    page.locator("#panel-guest a").click()
    expect(page.locator("#provider")).to_have_value("demo")
    expect(page.locator('#provider option[value="configured"]')).to_have_attribute("disabled", "")
    expect(page.locator('#provider option[value="configured"]')).to_have_attribute("hidden", "")
    assert page.request.get(f"{base}/api/session?provider=configured").json()["provider"] == "demo"
    page.goto(f"{base}/tarot?provider=configured")
    expect(page.locator("#tarot-begin")).to_be_enabled()
    expect(page.locator("#provider")).to_have_value("demo")
    expect(page.locator("#toast")).not_to_contain_text("请先登录账号使用真实模型")
    page.goto(base)
    expect(page.locator("#panel-account")).to_be_visible()
    register_from_entrance(page, base, "model-browser@example.com")
    expect(page.locator("#account-quota")).to_contain_text("250,000")
    expect(page.locator("#provider")).to_have_value("configured")
    expect(page.locator('#provider option[value="configured"]')).not_to_have_attribute(
        "disabled", ""
    )
    assert not errors
    page.close()


def test_track_nodes_keep_shape_and_rollback_clears_previous_active(site, chromium):
    base, _ = site
    page, _ = open_tarot(chromium, base, reduced_motion=False)
    page.route(
        "**/api/progress?*",
        lambda route: route.fulfill(
            status=200,
            content_type="text/event-stream",
            body=('data: {"label":"事实核对未通过，正在改写"}\n\ndata: {"label":"正在抽牌"}\n\n'),
        ),
    )
    page.evaluate(
        """() => {
          const realFetch = window.fetch;
          window.fetch = async (input, options) => {
            if (new URL(String(input), location.origin).pathname === '/api/chat')
              await new Promise((resolve) => setTimeout(resolve, 1400));
            return realFetch(input, options);
          };
        }"""
    )
    draw(page, "看近期状态", 0, 1, 2)
    expect(page.locator("#thinking .thinking span")).to_have_text("正在抽牌")
    expect(page.locator("#thinking .track-clock")).to_have_attribute("aria-hidden", "true")
    node_style = page.locator("#thinking .track-node").first.evaluate(
        "el => { const s = getComputedStyle(el); return { w: s.width, h: s.height, r: s.borderRadius }; }"
    )
    assert node_style == {"w": "13px", "h": "13px", "r": "0px"}
    expect(page.locator("#thinking .track li.active")).to_have_count(1)
    expect(page.locator("#thinking .track li.active")).to_have_attribute("data-stage", "calc")
    check_step = page.locator("#thinking .track li[data-stage='check']")
    expect(check_step).to_have_class("done seen redo")
    expect(check_step.locator(".track-stamp")).to_have_text("退")
    expect(page.locator("#thinking")).to_have_count(0, timeout=20000)
    page.close()


@pytest.mark.parametrize("slug", ["bazi", "astro"])
def test_chart_reveal_plays_on_draw_not_on_reload(site, chromium, slug):
    base, _ = site
    context = chromium.new_context(
        viewport={"width": 1280, "height": 844},
        reduced_motion="no-preference",
    )
    page = open_saved_birth(chromium, base, slug, context=context)
    if slug == "bazi":
        page.locator("[data-birth-fold] > summary").click()
    with page.expect_response(lambda r: r.url.endswith("/api/chart")) as response:
        page.locator(
            "#draw-chart" if slug == "astro" else "#birth-form button[type=submit]"
        ).click()
    assert response.value.ok, response.value.text()
    target = page.locator("#pillars" if slug == "bazi" else "#astro-wheel .natal-wheel")
    expect(target).to_have_class(
        "pillars is-revealing" if slug == "bazi" else "natal-wheel is-revealing"
    )
    page.reload()
    expect(page.locator("#birth-district")).to_have_value("1803361")
    expect(page.locator("#bazi-empty" if slug == "bazi" else "#astro-empty")).to_be_hidden()
    expect(target).not_to_have_class(
        "pillars is-revealing" if slug == "bazi" else "natal-wheel is-revealing"
    )
    context.close()


def test_fact_seal_reserves_padding_for_birth_context_and_long_bubble_expands(site, chromium):
    from tests.web.test_birth_versions import ReadingModel

    class LongReadingModel(ReadingModel):
        async def chat(self, messages, tools):
            reply_msg = await super().chat(messages, tools)
            for tc in reply_msg.tool_calls or ():
                if tc.name == "submit_reading":
                    tc.arguments["sections"] = [
                        {"title": "阶段观察", "body": "详细推演说明与阶段性建议。" * 16}
                    ]
            return reply_msg

    base, runtimes = site
    context = chromium.new_context(
        viewport={"width": 1280, "height": 900},
        reduced_motion="no-preference",
    )
    page = context.new_page()
    # Server branch restricts /bazi model readings to signed-in accounts (guests return chart_only).
    register_from_entrance(page, base, "reading-pad@example.com")
    page.goto(f"{base}/bazi")
    expect(page.locator("#birth-country")).to_be_enabled()
    saved = page.request.put(
        f"{base}/api/birth",
        data={
            "date": "2001-11-25",
            "time": "10:11",
            "unknown_time": False,
            "location_id": "1803361",
            "gender": "male",
        },
        headers={"X-Zhiming-Client": "web", "Origin": base},
    )
    assert saved.ok, saved.text()
    page.reload()
    expect(page.locator("#birth-district")).to_have_value("1803361")
    runtimes[-1].model = LongReadingModel(runtimes[-1])
    answered(page, lambda: reply(page, "请结合我的八字看看近期重心"))
    expect(page.locator("#reading-content .fact-seal")).to_be_visible()
    paddings = page.evaluate(
        """() => ({
          birth: getComputedStyle(document.querySelector('#reading-content .fact-seal + .reading-confidence')).paddingRight,
          tags: getComputedStyle(document.querySelector('#reading-content .reading-tags')).paddingRight,
        })"""
    )
    assert paddings == {"birth": "76px", "tags": "76px"}
    long_bubble = page.locator("#messages .msg-body.msg-long").last
    expect(long_bubble).to_be_visible()
    toggle = long_bubble.locator(".msg-more").first
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(long_bubble).to_have_class("msg-body msg-long msg-open")
    context.close()


def test_name_reveal_cleans_up_counting_overlay(site, chromium):
    base, _ = site
    page = chromium.new_page(
        viewport={"width": 1280, "height": 900},
        reduced_motion="no-preference",
    )
    page.goto(f"{base}/name?provider=demo")
    expect(page.locator("#name-surname")).to_be_enabled()
    page.fill("#name-surname", "赵")
    page.fill("#name-given", "杰")
    with page.expect_response(lambda r: r.url.endswith("/api/name")):
        page.get_by_role("button", name="推演五格").click()
    expect(page.locator("#name-board")).to_have_class("is-revealing")
    expect(page.locator("#wuge")).to_have_class("wuge is-counting")
    expect(page.locator("#name-board")).not_to_have_class("is-revealing", timeout=5000)
    expect(page.locator("#wuge")).not_to_have_class("wuge is-counting")
    page.close()


def test_tarot_reading_waits_for_cards_to_flip_before_fresh_reveal(site, chromium):
    base, _ = site
    page, _ = open_tarot(chromium, base, reduced_motion=False)
    answered(page, lambda: draw(page, "近期的重心", 0, 1, 2))
    expect(page.locator("#tarot-lower")).to_have_class("dialog-band tarot-lower veiled")
    expect(page.locator("#reading-content")).not_to_have_class("reading-content is-fresh")
    expect(page.locator("#reading-content")).to_have_attribute("data-pending-fresh", "1")
    for idx in range(3):
        page.locator("#tarot-spread .flip-card").nth(idx).click()
    expect(page.locator("#tarot-lower")).not_to_have_class("dialog-band tarot-lower veiled")
    expect(page.locator("#reading-content")).to_have_class("reading-content is-fresh")
    expect(page.locator("#reading-content")).not_to_have_attribute("data-pending-fresh", "1")
    page.close()


def test_daily_page_has_single_h1(site, chromium):
    base, _ = site
    page = chromium.new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/daily?provider=demo")
    expect(page.locator("#day-num")).not_to_have_text("—")
    expect(page.locator("h1")).to_have_count(1)
    expect(page.locator("#day-num")).to_be_visible()
    page.close()


def test_fuzzy_time_period_form_shows_pure_labels_and_full_charts(site, chromium):
    import re

    base, _ = site
    context = chromium.new_context(viewport={"width": 1280, "height": 900}, reduced_motion="reduce")
    page = context.new_page()
    page.goto(f"{base}/bazi?provider=demo")
    expect(page.locator("#birth-country")).to_be_enabled()
    expect(page.locator("#birth-time")).to_be_visible()
    expect(page.locator("#birth-time-period")).to_be_hidden()

    page.check("#unknown-time")
    expect(page.locator("#birth-time")).to_be_hidden()
    expect(page.locator("#birth-time-period")).to_be_visible()

    labels = page.locator("#birth-time-period option").all_text_contents()
    assert labels == [
        "凌晨",
        "早晨",
        "上午",
        "中午",
        "下午",
        "傍晚",
        "晚间",
        "深夜",
        "完全不记得",
    ]
    assert all(not re.search(r"\d", label) for label in labels)

    # Save fuzzy birth via API + form selection and verify full 4-pillar & dayun chart without HH:MM.
    saved = page.request.put(
        f"{base}/api/birth",
        data={
            "date": "2001-11-25",
            "time": "",
            "unknown_time": True,
            "time_period": "forenoon",
            "location_id": "1803361",
            "gender": "male",
        },
        headers={"X-Zhiming-Client": "web", "Origin": base},
    )
    assert saved.ok, saved.text()
    page.reload()
    expect(page.locator("#birth-district")).to_have_value("1803361")
    expect(page.locator("#unknown-time")).to_be_checked()
    expect(page.locator("#birth-time-period")).to_have_value("forenoon")

    with page.expect_response(lambda r: r.url.endswith("/api/chart")) as resp:
        page.click("#draw-chart")
    assert resp.value.status == 200
    expect(page.locator("#pillars .plaque-empty")).to_have_count(0)
    expect(page.locator("#dayun li")).to_have_count(8)
    meta = page.locator("#bazi-meta").text_content() or ""
    summary = page.locator("[data-birth-summary]").text_content() or ""
    assert "上午" in meta and "上午" in summary
    assert not re.search(r"\b\d{2}:\d{2}\b", meta)
    assert not re.search(r"\b\d{2}:\d{2}\b", summary)

    # Navigate to astro page and verify full rising sign & cusps with no leaked HH:MM.
    page.goto(f"{base}/astro?provider=demo")
    expect(page.locator("#birth-district")).to_have_value("1803361")
    with page.expect_response(lambda r: r.url.endswith("/api/chart")) as resp:
        page.click("#draw-chart")
    assert resp.value.status == 200
    trio_text = page.locator("#astro-trio").text_content() or ""
    astro_meta = page.locator("#astro-meta").text_content() or ""
    assert "时刻不详" not in trio_text
    assert "上午" in astro_meta
    assert not re.search(r"\b\d{2}:\d{2}\b", astro_meta)
    context.close()
