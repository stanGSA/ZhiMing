"""Explicit memory controls and cross-tab updates against the isolated test site."""

import re

import pytest

from harness.models import ModelResponse
from tests.conftest import ScriptedModel
from tests.web.test_web_browser import answered, draw, expect, pick, register_from_entrance, reply
from tests.web.test_web_browser import chromium as chromium
from tests.web.test_web_browser import site as site

EMAIL = "memory-panel@example.org"


def open_memory(page, *, enable=False):
    expect(page.locator("#account-button")).to_have_text(EMAIL)
    page.click("#account-button")
    page.click("#account-memory summary")
    panel = page.locator("#account-memory")
    if enable:
        expect(panel).to_contain_text("长期记忆已关闭")
        expect(panel.locator("#memory-command")).to_be_hidden()
        panel.get_by_role("button", name="同意并开启").click()
    expect(panel).to_contain_text("长期记忆已开启")
    return panel


def command(page, text, *, status=200, fact_id=None):
    page.fill("#memory-command", text)
    with page.expect_response(lambda r: r.url.endswith("/api/memory/commands")) as result:
        page.get_by_role("button", name="提交要求").click()
    response = result.value
    assert response.request.headers["x-zhiming-session-epoch"]
    payload = response.request.post_data_json
    assert payload["text"] == text
    if fact_id is None:
        assert set(payload) == {"text", "expected_generation"}
    else:
        assert payload["fact_id"] == fact_id
    assert response.status == status, response.text()
    expect(page.locator("#memory-command")).to_have_value("" if status == 200 else text)
    return response.json()


def chat_command(page, text, *, question=False):
    field = "#tarot-question" if question else "#message"
    page.fill(field, text)
    with page.expect_response(lambda r: r.url.endswith("/api/chat")) as result:
        page.click("#tarot-begin" if question else "#send")
    response = result.value
    assert response.status == 200, response.text()
    data = response.json()
    request = response.request
    assert request.headers["x-zhiming-session-epoch"] == data["session_epoch"]
    assert request.post_data_json == {
        "message": text,
        "raw_input": text,
        "memory_only": True,
        "system": data["system"],
        "expected_generation": data["memory_generation"],
    }
    message = data["messages"][-1]
    assert message["status"] == "memory"
    expect(page.locator("#messages .msg-assistant").last).to_contain_text(message["text"])
    expect(page.locator(field)).to_have_value("")
    return data


def test_tarot_memory_command_never_draws_or_replaces_a_pending_question(site, chromium):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        page = context.new_page()
        register_from_entrance(page, base, EMAIL)
        result = chat_command(page, "记住我在找工作", question=True)
        assert "未开启" in result["messages"][-1]["text"]
        assert not result["reading"] and not result["tarot_round"]
        open_memory(page, enable=True)
        page.keyboard.press("Escape")
        page.fill("#message", "保留这份追问草稿")
        result = chat_command(page, "请记住我喜欢简短回答", question=True)
        assert not result["reading"] and not result["tarot_round"]
        expect(page.locator("#message")).to_have_value("保留这份追问草稿")
        expect(page.locator("#tarot-begin")).to_be_enabled()
        expect(page.locator("#tarot-deck")).to_be_hidden()
        chat_command(page, "你记错了，我喜欢详细回答")
        expect(page.locator("#tarot-begin")).to_be_visible()
        page.fill("#tarot-question", "更正出生时刻，保持原来的牌面")
        page.click("#tarot-begin")
        expect(page.locator("#tarot-deck")).to_be_visible()
        pick(page, 5)
        chat_command(page, "忘掉我的回答长度偏好")
        expect(page.locator("#tarot-spread .is-picked")).to_have_count(1)
        expect(page.locator("#tarot-question")).to_have_value("更正出生时刻，保持原来的牌面")
        answered(page, lambda: pick(page, 7, 9))
        expect(page.locator("#tarot-spread .flip-card")).to_have_count(3)
        expect(page.locator("#history-list .history-item")).to_have_count(1)


def test_today_withdrawal_and_new_job_status_leave_reading_and_next_turn_intact(site, chromium):
    base, runtimes = site
    with chromium.new_context(reduced_motion="reduce") as context:
        page = context.new_page()
        register_from_entrance(page, base, EMAIL)
        open_memory(page, enable=True)
        brief = "请记住我喜欢简短回答"
        command(page, brief)
        page.keyboard.press("Escape")
        answered(page, lambda: draw(page, "最近的工作重心", 2, 5, 7))
        reading_message = page.locator("#messages .msg-reading .msg-body")
        expect(reading_message).to_have_css("filter", re.compile(r"blur\("))
        original = page.request.get(f"{base}/api/session?system=tarot").json()
        assert original["history_total"] == 1
        runtime = runtimes[-1]
        runtime.model = ScriptedModel([ModelResponse(text="收到你的追问。")])
        forget = "请忘掉我今天设置的回答长度偏好"
        job = "请记住我今天离职了"
        for text, feedback in [(forget, "已撤回"), (job, "已记住")]:
            data = chat_command(page, text)
            assert feedback in data["messages"][-1]["text"]
            assert data["history_total"] == 1
            assert data["reading"]["reading_id"] == original["reading"]["reading_id"]
            assert data["reading"]["tarot"] == original["reading"]["tarot"]
            assert not data["reading"]["responses"]
            assert not runtime.model.seen_messages
            expect(page.locator("#reading-veil")).to_be_visible()
            expect(reading_message).to_have_css("filter", re.compile(r"blur\("))
            notice = page.locator("#messages .msg-assistant .msg-body").last
            expect(notice).to_contain_text(feedback)
            expect(notice).to_have_css("filter", "none")
        page.click("#flip-all")
        expect(reading_message).to_have_css("filter", "none")
        panel = open_memory(page)
        row = panel.locator(".memory-entry")
        expect(row).to_have_count(1)
        expect(row).to_contain_text("工作近况")
        expect(row.locator("strong")).to_contain_text("离职")
        expect(row.locator(".memory-evidence")).to_contain_text(job)
        panel.get_by_role("button", name="历史 · 1").click()
        expect(row).to_contain_text("已撤回")
        expect(row.locator("strong")).to_have_text("简短")
        page.keyboard.press("Escape")
        question = "第一张牌具体在提醒我什么？"
        answered(page, lambda: reply(page, question))
        model_input = str(runtime.model.seen_messages[0])
        assert question in model_input
        for leaked in (brief, forget, job, "style.length"):
            assert leaked not in model_input
        expect(page.locator("#history-list .history-item")).to_have_count(1)


def test_guest_dream_starting_with_forgot_is_a_consultation(site, chromium):
    base, runtimes = site
    with chromium.new_context(reduced_motion="reduce") as context:
        page = context.new_page()
        page.goto(f"{base}/dream")
        expect(page.locator("#send")).to_be_enabled()
        expect(page.locator("#account-button")).to_have_text("登录")
        runtime = runtimes[-1]
        runtime.model = ScriptedModel([ModelResponse(text="收到这段梦境。")])
        dream = "忘记带准考证，跑到考场才发现，最后没能参加考试。"
        page.fill("#message", dream)
        page.locator("label.mood").filter(has_text="不安").click()
        denied = []
        page.on("response", lambda r: denied.append(r.url) if r.status == 403 else None)
        with page.expect_response(lambda r: r.url.endswith("/api/chat")) as sent:
            page.click("#send")
        response = sent.value
        assert response.status == 200, response.text()
        assert not denied
        body = response.request.post_data_json
        assert body["raw_input"] == dream and not body.get("memory_only")
        assert body["message"] == dream + "\n醒来时的感受：不安"
        assert runtime.session.user_messages == [body["message"]]
        assert dream in str(runtime.model.seen_messages[0])
        assert response.json()["messages"][-1]["status"] != "memory"
        expect(page.locator("#message")).to_have_value("")


@pytest.mark.parametrize("entry", ["panel", "tarot", "name"])
def test_length_correction_accepts_a_little_more_detail_without_a_draw_or_name(
    site, chromium, entry
):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        page = context.new_page()
        register_from_entrance(page, base, EMAIL)
        panel = open_memory(page, enable=True)
        command(page, "请记住我喜欢简短回答")
        text = "你记错了，我喜欢详细一点的回答"
        if entry == "panel":
            assert "已更正" in command(page, text)["message"]
        else:
            page.keyboard.press("Escape")
            if entry == "name":
                page.goto(f"{base}/name")
                expect(page.locator("#send")).to_be_enabled()
            with page.expect_response(lambda r: r.url.endswith("/api/memory/intent")) as intent:
                data = chat_command(page, text, question=entry == "tarot")
            assert intent.value.request.method == "POST" and intent.value.ok
            assert "已更正" in data["messages"][-1]["text"]
            assert not data["reading"] and not data["tarot_round"] and not data["history_total"]
            if entry == "tarot":
                expect(page.locator("#tarot-deck")).to_be_hidden()
                expect(page.locator("#tarot-begin")).to_be_enabled()
            else:
                expect(page.locator("#name-surname")).to_have_value("")
                expect(page.locator("#name-given")).to_have_value("")
            panel = open_memory(page)
        expect(panel.locator(".memory-entry strong")).to_have_text("详细")
        expect(panel.locator(".memory-evidence")).to_contain_text(text)
        panel.get_by_role("button", name="历史 · 1").click()
        expect(panel.locator(".memory-entry strong")).to_have_text("简短")
        expect(panel.locator(".memory-badge")).to_have_text("已更正")


def test_correcting_the_only_pinned_concern_transfers_pin_to_current_value(site, chromium):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        page = context.new_page()
        register_from_entrance(page, base, EMAIL)
        panel = open_memory(page, enable=True)
        command(page, "记住我最近关注跳槽")
        panel.get_by_role("button", name="置顶", exact=True).click()
        expect(panel.locator(".memory-badge")).to_have_text("已置顶")
        result = command(page, "你记错了，请记住我最近关注考研")
        assert "已更正" in result["message"]
        expect(panel.locator(".memory-entry strong")).to_have_text("考研")
        expect(panel.locator(".memory-badge")).to_have_text("已置顶")
        expect(panel.get_by_role("button", name="取消置顶")).to_be_visible()
        panel.get_by_role("button", name="历史 · 1").click()
        expect(panel.locator(".memory-entry strong")).to_have_text("跳槽")
        expect(panel.locator(".memory-badge")).to_have_text("已更正")
        expect(panel.get_by_role("button", name="取消置顶")).to_have_count(0)


def test_manual_correction_targets_one_of_two_concerns_and_allows_cancel(site, chromium):
    base, _ = site
    with chromium.new_context(viewport={"width": 360, "height": 760}) as context:
        page = context.new_page()
        register_from_entrance(page, base, EMAIL)
        panel = open_memory(page, enable=True)
        first = command(page, "记住我最近关注跳槽")["facts"][0]
        command(page, "记住我最近关注搬家")
        rows = panel.locator(".memory-entry")
        select = rows.filter(has_text="跳槽").get_by_role("button", name="更正这条")
        select.click()
        target = panel.locator("#memory-target")
        expect(target).to_contain_text("跳槽")
        expect(panel.locator("#memory-command")).to_have_value("")
        panel.get_by_role("button", name="取消更正").click()
        expect(target).to_be_hidden()

        correction = "你记错了，请记住我最近关注考研"
        command(page, correction, status=422)
        expect(rows).to_have_count(2)
        select.click()
        expect(target).to_contain_text("跳槽")
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
        command(page, "记住我最近关注考研", fact_id=first["fact_id"], status=422)
        expect(target).to_contain_text("跳槽")
        expect(rows).to_have_count(2)
        result = command(page, correction, fact_id=first["fact_id"])
        assert "已更正" in result["message"]
        expect(target).to_be_hidden()
        expect(rows).to_have_count(2)
        expect(rows.filter(has_text="搬家")).to_have_count(1)
        expect(rows.filter(has_text="考研")).to_have_count(1)
        panel.get_by_role("button", name="历史 · 1").click()
        expect(rows.locator("strong")).to_have_text("跳槽")
        expect(rows.locator(".memory-badge")).to_have_text("已更正")
        expect(panel.get_by_role("button", name="更正这条")).to_have_count(0)


@pytest.mark.parametrize("withdraw_selected", [True, False])
def test_concern_selection_expires_on_withdrawal_or_grant_change(site, chromium, withdraw_selected):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        page, other = context.new_page(), context.new_page()
        register_from_entrance(page, base, EMAIL)
        panel = open_memory(page, enable=True)
        command(page, "记住我最近关注跳槽")
        data = command(page, "记住我最近关注搬家")
        ids = {fact["value"]: fact["fact_id"] for fact in data["facts"]}
        rows = panel.locator(".memory-entry")
        rows.filter(has_text="跳槽").get_by_role("button", name="更正这条").click()
        text = "你记错了，请记住我最近关注考研"
        page.fill("#memory-command", text)
        other.goto(f"{base}/ask")
        editor = open_memory(other)
        if withdraw_selected:
            command(other, "忘掉我关注跳槽")
            remaining = "搬家"
        else:
            # Deleting a different item increments the grant while our target stays active.
            row = editor.locator(".memory-entry").filter(has_text="搬家")
            row.get_by_role("button", name="删除这条记忆").click()
            other.click("#confirm-dialog button[value=confirm]")
            remaining = "跳槽"
        expect(panel.locator("#memory-target")).to_contain_text("重新选择")
        expect(panel.locator("#memory-command")).to_have_value(text)
        expect(panel.get_by_role("button", name="提交要求")).to_be_disabled()
        expect(rows.locator("strong")).to_have_text(remaining)
        rows.get_by_role("button", name="更正这条").click()
        expect(panel.locator("#memory-target")).to_contain_text(remaining)
        expect(panel.get_by_role("button", name="提交要求")).to_be_enabled()
        command(page, text, fact_id=ids[remaining])
        expect(rows.locator("strong")).to_have_text("考研")


def test_unannounced_withdrawal_cannot_redirect_correction_to_the_only_remaining_concern(
    site, chromium
):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        page = context.new_page()
        register_from_entrance(page, base, EMAIL)
        panel = open_memory(page, enable=True)
        selected = command(page, "记住我最近关注跳槽")["facts"][0]
        data = command(page, "记住我最近关注搬家")
        rows = panel.locator(".memory-entry")
        rows.filter(has_text="跳槽").get_by_role("button", name="更正这条").click()
        # A request from another client is not followed by a browser broadcast.
        epoch = page.request.get(f"{base}/api/session?system=tarot").json()["session_epoch"]
        result = page.request.post(
            f"{base}/api/memory/commands",
            headers={"Origin": base, "X-Zhiming-Client": "web", "X-Zhiming-Session-Epoch": epoch},
            data={"text": "忘掉我关注跳槽", "expected_generation": data["settings"]["generation"]},
        )
        assert result.ok, result.text()
        text = "你记错了，请记住我最近关注考研"
        command(page, text, fact_id=selected["fact_id"], status=404)
        expect(panel.locator(".memory-feedback")).to_contain_text("重新选择")
        panel.get_by_role("button", name="重新读取").click()
        expect(rows.locator("strong")).to_have_text("搬家")
        expect(panel.locator("#memory-command")).to_have_value(text)
        expect(panel.get_by_role("button", name="提交要求")).to_be_disabled()


def test_memory_command_bypasses_feature_forms_and_refreshes_grant_across_tabs(site, chromium):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        editor, page = context.new_page(), context.new_page()
        register_from_entrance(editor, base, EMAIL)
        page.goto(f"{base}/name")
        expect(page.locator("#account-button")).to_have_text(EMAIL)
        page.fill("#name-surname", "赵")
        with page.expect_response(lambda r: "/api/session?" in r.url) as refreshed:
            panel = open_memory(editor, enable=True)
        generation = refreshed.value.json()["memory_generation"]
        result = chat_command(page, "请记住我喜欢简短回答")
        assert result["memory_generation"] == generation and not result["reading"]
        expect(page.locator("#name-surname")).to_have_value("赵")
        expect(panel.locator(".memory-entry strong")).to_have_text("简短")
        for feature, text in [
            ("daily", "记住我喜欢直接回答"),
            ("dream", "记住我在找工作"),
            ("astro", "记住我在读研"),
            ("bazi", "忘掉我的回答长度偏好"),
        ]:
            page.goto(f"{base}/{feature}")
            expect(page.locator("#account-button")).to_have_text(EMAIL)
            result = chat_command(page, text)
            assert not result["reading"] and not result["history"]
        expect(panel.locator(".memory-entry")).to_have_count(3)


def test_old_grant_restores_unsent_text_without_replaying_after_reenable(site, chromium):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        page = context.new_page()
        register_from_entrance(page, base, EMAIL)
        with page.expect_response(lambda r: r.url.endswith("/api/memory/settings")) as enabled:
            open_memory(page, enable=True)
        page.keyboard.press("Escape")
        text = "请记住我喜欢温和回答"
        page.fill("#tarot-question", text)
        # Simulate another device changing consent without a same-browser broadcast.
        response = enabled.value
        headers = {
            "Origin": base,
            "X-Zhiming-Client": "web",
            "X-Zhiming-Session-Epoch": response.request.headers["x-zhiming-session-epoch"],
        }
        data = response.json()
        for active in (False, True):
            changed = page.request.put(
                f"{base}/api/memory/settings",
                headers=headers,
                data={
                    "enabled": active,
                    "expected_generation": data["settings"]["generation"],
                    "consent_version": data["privacy_version"] if active else None,
                },
            )
            assert changed.ok, changed.text()
            data = changed.json()
        chats = []
        page.on("request", lambda r: chats.append(r) if r.url.endswith("/api/chat") else None)
        with page.expect_response(lambda r: r.url.endswith("/api/chat")) as rejected:
            page.click("#tarot-begin")
        assert rejected.value.status == 409
        expect(page.locator("#tarot-question")).to_have_value(text)
        expect(page.locator("#tarot-begin")).to_be_enabled()
        expect(page.locator("#tarot-deck")).to_be_hidden()
        panel = open_memory(page)
        expect(panel.locator(".memory-entry")).to_have_count(0)
        assert len(chats) == 1
        page.keyboard.press("Escape")
        result = chat_command(page, text, question=True)
        assert result["memory_generation"] == data["settings"]["generation"]


def test_explicit_command_correction_withdrawal_and_history_on_mobile(site, chromium):
    base, _ = site
    with chromium.new_context(viewport={"width": 360, "height": 760}) as context:
        page = context.new_page()
        register_from_entrance(page, base, EMAIL)
        page.goto(f"{base}/ask")
        panel = open_memory(page, enable=True)
        expect(panel.locator(".memory-empty")).to_contain_text("请记住")

        rejected = command(page, "这次说简单点", status=422)
        expect(panel.locator(".memory-feedback")).to_have_text(rejected["detail"]["message"])
        expect(panel.locator(".memory-entry")).to_have_count(0)

        result = command(page, "请记住我喜欢简短回答")
        expect(panel.locator(".memory-feedback")).to_have_text(result["message"])
        current = panel.locator(".memory-entry")
        expect(current).to_contain_text("回答长度")
        expect(current.locator("strong")).to_have_text("简短")
        expect(current.locator(".memory-evidence")).to_contain_text("我喜欢简短回答")
        expect(current.locator(".memory-date")).to_contain_text("年")
        expect(panel).not_to_contain_text("style.length")
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
        command(page, "你记错了，我喜欢详细回答")
        expect(current.locator("strong")).to_have_text("详细")
        command(page, "忘掉我的回答长度偏好")
        expect(current).to_have_count(0)
        panel.get_by_role("button", name="历史 · 2").click()
        expect(current).to_have_count(2)
        expect(current.filter(has_text="已更正").locator("strong")).to_have_text("简短")
        expect(current.filter(has_text="已撤回").locator("strong")).to_have_text("详细")
        expect(panel.get_by_role("button", name="置顶")).to_have_count(0)
        current.filter(has_text="已更正").get_by_role("button", name="删除这条记忆").click()
        page.click("#confirm-dialog button[value=cancel]")
        expect(current).to_have_count(2)
        current.filter(has_text="已更正").get_by_role("button", name="删除这条记忆").click()
        page.click("#confirm-dialog button[value=confirm]")
        expect(current).to_have_count(1)
        expect(current).to_contain_text("已撤回")
        expect(panel).not_to_contain_text("已更正")


def test_open_memory_panel_follows_edits_pins_and_disable_in_another_tab(site, chromium):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        first, second = context.new_page(), context.new_page()
        register_from_entrance(first, base, EMAIL)
        panel = open_memory(first, enable=True)
        second.goto(f"{base}/ask")
        other = open_memory(second)
        command(first, "请记住我在找工作")
        expect(other.locator(".memory-entry")).to_contain_text("找工作")
        with second.expect_response(lambda r: r.url.endswith("/pin")) as pinned:
            other.get_by_role("button", name="置顶", exact=True).click()
        assert pinned.value.request.headers["x-zhiming-session-epoch"]
        assert pinned.value.request.post_data_json["pinned"] is True
        expect(panel.locator(".memory-badge")).to_have_text("已置顶")
        panel.get_by_role("button", name="取消置顶").click()
        expect(other.locator(".memory-badge")).to_have_count(0)
        other.get_by_role("button", name="停用并保留").click()
        expect(panel).to_contain_text("长期记忆已关闭 · 1 条记忆")
        expect(panel.locator("#memory-command")).to_be_hidden()
        expect(panel.get_by_role("button", name="置顶")).to_have_count(0)
        expect(panel.get_by_role("button", name="删除这条记忆")).to_be_visible()


def test_spread_preference_respects_manual_and_in_progress_choices(site, chromium):
    base, _ = site
    with chromium.new_context(reduced_motion="reduce") as context:
        tarot, editor = context.new_page(), context.new_page()
        register_from_entrance(tarot, base, EMAIL)
        editor.goto(f"{base}/ask")
        panel = open_memory(editor, enable=True)
        selected = tarot.locator('[data-spread][aria-pressed="true"]')
        command(editor, "记住我喜欢单张牌")
        expect(selected).to_have_attribute("data-spread", "single")
        tarot.reload()
        expect(selected).to_have_attribute("data-spread", "single")
        tarot.click('[data-spread="three_card"]')
        command(editor, "记住我喜欢二选一牌阵")
        panel.get_by_role("button", name="历史 · 1").click()
        expect(panel.locator(".memory-entry")).to_contain_text("已取代")
        expect(selected).to_have_attribute("data-spread", "three_card")
        tarot.fill("#tarot-question", "看看近期的工作")
        tarot.click("#tarot-begin")
        pick(tarot, 2)
        command(editor, "记住我喜欢单张牌")
        expect(tarot.locator("#tarot-spread .is-picked")).to_have_count(1)
        expect(selected).to_have_attribute("data-spread", "three_card")
        tarot.click("#new-question")
        expect(selected).to_have_attribute("data-spread", "single")
        expect(tarot.locator("#tarot-spread .tarot-slot")).to_have_count(1)
        panel.get_by_role("button", name="停用并保留").click()
        expect(selected).to_have_attribute("data-spread", "three_card")
