"""Drive both history routes and the existing follow-up UI against isolated SQLite."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from agents.demo import DemoModel
from harness.models import ModelResponse
from harness.session import Session
from memory.render import RELATED_NOTE
from memory.store import Store
from tests.conftest import ScriptedModel
from tests.web.test_memory_ui import EMAIL, command, open_memory
from tests.web.test_web_browser import chromium as chromium
from tests.web.test_web_browser import expect, pick, register_from_entrance, response
from tests.web.test_web_browser import site as site

QUERY = "我上次抽到了什么牌？"
COMPARE = "这次和上次比怎么样？"
ANSWER = "上次抽到月亮逆位 [M1.tarot:pos1]。"


class Recorder(ScriptedModel):
    def __init__(self, *steps):
        super().__init__(steps)
        self.tools = []

    async def chat(self, messages, tools):
        self.tools.append([tool["function"]["name"] for tool in tools])
        return await super().chat(deepcopy(messages), tools)

    def results(self):
        return [
            json.loads(message["content"])
            for message in self.seen_messages[-1]
            if message["role"] == "tool"
        ]


@pytest.fixture
def signed_in(site, chromium):
    base, runtimes = site
    with chromium.new_context(reduced_motion="reduce") as context:
        page = context.new_page()
        register_from_entrance(page, base, EMAIL)
        open_memory(page, enable=True)
        page.keyboard.press("Escape")
        yield page, base, runtimes


def chat(page, action):
    with page.expect_response(lambda r: r.url.endswith("/api/chat")) as result:
        action()
    response = result.value
    assert response.ok, response.text()
    expect(page.locator("#chat-form")).to_have_attribute("aria-busy", "false")
    return response


def ask(page, text, *, top=False):
    page.fill("#tarot-question" if top else "#message", text)
    return chat(page, lambda: page.click("#tarot-begin" if top else "#send"))


def draw_one(page, text, index):
    page.click('[data-spread="single"]')
    page.fill("#tarot-question", text)
    page.click("#tarot-begin")
    expect(page.locator("#tarot-deck")).to_be_visible()
    return chat(page, lambda: pick(page, index)).json()


def first_reading(page):
    result = draw_one(page, "工作方面有什么提醒", 0)
    card = result["reading"]["tarot"]["cards"][0]
    assert card["name"] == "月亮" and card["reversed"]
    restart(page)
    return result["reading"]["reading_id"]


def restart(page):
    with page.expect_response(lambda r: r.url.endswith("/api/new")):
        page.click("#new-question")
    expect(page.locator("#tarot-begin")).to_be_enabled()
    expect(page.locator("#tarot-question")).to_have_value("")


def test_history_lookup_skips_every_feature_form_and_mood(signed_in):
    page, base, runtimes = signed_in
    # /ask is a landing page with a birth form and links, but no chat box.
    for feature in ("name", "daily", "dream", "bazi", "astro", "tarot"):
        page.goto(f"{base}/{feature}")
        expect(page.locator("#send")).to_be_enabled()
        if feature == "dream":
            page.locator("label.mood").filter(has_text="不安").click()
        elif feature == "name":
            page.fill("#name-surname", "赵")
        reply = ask(page, QUERY)
        body = reply.request.post_data_json
        assert body["history_only"] and body["message"] == body["raw_input"] == QUERY
        assert not {"birth", "spread", "picks", "reading_id"}.intersection(body)
        view = reply.json()
        assert "没" in view["messages"][-1]["text"] and "找" in view["messages"][-1]["text"]
        assert not view["reading"] and not view["tarot_round"] and view["history_total"] == 0
        if feature == "name":
            expect(page.locator("#name-surname")).to_have_value("赵")
    assert all(not rt.session.state.get("tarot_result") for rt in runtimes)
    expect(page.locator("#tarot-deck")).to_be_hidden()


def test_read_only_query_retries_bad_references_then_returns_original(signed_in, project):
    page, _, runtimes = signed_in
    original = first_reading(page)
    runtime = runtimes[-1]
    model = runtime.model = Recorder(
        response("recall", query=QUERY),
        response("peek_reading", reading_id="M1"),
        ModelResponse(text="上次抽到月亮逆位 [M99.tarot:pos1]。"),
        ModelResponse(text="上次抽到月亮逆位 [M1.tarot:pos2]。"),
        ModelResponse(text=ANSWER),
    )
    result = ask(page, QUERY, top=True).json()
    expect(page.locator("#tarot-deck")).to_be_hidden()
    expect(page.locator("#tarot-begin")).to_be_enabled()
    expect(page.locator("#messages")).to_be_in_viewport()
    assert result["messages"][-1]["text"] == ANSWER
    assert result["history_total"] == 1 and not result["reading"]
    assert not runtime.session.state.get("active_reading_id")
    assert len(model.seen_messages) == 5
    assert all(set(names) == {"recall", "peek_reading", "ask_user"} for names in model.tools)
    lookup, peek = model.results()
    assert lookup["data"]["items"][0]["item_id"] == original
    assert "月亮" not in str(lookup)
    assert "月亮 逆位" in peek["data"]["facts"]["tarot:pos1"]
    db = sqlite3.connect(project / "data/app.db")
    try:
        assert db.execute("SELECT count(*) FROM readings").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM reading_responses").fetchone()[0] == 0
        count, used = db.execute(
            "SELECT use_count,last_used_at FROM memory_usage WHERE item_id=?", (original,)
        ).fetchone()
        assert count == 1 and used
    finally:
        db.close()


def test_direct_fabrication_stops_after_three_attempts(signed_in):
    page, _, runtimes = signed_in
    model = runtimes[-1].model = Recorder(
        *(ModelResponse(text=f"上次抽到{card}正位。") for card in ("星星", "太阳", "月亮"))
    )
    result = ask(page, QUERY, top=True).json()
    assert len(model.seen_messages) == 3
    assert result["messages"][-1]["status"] == "retry_limit"
    assert "抽到月亮" not in str(result) and result["history_total"] == 0
    expect(page.locator("#tarot-deck")).to_be_hidden()


def comparison(summary):
    draft = DemoModel.submission(COMPARE, [{"ref_id": "R1", "reading": "月亮正位"}], "single", "")
    draft.update(summary=summary, memory_refs=["M1.tarot:pos1"])
    return response("submit_reading", **draft)


def test_comparison_corrects_swapped_orientations_and_binds_stable_id(signed_in, project):
    page, _, runtimes = signed_in
    original = first_reading(page)
    runtime = runtimes[-1]
    # The test server seeds the first deck with 42. Seed 43 puts the Moon
    # upright at position 7, opposite to its original reversed orientation.
    runtime.session.default_seed = 43
    correct = "这次抽到月亮正位。上次抽到月亮逆位 [M1.tarot:pos1]。"
    model = runtime.model = Recorder(
        response("start_reading", question=COMPARE),
        response("draw_tarot", spread="single", question=COMPARE),
        response("peek_reading", reading_id="M1"),
        comparison("这次抽到月亮逆位。上次抽到月亮正位 [M1.tarot:pos1]。"),
        comparison(correct),
    )
    result = draw_one(page, COMPARE, 7)
    assert result["messages"][-1]["status"] == "submit_reading", result["messages"][-1]
    start, draw, peek, refused = model.results()
    assert start["ok"] and draw["ok"] and peek["ok"]
    assert not refused["ok"] and refused["code"] == "validation_failed"
    assert not draw["data"]["cards"][0]["reversed"]
    assert "月亮 逆位" in peek["data"]["facts"]["tarot:pos1"]
    current = start["data"]["reading_id"]
    assert current == runtime.session.state["active_reading_id"] != original
    assert result["history_total"] == 2 and result["reading"]["reading_id"] == current
    notes = [
        m["content"]
        for m in model.seen_messages[1]
        if m["role"] == "system" and m["content"].startswith(RELATED_NOTE)
    ]
    assert len(notes) == 1 and original in notes[0] and "月亮" not in notes[0]
    db = sqlite3.connect(project / "data/app.db")
    try:
        saved = json.loads(
            db.execute(
                "SELECT output_json FROM readings WHERE reading_id=?", (current,)
            ).fetchone()[0]
        )
        assert saved["memory_refs"] == [
            {"kind": "reading", "record_id": original, "fact_id": "tarot:pos1"}
        ]
        assert "月亮正位" in saved["summary"] and "上次抽到月亮逆位" in saved["summary"]
        assert "M1" not in saved["summary"] and "逆位。" in saved["summary"]
        assert db.execute("SELECT count(*) FROM reading_responses").fetchone()[0] == 0
    finally:
        db.close()
    page.click("#flip-all")
    expect(page.locator("#reading-veil")).to_be_hidden()


def test_same_day_ambiguity_survives_reload_without_a_new_draw(signed_in):
    page, _, runtimes = signed_in
    first_reading(page)
    draw_one(page, "学习方面有什么提醒", 67)
    restart(page)
    runtime = runtimes[-1]
    model = runtime.model = Recorder(
        response("recall", query=QUERY),
        response("ask_user", question="请选择要查看的解读。"),
    )
    result = ask(page, "上次呢？", top=True).json()
    assert result["history_pending"]
    message = result["messages"][-1]
    assert (
        message["status"] == "ask_user" and "工作" in message["text"] and "学习" in message["text"]
    )
    assert model.results()[-1]["data"]["status"] == "ambiguous"
    page.reload()
    expect(page.locator("#tarot-begin")).to_be_enabled()
    runtime.model = DemoModel()
    choice = ask(page, "第一条", top=True)
    assert choice.request.post_data_json["history_only"]
    view = choice.json()
    assert not view["history_pending"] and view["history_total"] == 2
    assert "太阳" in view["messages"][-1]["text"] and not view["reading"]
    expect(page.locator("#tarot-deck")).to_be_hidden()


def test_explicit_followup_keeps_parent_and_is_searchable(signed_in):
    page, _, runtimes = signed_in
    original = first_reading(page)
    page.click("#open-history")
    page.click("#history-list .history-item")
    page.get_by_role("button", name="继续这份解读", exact=True).click()
    result = ask(page, "第一张牌具体什么意思？")
    assert result.request.post_data_json["reading_id"] == original
    reading = result.json()["reading"]
    assert reading["historical"] and reading["reading_id"] == original
    assert runtimes[-1].session.state["response_mode"] == "followup"
    (followup,) = reading["responses"]
    restart(page)
    model = runtimes[-1].model = Recorder(
        response("recall", query="第一张牌具体什么意思", kinds=["response"]),
        response("peek_reading", reading_id="M1"),
        ModelResponse(text=ANSWER),
    )
    result = ask(page, "查找我的追问记录，第一张牌具体什么意思？").json()
    lookup, peek = model.results()
    item = lookup["data"]["items"][0]
    assert item["item_id"] == followup["response_id"] and item["parent_id"] == original
    assert "月亮 逆位" in peek["data"]["facts"]["tarot:pos1"]
    assert result["messages"][-1]["text"] == ANSWER and not result["reading"]


def test_no_full_text_hit_still_finds_bazi_and_rejects_bad_pillars(signed_in, project):
    page, base, runtimes = signed_in
    session = Session(runtimes[-1].session.user_id)
    original = session.start_reading("合成四柱样本")
    session.state.update(
        kb_version="synthetic",
        calculations={"bazi_result": {"pillars": {"year": "乙丑", "day": "甲子"}}},
    )
    with closing(Store(project / "data/app.db")) as store:
        store.save_reading(
            session, {"question_type": "trait", "systems_used": ["bazi"], "summary": "合成样本"}
        )
        created = store.get_reading(session.user_id, original)["created_at"]
        assert not store.db.execute(
            "SELECT 1 FROM memory_fts WHERE memory_fts MATCH '鹤唳 OR 唳松 OR 松风'"
        ).fetchone()
    page.goto(f"{base}/bazi")
    expect(page.locator("#send")).to_be_enabled()
    day = datetime.fromisoformat(created).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    answer = "上次日柱为甲子 [M1.bazi:day_pillar]。"
    model = runtimes[-1].model = Recorder(
        response("recall", query="鹤唳松风", system="bazi"),
        response("recall", query="鹤唳松风", since=day, until=day),
        response("peek_reading", reading_id="M1"),
        ModelResponse(text="上次日柱为乙丑 [M1.bazi:day_pillar]。"),
        ModelResponse(text="上次年柱为甲子 [M1.bazi:day_pillar]。"),
        ModelResponse(text=answer),
    )
    result = ask(page, "查找之前的解读").json()
    assert result["messages"][-1]["text"] == answer and len(model.seen_messages) == 6
    structured, by_time, snapshot = model.results()
    assert structured["data"]["items"][0]["item_id"] == original
    assert by_time["data"]["items"][0]["item_id"] == original
    assert snapshot["data"]["facts"]["bazi:day_pillar"] == "日柱：甲子"
    assert result["history_total"] == 1 and result["chart"] is None


def test_pinned_followup_overrides_pending_choice_only_for_explicit_requests(signed_in):
    page, base, runtimes = signed_in
    original = first_reading(page)
    draw_one(page, "新的问题", 7)
    restart(page)
    pending = ask(page, QUERY, top=True).json()
    assert pending["history_pending"]
    page.click("#open-history")
    page.click("#history-list .history-item:has-text('工作方面')")
    page.get_by_role("button", name="继续这份解读", exact=True).click()
    followup = ask(page, "第一张牌具体是什么意思？").json()
    assert followup["followup_reading_id"] == original and not followup["history_pending"]
    assert len(followup["reading"]["responses"]) == 1
    # A subsequent lookup without reading_id is no longer a bound follow-up.
    result = page.request.post(
        f"{base}/api/chat",
        headers={
            "Origin": base,
            "X-Zhiming-Client": "web",
            "X-Zhiming-Session-Epoch": followup["session_epoch"],
        },
        data={
            "system": "tarot",
            "message": QUERY,
            "expected_generation": followup["memory_generation"],
        },
    )
    assert result.ok and result.json()["history_pending"]
    assert runtimes[-1].session.pinned_reading_id is None
    assert result.json()["reading"]["reading_id"] == original


def test_renewal_deletion_and_account_switch_invalidate_old_lookup(signed_in, project):
    page, base, runtimes = signed_in
    original = first_reading(page)
    session = runtimes[-1].session
    query = ask(page, QUERY, top=True)
    assert "月亮" in query.json()["messages"][-1]["text"]
    assert session.history.refs.viewed["M1"]["reading_id"] == original
    headers = {
        "Origin": base,
        "X-Zhiming-Client": "web",
        "X-Zhiming-Session-Epoch": query.json()["session_epoch"],
    }
    body = query.request.post_data_json
    panel = open_memory(page)
    panel.get_by_role("button", name="停用并保留").click()
    expect(panel).to_contain_text("长期记忆已关闭")
    assert not session.history.refs.items and "月亮 逆位" not in str(session.messages)
    page.keyboard.press("Escape")
    disabled = ask(page, QUERY, top=True).json()
    assert "长期记忆未开启" in disabled["messages"][-1]["text"]
    page.click("#open-history")
    page.click("#history-list .history-item")
    page.get_by_role("button", name="继续这份解读", exact=True).click()
    followed = ask(page, "第一张牌具体什么意思？").json()
    assert followed["reading"]["reading_id"] == original
    assert len(followed["reading"]["responses"]) == 1
    open_memory(page, enable=True)
    page.keyboard.press("Escape")
    stale = page.request.post(f"{base}/api/chat", headers=headers, data=body)
    assert stale.status == 409 and stale.json()["detail"]["code"] == "memory_changed"
    restart(page)
    fresh = ask(page, QUERY, top=True)
    assert "月亮" in fresh.json()["messages"][-1]["text"]
    session = runtimes[-1].session
    page.click("#open-history")
    page.click("#history-list .history-delete")
    with page.expect_response(lambda r: r.request.method == "DELETE") as deleted:
        page.click("#confirm-dialog button[value=confirm]")
    assert deleted.value.ok
    expect(page.locator("#history-list .history-item")).to_have_count(0)
    assert not session.history.refs.items and original not in str(session.messages)
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        for table in ("readings", "reading_responses", "memory_fts", "memory_usage"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    page.keyboard.press("Escape")
    page.reload()
    expect(page.locator("#tarot-begin")).to_be_enabled()
    empty = ask(page, QUERY, top=True)
    assert "没有找到" in empty.json()["messages"][-1]["text"]
    headers["X-Zhiming-Session-Epoch"] = empty.json()["session_epoch"]
    other = page.context.new_page()
    other.goto(f"{base}/tarot")
    expect(other.locator("#account-button")).to_have_text(EMAIL)
    other.click("#account-button")
    other.get_by_role("button", name="退出登录").click()
    other.wait_for_url(f"{base}/login")
    register_from_entrance(other, base, "other@example.org")
    old = page.request.post(f"{base}/api/chat", headers=headers, data=empty.request.post_data_json)
    assert old.status == 409 and old.json()["detail"]["code"] == "session_changed"
    assert not runtimes[-1].session.user_messages


def test_wrong_reading_id_and_position_are_rejected_even_with_valid_alias(signed_in):
    page, _, runtimes = signed_in
    original = first_reading(page)
    model = runtimes[-1].model = Recorder(
        response("recall", query=QUERY),
        response("peek_reading", reading_id="nonexistent"),
        response("peek_reading", reading_id="M1"),
        ModelResponse(text="上次第二张是月亮逆位 [M1.tarot:pos1]。"),
        ModelResponse(text="记录ID fakeId 上次是月亮逆位 [M1.tarot:pos1]。"),
    )
    view = ask(page, QUERY, top=True).json()
    # The wrong tool target and two unsupported claims share a three-error limit.
    assert view["messages"][-1]["status"] == "retry_limit" and len(model.seen_messages) == 5
    _, refused, peek = model.results()
    assert not refused["ok"] and peek["data"]["reading_id"] == original
    assert view["history_total"] == 1 and not view["reading"]


def test_dated_topic_does_not_use_an_unrelated_tarot_reading(signed_in, project):
    page, _, _ = signed_in
    rid = draw_one(page, "这段感情接下来会怎样？", 0)["reading"]["reading_id"]
    previous_month = datetime.now(ZoneInfo("Asia/Shanghai")).replace(day=1) - timedelta(days=1)
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        with db:
            db.execute(
                "UPDATE readings SET created_at=? WHERE reading_id=?",
                (previous_month.astimezone(UTC).isoformat(), rid),
            )
        for question in ("上次聊跳槽时抽到了什么牌？", "上个月聊跳槽时抽到了什么牌？"):
            restart(page)
            result = ask(page, question, top=True).json()
            assert result["messages"][-1]["text"] == "没有找到匹配的历史记录。"
            assert not db.execute("SELECT 1 FROM memory_usage").fetchone()
        restart(page)
        result = ask(page, "上个月的塔罗解读是什么？", top=True).json()
        assert "月亮 逆位" in result["messages"][-1]["text"]
        assert db.execute("SELECT item_id, use_count FROM memory_usage").fetchall() == [(rid, 1)]


def test_requested_second_card_cannot_be_answered_with_the_first(signed_in, project):
    page, _, runtimes = signed_in
    page.click('[data-spread="three_card"]')
    page.fill("#tarot-question", "工作有什么提醒？")
    page.click("#tarot-begin")
    expect(page.locator("#tarot-deck")).to_be_visible()
    source = chat(page, lambda: pick(page, 0, 67, 7)).json()["reading"]
    cards = source["tarot"]["cards"]
    assert [(c["name"], c["reversed"]) for c in cards] == [
        ("月亮", True),
        ("太阳", True),
        ("圣杯三", True),
    ]
    question = "我上次抽的第二张牌是什么？"
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        for answer, status in (
            ("上次抽到的是月亮逆位 [M1.tarot:pos1]", "retry_limit"),
            ("上次第二张是月亮逆位 [M1.tarot:pos1]", "retry_limit"),
            ("上次抽到的是太阳逆位 [M1.tarot:pos2]", "text"),
        ):
            restart(page)
            model = runtimes[-1].model = Recorder(
                response("recall", query=question),
                response("peek_reading", reading_id="M1"),
                *[ModelResponse(text=answer)] * 3,
            )
            view = ask(page, question, top=True).json()
            reply = view["messages"][-1]
            assert reply["status"] == status
            assert view["history_total"] == 1 and not view["reading"]
            if status == "retry_limit":
                assert len(model.seen_messages) == 5 and "月亮" not in reply["text"]
                assert not db.execute("SELECT 1 FROM memory_usage").fetchone()
            else:
                assert reply["text"] == answer
                assert db.execute("SELECT item_id, use_count FROM memory_usage").fetchall() == [
                    (source["reading_id"], 1)
                ]


def test_first_time_tarot_request_still_opens_the_deck(signed_in):
    page, _, _ = signed_in
    question = "我之前没抽过牌，想看看最近的工作运势。"
    sent = []
    page.on(
        "request", lambda r: sent.append(r.post_data_json) if r.url.endswith("/api/chat") else None
    )
    page.click('[data-spread="single"]')
    page.fill("#tarot-question", question)
    with page.expect_response(lambda r: r.url.endswith("/api/memory/intent")) as preflight:
        page.click("#tarot-begin")
    assert preflight.value.json() == {"is_command": False}
    expect(page.locator("#tarot-deck")).to_be_visible()
    assert not sent
    result = chat(page, lambda: pick(page, 0)).json()
    assert len(sent) == 1 and sent[0]["raw_input"] == question and not sent[0].get("history_only")
    assert result["history_total"] == 1 and result["reading"]["tarot"]["cards"]
    restart(page)
    page.fill("#tarot-question", "想看看最近的工作运势。")
    page.click("#tarot-begin")
    expect(page.locator("#tarot-deck")).to_be_visible()


def test_corrected_pin_never_reappears_through_recall_on_other_pages(signed_in, project):
    page, base, runtimes = signed_in
    panel = open_memory(page)
    command(page, "请记住我最近关注跳槽")
    panel.get_by_role("button", name="置顶", exact=True).click()
    expect(panel.locator(".memory-badge")).to_have_text("已置顶")
    page.keyboard.press("Escape")
    page.goto(f"{base}/name")
    expect(page.locator("#send")).to_be_enabled()
    corrected = ask(page, "你记错了，请记住我最近关注考研").json()
    assert corrected["messages"][-1]["status"] == "memory" and not corrected["reading"]
    page.goto(f"{base}/tarot")
    expect(page.locator("#tarot-begin")).to_be_enabled()
    restart(page)
    model = runtimes[-1].model = Recorder(
        response("start_reading", question="近期有什么提醒？"),
        response("ask_user", question="想进一步了解哪个方面？"),
    )
    result = draw_one(page, "近期有什么提醒？", 0)
    assert result["messages"][-1]["status"] == "ask_user"
    notes = [
        m["content"]
        for m in model.seen_messages[1]
        if m["role"] == "system" and m["content"].startswith(("核心记忆", RELATED_NOTE))
    ]
    assert "考研" in str(notes) and "跳槽" not in str(notes)
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        rows = db.execute("SELECT value, pinned, status FROM memory_facts").fetchall()
        assert set(rows) == {("跳槽", 0, "corrected"), ("考研", 1, "active")}
        assert not db.execute("SELECT 1 FROM memory_fts WHERE memory_fts MATCH '跳槽'").fetchone()


def test_previous_alias_skips_sibling_and_rejects_its_snapshot(signed_in, project):
    page, _, runtimes = signed_in
    wanted = draw_one(page, "上海跳槽合适吗", 0)["reading"]["reading_id"]
    restart(page)
    sibling = draw_one(page, "上海升职机会", 67)["reading"]["reading_id"]
    restart(page)
    model = runtimes[-1].model = Recorder(
        response("recall", query="升职"),
        response("peek_reading", reading_id=sibling),
        response("peek_reading", reading_id="M1"),
        ModelResponse(text=ANSWER),
    )
    reply = ask(page, "上次聊上海换工作时抽到了什么牌？", top=True)
    assert reply.request.post_data_json["history_only"]
    view = reply.json()
    assert not view["reading"] and view["history_total"] == 2
    assert view["messages"][-1]["text"] == ANSWER
    lookup, refused, peek = model.results()
    assert [r["item_id"] for r in lookup["data"]["items"]] == [wanted]
    assert not refused["ok"] and peek["data"]["reading_id"] == wanted
    expect(page.locator("#tarot-deck")).to_be_hidden()
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        assert db.execute("SELECT item_id,use_count FROM memory_usage").fetchall() == [(wanted, 1)]


def test_auto_topic_with_no_index_only_injects_related_locators(signed_in, project):
    page, _, runtimes = signed_in
    study = draw_one(page, "考研准备", 0)["reading"]["reading_id"]
    restart(page)
    distractor = draw_one(page, "求职准备", 67)["reading"]["reading_id"]
    restart(page)
    with closing(sqlite3.connect(project / "data/app.db")) as db, db:
        db.execute("DELETE FROM memory_fts")
    model = runtimes[-1].model = Recorder(
        response("start_reading", question="最近的学业如何？", systems=["tarot"]),
        response("ask_user", question="具体想了解哪方面？"),
    )
    result = draw_one(page, "最近的学业如何？", 0)
    assert result["messages"][-1]["status"] == "ask_user"
    (note,) = [
        m["content"]
        for m in model.seen_messages[1]
        if m["role"] == "system" and m["content"].startswith(RELATED_NOTE)
    ]
    assert study in note and distractor not in note
    assert "月亮" not in note and "逆位" not in note and "研究生考试" not in note


def test_date_and_alias_respect_city_and_preserve_empty_result(signed_in, project):
    page, _, _ = signed_in
    rid = draw_one(page, "上海跳槽", 0)["reading"]["reading_id"]
    prior = datetime.now(ZoneInfo("Asia/Shanghai")).replace(day=1) - timedelta(days=2)
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        with db:
            db.execute(
                "UPDATE readings SET created_at=? WHERE reading_id=?",
                (prior.astimezone(UTC).isoformat(), rid),
            )
        restart(page)
        miss = ask(page, "上个月聊北京换工作时抽到了什么牌？", top=True).json()
        assert miss["messages"][-1]["text"] == "没有找到匹配的历史记录。"
        assert not db.execute("SELECT 1 FROM memory_usage").fetchone()
        restart(page)
        found = ask(page, "上个月聊上海换工作时抽到了什么牌？", top=True).json()
        assert "月亮 逆位" in found["messages"][-1]["text"]
        assert db.execute("SELECT item_id,use_count FROM memory_usage").fetchall() == [(rid, 1)]


def test_city_scope_on_history_punctuation_does_not_charge_wrong_record(signed_in, project):
    page, _, runtimes = signed_in
    target = draw_one(page, "上海跳槽合适吗", 0)["reading"]["reading_id"]
    restart(page)
    draw_one(page, "上海升职机会", 67)
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        for query in (
            "上次聊北京换工作时抽到了什么牌？",
            "上次聊北京换工作，抽到了什么牌？",
            "上次聊北京换工作的牌面是什么？",
        ):
            restart(page)
            reply = ask(page, query, top=True)
            assert reply.request.post_data_json["history_only"]
            view = reply.json()
            assert view["messages"][-1]["text"] == "没有找到匹配的历史记录。"
            assert not view["reading"] and view["history_total"] == 2
            assert not db.execute("SELECT 1 FROM memory_usage").fetchone()
        restart(page)
        model = runtimes[-1].model = Recorder(
            response("recall", query="上海跳槽"),
            ModelResponse(text="没有找到匹配的历史记录。"),
        )
        ask(page, "上次聊北京换工作，抽到了什么牌？", top=True)
        assert model.results()[0]["data"]["status"] == "not_found"
        assert not db.execute("SELECT 1 FROM memory_usage").fetchone()
        restart(page)
        runtimes[-1].model = DemoModel()
        found = ask(page, "上次聊上海换工作的牌面是什么？", top=True).json()
        assert "月亮 逆位" in found["messages"][-1]["text"]
        assert db.execute("SELECT item_id,use_count FROM memory_usage").fetchall() == [(target, 1)]


def test_exam_terms_restore_original_and_alias_without_losing_broad_choice(signed_in, project):
    page, _, _ = signed_in
    grad = draw_one(page, "我准备考研", 0)["reading"]["reading_id"]
    restart(page)
    civil = draw_one(page, "我准备考公", 67)["reading"]["reading_id"]
    for subject, card in (("考研", "月亮"), ("研究生考试", "月亮"), ("考公", "太阳")):
        restart(page)
        view = ask(page, f"上次聊{subject}时抽到了什么牌？", top=True).json()
        assert card + " 逆位" in view["messages"][-1]["text"]
        assert not view["reading"] and view["history_total"] == 2
    restart(page)
    view = ask(page, "上次聊学业时抽到了什么牌？", top=True).json()
    assert view["history_pending"] and view["messages"][-1]["status"] == "ask_user"
    assert all(s in view["messages"][-1]["text"] for s in ["我准备考研", "我准备考公"])
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        assert dict(db.execute("SELECT item_id,use_count FROM memory_usage")) == {grad: 2, civil: 1}


@pytest.mark.parametrize("clear_fts", [False, True])
def test_exam_terms_model_context_excludes_other_exam(signed_in, project, clear_fts):
    page, _, runtimes = signed_in
    grad = draw_one(page, "考研如何复习", 0)["reading"]["reading_id"]
    restart(page)
    civil = draw_one(page, "我准备考公", 67)["reading"]["reading_id"]
    restart(page)
    if clear_fts:
        with closing(sqlite3.connect(project / "data/app.db")) as db, db:
            db.execute("DELETE FROM memory_fts")
    q = "我准备考研"
    model = runtimes[-1].model = Recorder(
        response("start_reading", question=q, systems=["tarot"]),
        response("ask_user", question="还想了解什么？"),
    )
    draw_one(page, q, 7)
    (note,) = [
        m["content"]
        for m in model.seen_messages[1]
        if m["role"] == "system" and m["content"].startswith(RELATED_NOTE)
    ]
    assert grad in note and civil not in note and "考公" not in note
