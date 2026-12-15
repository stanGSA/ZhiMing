"""Guard, model-boundary and transaction regressions on synthetic accounts."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from agents.demo import DemoModel
from agents.reviewer import ReviewerService
from harness.context import compact_context
from harness.models import ModelResponse
from harness.refs import MemoryRefs
from memory.intent import history_intent, history_system
from memory.recall import NO_MATCH
from memory.render import CORE_LIMIT, RELATED_LIMIT, RELATED_NOTE, related_note
from plugins.tarot.draw import draw_tarot
from tests.agents.test_multi_agent import call, respond, tool_results
from tests.agents.test_specialist_state_recovery import invoke
from tests.test_memory_retrieval import reading, response
from tests.test_memory_tools import WORK, send
from tests.test_memory_tools import account as account

QUERY = "我上次抽到了什么牌？"
COMPARE = "这次和上次比怎么样？"
FACT = "上次抽到月亮逆位[M1.tarot:pos1]。"


@pytest.mark.parametrize(
    "text",
    [
        "我昨天梦见掉牙，是什么意思？",
        "1990年1月1日出生，我的八字日柱是什么？",
        "上次面试失利，这次能过吗？",
        "上次面试结果不好，这次能过吗？",
        "上次考试结果不理想，帮我抽张牌看看。",
        "请帮我排一下2027年的流年，事业会有什么变化？",
        "忘记带准考证，跑到考场才发现，最后没能参加考试。",
        "我上个月失业了，现在适合找工作吗？",
        "上次面试失利，我还在找工作，如何调整？",
        "这次说简单点",
        "上次没考过，重新抽牌看看",
        "我上次梦见自己忘记带准考证，这个梦意味着什么？",
        "上次面试失败，想用塔罗看看下一步",
        "合成记录",
        "旧记录的工作状态",
        "请解读2027年的八字大运",
        "我之前没抽过牌，想看看最近的工作运势。",
        "我以前没抽过牌，想看看最近的工作运势。",
        "我从来没抽过牌，想看看最近的工作运势。",
        "我之前没有算过，想看看最近的工作运势。",
        "以前没有抽过塔罗牌，今天想试试。",
        "我之前从未抽过牌，想问问最近的工作状况",
    ],
)
def test_new_question_not_historical(text):
    assert history_intent(text) == ""


@pytest.mark.parametrize(
    "text",
    [
        QUERY,
        "上次",
        "上次呢？",
        "上次的结果是什么？",
        "上周抽到什么牌？",
        "昨天的抽牌结果如何",
        "上个月我抽到了哪张？",
        "上个月的塔罗解读是什么？",
        "想看看上次抽到的牌，现在不要重抽。",
        "查询之前的星盘",
        "查找我的追问记录",
        "上次问跳槽时抽到了什么牌",
        "上次的日柱是什么",
        "我那次的姓名分析结果",
        "我之前有没有抽过牌？",
        "我之前有没有抽过牌，帮我查一下。",
        "我之前没抽过牌吗？",
        "我以前没抽过牌，但上次的八字日柱是什么？",
        "上个月聊跳槽时抽到了什么牌？",
    ],
)
def test_history_question(text):
    assert history_intent(text) == "query"


def test_first_time_preamble_does_not_choose_the_domain_of_a_later_query():
    assert history_system("我以前没抽过牌，但上次的八字日柱是什么？") == "bazi"


@pytest.mark.parametrize("text", [COMPARE, "今天的抽牌跟上次比怎么样？", "这次和之前有什么不同？"])
def test_compare(text):
    assert history_intent(text) == "compare"


def step(name, **args):
    return respond(call(name, **args))


def draft(summary, **changes):
    return step(
        "submit_reading",
        question_type="tarot",
        summary=summary,
        evidence=[{"ref_id": "R1"}],
        **changes,
    )


def test_budget_skips_whole_entries_and_does_not_number_unsent_data():
    refs = MemoryRefs()
    huge = {
        "kind": "episode",
        "item_id": "huge",
        "created_at": "today",
        "reading_ids": ["w" * 5000],
        "response_ids": [],
    }
    rows = [
        dict(
            kind="reading",
            item_id=str(i),
            question="问" * 250 + "private",
            systems=["tarot"],
            created_at="today",
            output_json="secret",
        )
        for i in range(10)
    ]
    note = related_note([huge, *rows], refs)
    assert len(note) <= RELATED_LIMIT
    assert "secret" not in note and "private" not in note
    assert {json.loads(line)["ref"] for line in note.splitlines()[1:]} == set(refs.items)
    assert refs.items["M1"]["item_id"] == "0" and len(refs.items) < len(rows)


async def test_peek_is_read_only_and_search_runs_once(account, monkeypatch):
    open_rt, _, uid = account
    rt = open_rt()
    s = rt.session
    reading(rt.store, uid, "prior", at=datetime.now(UTC))
    s.append_user(COMPARE)
    s.history.begin(s, COMPARE, 1, None)
    find = s.history.retriever.search
    calls = []

    def counted(*args, **kwargs):
        calls.append(kwargs)
        return find(*args, **kwargs)

    monkeypatch.setattr(s.history.retriever, "search", counted)
    opening = {t["function"]["name"] for t in rt.registry.schemas(s)}
    assert opening == {"start_reading"}
    opened = await invoke(rt, "start_reading", question=COMPARE, systems=["tarot"])
    assert opened.ok
    available = {t["function"]["name"] for t in rt.registry.schemas(s)}
    assert "draw_tarot" in available
    assert available.isdisjoint({"recall", "peek_reading", "read_reading"})
    assert len(s.messages[2]["content"]) <= CORE_LIMIT
    note = s.messages[3]["content"]
    assert note.startswith(RELATED_NOTE) and "prior" in note and "当时的解释" not in note
    compact_context(s, rt.registry, force=True)
    assert s.messages[3]["content"] == note
    assert (await invoke(rt, "draw_tarot", spread="single", question=COMPARE)).ok
    available = {t["function"]["name"] for t in rt.registry.schemas(s)}
    assert "peek_reading" in available and "read_reading" not in available
    s.cache["marker"] = "keep"
    original = deepcopy((s.state, s.cache, s.history.refs.items))
    for ident in ("M1", "prior"):
        peek = await invoke(rt, "peek_reading", reading_id=ident)
        assert peek.ok and "月亮 逆位 [M1.tarot:pos1]" in peek.data["snapshot"]
        assert peek.data["interpretation"] == "当时的解释"
        assert (s.state, s.cache, s.history.refs.items) == original
    assert len(calls) == 1 and calls[0]["automatic"]
    assert not (await invoke(rt, "read_reading", reading_id="prior")).ok
    assert not rt.store.db.execute("SELECT * FROM memory_usage").fetchall()


async def test_card_lookup_retries_a_citation_attached_to_explanation(account, scripted_model):
    open_rt, _, uid = account
    rt = open_rt()
    reading(rt.store, uid, "previous")
    snapshot = "第1张：月亮 逆位 [M1.tarot:pos1]"
    rt.model = scripted_model(
        [
            step("recall", query=QUERY),
            step("peek_reading", reading_id="M1"),
            ModelResponse(text=snapshot + "。当时的建议是先梳理现状[M1.tarot:pos1]。"),
            ModelResponse(text=snapshot),
        ]
    )
    result = await send(rt, QUERY)
    assert result.status == "text" and result.text == snapshot
    messages = rt.model.seen_messages[-1]
    viewed = tool_results(messages)[-1]["data"]
    assert viewed["snapshot"] == snapshot and "逐行照抄 snapshot" in viewed["note"]
    assert "逐行照抄 snapshot" in messages[-1]["content"]
    assert rt.store.db.execute("SELECT use_count FROM memory_usage").fetchone()[0] == 1


async def test_patch_uses_original_draft_and_checks_every_field_before_accounting(
    account, scripted_model
):
    open_rt, _, uid = account
    rt = open_rt()
    reading(rt.store, uid, "prior")
    rt.session.default_seed = 43
    rt.session.choose_picks((7,))
    rt.model = scripted_model(
        [
            step("start_reading", question=COMPARE, systems=["tarot"]),
            step("draw_tarot", spread="single", question=COMPARE),
            step("peek_reading", reading_id="M1"),
            draft(FACT, closing="上次抽到月亮正位[M1.tarot:pos1]。"),
            step("patch_reading", closing=FACT, memory_refs=["M2.tarot:pos1"]),
            step("patch_reading", memory_refs=["M1.tarot:pos1"], summary="这次月亮正位。" + FACT),
        ]
    )
    result = await send(rt, COMPARE)
    assert result.status == "submit_reading", rt.session.messages[-4:]
    assert [r["code"] for r in tool_results(rt.model.seen_messages[-1])[-2:]] == [
        "validation_failed"
    ] * 2
    record = rt.store.get_reading(uid, result.data["reading_id"])["output_json"]
    assert record["memory_refs"] == [
        {"kind": "reading", "record_id": "prior", "fact_id": "tarot:pos1"}
    ]
    assert "M1" not in str(record)
    assert (
        rt.store.db.execute("SELECT use_count FROM memory_usage WHERE item_id='prior'").fetchone()[
            0
        ]
        == 1
    )


async def test_wrong_path_and_forged_text_share_stop_loss_and_logs_are_private(
    account, scripted_model
):
    open_rt, _, uid = account
    rt = open_rt()
    reading(rt.store, uid, "prior", question="保密问题")
    rt.model = scripted_model(
        [
            step("start_reading", question="不应该开启的新回合"),
            step("recall", query="原样转发的私密内容"),
            step("peek_reading", reading_id="M1"),
            step("ask_user", question="上次太阳正位[M1.tarot:pos1]，对不对？"),
            ModelResponse(text="上次月亮逆位[M1.tarot:pos9]。"),
        ]
    )
    outcome = await send(rt, QUERY)
    assert outcome.status == "retry_limit"
    assert len(rt.model.seen_messages) == 5
    assert not rt.session.state.get("active_reading_id")
    assert rt.store.db.execute("SELECT count(*) FROM memory_usage").fetchone()[0] == 0
    trace = next(rt.tracer.user_dir(uid).glob("*.jsonl")).read_text(encoding="utf8")
    assert "text_rejected" in trace
    for token in ("保密问题", "私密内容", "上次太阳", "当时的解释", "月亮", "新回合", "M1"):
        assert token not in trace


async def test_recalled_facts_never_reach_specialist_or_reviewer_traces(account, scripted_model):
    open_rt, _, uid = account
    rt = open_rt("multi")
    s = rt.session
    reading(rt.store, uid, "prior", question="未公开的私密问题", at=datetime.now(UTC))
    s.append_user("工作发展如何？")
    s.history.begin(s, s.user_messages[-1], 1, None)
    assert (await invoke(rt, "start_reading", question="工作发展如何？", systems=["tarot"])).ok
    assert "未公开" in str(s.messages)
    for phrase in ("未公开的私密问题", "M1", "以前抽到月亮逆位", "当时的解释"):
        assert not (await invoke(rt, "consult_specialist", system="tarot", sub_question=phrase)).ok
    assert not rt.model.seen_messages
    rt.model.responses = iter([ModelResponse(usage_available=False)])
    assert (
        await invoke(rt, "consult_specialist", system="tarot", sub_question="工作发展如何？")
    ).ok
    assert "未公开" not in str(rt.model.seen_messages[-1]) and RELATED_NOTE not in str(
        rt.model.seen_messages[-1]
    )
    reviewer = ReviewerService(rt.model, rt.tracer, {}, {})
    reviewer.model = scripted_model(
        [step("submit_review", verdict="pass_with_notes", notes=["未公开的私密问题"], issues=[])]
    )
    result = await reviewer.review(
        s, {"draft": {"summary": "未公开的私密问题", "body": "原记录"}, "signal_table": {}}, 1
    )
    assert result["notes"] == ["未公开的私密问题"]
    assert all(
        "未公开" not in p.read_text(encoding="utf8")
        for p in rt.tracer.user_dir(uid).glob("*.jsonl")
    )


async def test_semantic_fact_is_counted_only_after_supported_citation(account, scripted_model):
    open_rt, _, uid = account
    rt = open_rt()
    await send(rt, WORK)
    old = rt.store.memory.active_facts(uid)[0]
    rt.model = scripted_model(
        [
            step("recall", query="找工作", kinds=["fact"]),
            ModelResponse(text="你说过已经离职[M1]。"),
            ModelResponse(text="你说过你在找工作[M1]。"),
        ]
    )
    answer = await send(rt, "我之前说过什么？")
    assert answer.status == "text" and "找工作" in answer.text
    new = rt.store.memory.active_facts(uid)[0]
    assert new["use_count"] == 1 and new["last_used_at"]
    assert old["expires_at"] == new["expires_at"] and old["confirmed_at"] == new["confirmed_at"]
    assert (await send(rt, "请忘掉我在找工作")).data["op"] == "RETRACT"
    assert not rt.session.history.refs.items
    assert "在找工作" not in str(rt.session.messages)


async def test_past_date_binds_user_scope_even_if_model_asks_for_another_system(
    account, scripted_model
):
    open_rt, _, uid = account
    rt = open_rt()
    reading(rt.store, uid, "yesterday", at=datetime.now(UTC) - timedelta(days=1))
    reading(rt.store, uid, "last-week", at=datetime.now(UTC) - timedelta(days=7))
    rt.model = scripted_model(
        [
            step("recall", query="最近", system="bazi", since="2000-01-01"),
            step("peek_reading", reading_id="last-week"),
            step("peek_reading", reading_id="M1"),
            ModelResponse(text=FACT),
        ]
    )
    assert (await send(rt, "查一下昨天的塔罗记录")).status == "text"
    lookup, denied, old = tool_results(rt.model.seen_messages[-1])
    assert [r["item_id"] for r in lookup["data"]["items"]] == ["yesterday"]
    assert not denied["ok"] and old["data"]["reading_id"] == "yesterday"


async def test_monthly_topic_survives_rewritten_model_query(account, scripted_model):
    open_rt, _, uid = account
    rt = open_rt()
    prior = datetime.now(ZoneInfo("Asia/Shanghai")).replace(day=1) - timedelta(days=10)
    reading(rt.store, uid, "love", question="感情", at=prior)
    reading(rt.store, uid, "work", question="想跳槽", at=prior)
    older = reading(rt.store, uid, "older", question="跳槽", at=prior - timedelta(days=32))
    reply = response(rt.store, older)
    with rt.store.db:
        rt.store.db.execute(
            "UPDATE reading_responses SET created_at=? WHERE response_id=?",
            (prior.isoformat(), reply),
        )
    rt.model = scripted_model(
        [
            step("recall", query="塔罗 感情", since="2000-01-01", kinds=["response"]),
            step("peek_reading", reading_id="love"),
            step("peek_reading", reading_id="M1"),
            ModelResponse(text=FACT),
        ]
    )
    assert (await send(rt, "上个月聊跳槽时抽到了什么牌？")).status == "text"
    result, refused, viewed = tool_results(rt.model.seen_messages[-1])
    assert [row["item_id"] for row in result["data"]["items"]] == ["work"]
    assert not refused["ok"] and viewed["data"]["reading_id"] == "work"
    assert rt.store.db.execute("SELECT item_id FROM memory_usage").fetchone()[0] == "work"


@pytest.mark.parametrize("position", ["第二张牌", "第2张牌", "第 ２ 张牌", "2号位", "牌位二"])
async def test_requested_position_requires_matching_fact_before_usage(
    account, scripted_model, position
):
    open_rt, _, uid = account
    rt = open_rt()
    reading(rt.store, uid, "spread", tarot=draw_tarot("three_card", "求职机会", 42, [0, 67, 7]))
    correct = "上次抽到的是太阳逆位 [M1.tarot:pos2]"
    rt.model = scripted_model(
        [
            step("recall", query="第一张牌"),
            step("peek_reading", reading_id="M1"),
            ModelResponse(text=FACT),
            ModelResponse(text=correct),
        ]
    )
    result = await send(rt, f"我上次抽的{position}是什么？")
    assert result.text == correct and len(rt.model.seen_messages) == 4
    assert rt.store.db.execute("SELECT use_count FROM memory_usage").fetchone()[0] == 1


@pytest.mark.parametrize("kinds", [["response"], ["fact"]])
async def test_previous_question_cannot_be_redirected_by_model_filters(
    account, scripted_model, kinds
):
    open_rt, _, uid = account
    rt = open_rt()
    today = datetime.now(UTC)
    response(rt.store, reading(rt.store, uid, "older", at=today - timedelta(days=1)))
    reading(rt.store, uid, "newest", at=today)
    rt.model = scripted_model(
        [
            step("recall", query="旧追问", kinds=kinds, system="bazi"),
            step("peek_reading", reading_id="M1"),
            ModelResponse(text=FACT),
        ]
    )
    assert (await send(rt, QUERY)).status == "text"
    lookup, view = tool_results(rt.model.seen_messages[-1])
    assert [r["item_id"] for r in lookup["data"]["items"]] == ["newest"]
    assert view["data"]["reading_id"] == "newest"


@pytest.mark.parametrize("question", ["昨天抽到了什么牌？", "上次呢？"])
async def test_single_day_and_short_lookup_list_all_ties_before_peek(account, question):
    open_rt, _, uid = account
    rt = open_rt()
    yesterday = datetime.now(UTC) - timedelta(days=1)
    for key in ("甲乙", "丙丁", "戊己"):
        reading(rt.store, uid, key, question=key, at=yesterday)
    rt.session.history_system = "tarot"
    rt.model = DemoModel()
    result = await send(rt, question)
    assert result.status == "ask_user" and all(
        key in result.text for key in ("甲乙", "丙丁", "戊己")
    )
    assert not rt.session.history.refs.viewed
    assert (await send(rt, "第二条")).status == "text"
    assert rt.store.db.execute("SELECT count(*) FROM memory_usage").fetchone()[0] == 1


async def test_local_chat_explains_current_draw_without_account_history(runtime):
    runtime.model = DemoModel("single")
    first = await runtime.turn("工作方面有什么提醒")
    assert first.status == "submit_reading"
    answer = await runtime.turn("上次抽到的牌是什么意思？")
    assert answer.status == "submit_reading"
    assert answer.data["reading_id"] == first.data["reading_id"] and answer.data["response_id"]
    assert runtime.session.state["response_mode"] == "followup"
    assert not runtime.session.history.refs.items


async def test_consent_race_after_snapshot_exits_without_answer_or_count(account):
    open_rt, accounts, uid = account
    rt = open_rt()
    reading(rt.store, uid, "private")

    class Revoke:
        calls = 0

        async def chat(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return step("recall", query=QUERY)
            if self.calls == 2:
                return step("peek_reading", reading_id="M1")
            accounts.set_memory_enabled(uid, False)
            accounts.set_memory_enabled(uid, True)
            return ModelResponse(text=FACT)

    rt.model = Revoke()
    result = await send(rt, QUERY)
    assert result.status == "context_changed" and "月亮" not in result.text
    assert not rt.session.history.refs.items and not rt.session.history.refs.viewed
    assert not rt.session.allow_history_recall
    assert "private" not in str(rt.session.messages[1:])
    assert not rt.store.db.execute("SELECT * FROM memory_usage").fetchall()
    assert not (await invoke(rt, "peek_reading", reading_id="M1")).ok


async def test_scripted_comparison_cannot_bypass_computation_with_plain_text(
    account, scripted_model
):
    open_rt, _, uid = account
    rt = open_rt()
    rt.model = scripted_model([ModelResponse(text="这次更适合行动。")] * 3)
    assert (await send(rt, COMPARE)).status == "retry_limit"
    assert not rt.store.recent_readings(uid)


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_offline_comparison_and_disambiguation_never_redraw(account, ambiguous):
    open_rt, _, uid = account
    rt = open_rt()
    previous = datetime.now(UTC) - timedelta(days=1)
    reading(rt.store, uid, "first", at=previous)
    if ambiguous:
        reading(rt.store, uid, "second", question="学习", at=previous)
    rt.model = DemoModel("single")
    s = rt.session
    s.history_system = "tarot"
    s.default_seed = 43
    s.choose_picks((7,))
    result = await send(rt, "今天的抽牌跟上次比怎么样？")
    rid = s.state["active_reading_id"]
    if ambiguous:
        assert result.status == "ask_user"
        assert (await send(rt, "99")).status == "ask_user"
        result = await send(rt, "看第二个吧")
    assert result.status == "submit_reading", s.messages[-4:]
    assert result.data["reading_id"] == rid
    assert result.data["reading"]["memory_refs"][0]["record_id"] == "first"
    assert "上次" in result.text and "月亮" in result.text
    assert not s.state["tarot_result"]["cards"][0]["reversed"]


async def test_no_history_and_no_prior_alias_reuse(account, scripted_model):
    open_rt, _, uid = account
    rt = open_rt()
    rt.session.messages.append({"role": "assistant", "content": "上一轮普通寒暄"})
    rt.model = DemoModel()
    assert (await send(rt, QUERY)).text == NO_MATCH
    reading(rt.store, uid, "old")
    assert "月亮" in (await send(rt, QUERY)).text
    rt.model = scripted_model([ModelResponse(text=FACT)] * 3)
    assert (await send(rt, "继续")).status == "retry_limit"
    assert "月亮" not in str(rt.model.seen_messages[0][1:])
    assert "上一轮普通寒暄" in str(rt.model.seen_messages[0])
    assert rt.store.db.execute("SELECT use_count FROM memory_usage").fetchone()[0] == 1
