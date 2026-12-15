"""Observe the specialist model's complete prompt, including its JSON request."""

import pytest

from agents.schemas import ConsultInput
from harness.context import compact_context
from harness.models import ModelResponse
from tests.agents.test_multi_agent import brief
from tests.agents.test_specialist_state_recovery import invoke
from tests.test_memory_tools import BRIEF, SINGLE, WORK, send
from tests.test_memory_tools import account as account


@pytest.fixture
def specialist(account):
    reopen, _, _ = account
    rt = reopen("multi")
    # End each run at its first model request. No external provider or calculation.
    rt.model.responses = iter([ModelResponse(usage_available=False) for _ in range(6)])
    return rt


async def pin_work(rt):
    result = await send(rt, WORK)
    assert rt.store.memory.set_pinned(rt.session.user_id, result.data["fact_id"], True, 1)
    rt.refresh_memory(include_recent=True)


async def test_model_and_compaction_use_opening_input_instead_of_the_plan(specialist):
    rt = specialist
    await pin_work(rt)
    await send(rt, BRIEF)
    await send(rt, SINGLE)
    session = rt.session
    session.append_user("旧话题", raw_input="旧话题", memory_generation=1)
    raw = "感情方面，有什么值得注意的？"
    composed = raw + "\n我选择的牌阵为：单张牌。"
    session.append_user(composed, raw_input=raw, memory_generation=1)
    assert (await invoke(rt, "start_reading", question="我在找工作，感情如何？")).ok
    session.append_user("只看年底之前", raw_input="只看年底之前", memory_generation=1)

    for system, sub in [("bazi", "分析年底之前的感情走向"), ("tarot", composed)]:
        result = await invoke(rt, "consult_specialist", system=system, sub_question=sub)
        assert result.ok
        messages = rt.model.seen_messages[-1]
        assert brief(messages)["original_question"] == raw
        assert brief(messages)["sub_question"] == (sub if system == "bazi" else raw)
        assert ("默认牌阵为 single" in str(messages)) == (system == "tarot")
        for token in ("旧话题", "我选择的牌阵", "在找工作", "style.length", "brief"):
            assert token not in str(messages)

    service = rt.registry.tools["consult_specialist"].handler.__self__
    spec = service.specs["bazi"]
    child = service.spawn(spec, ConsultInput(system="bazi", sub_question="感情"), session)
    compact_context(child, spec.registry, force=True)
    assert raw in str(child.messages)
    assert "在找工作" not in str(child.messages)
    assert not child.core_facts and not child.raw_inputs


async def test_model_cannot_append_unrelated_memory_or_external_calculations(specialist):
    rt = specialist
    await pin_work(rt)
    await send(rt, BRIEF)
    await send(rt, SINGLE)
    raw = "我的感情如何？"
    rt.session.append_user(raw, raw_input=raw, memory_generation=1)
    assert (await invoke(rt, "start_reading", question="感情")).ok
    for sub in (
        "上次聊过跳槽，这次看感情",
        "结合用户目前在找工作，看感情",
        "按用户偏好简短回答",
        "请用简洁的语气回复用户",
        "按 style.length=brief 回答",
        "用户默认牌阵为 single",
        "结合用户喜欢的单张牌分析",
        "结合月亮逆位看感情",
        "参考日柱甲子看感情",
        "参考太阳落白羊座看感情",
    ):
        result = await invoke(rt, "consult_specialist", system="bazi", sub_question=sub)
        assert result.code == "validation_failed", sub
        assert sub not in result.error
    assert not rt.model.seen_messages


async def test_current_question_can_itself_name_a_past_event_or_a_saved_fact(specialist):
    rt = specialist
    await pin_work(rt)
    raw = "上次面试失利，目前我还在找工作，如何调整？"
    rt.session.append_user(raw, raw_input=raw, memory_generation=1)
    assert (await invoke(rt, "start_reading", question="求职建议")).ok
    sub = "用户在找工作，分析上次面试后的调整方向"
    assert (await invoke(rt, "consult_specialist", system="bazi", sub_question=sub)).ok
    assert brief(rt.model.seen_messages[-1])["original_question"] == raw
    assert brief(rt.model.seen_messages[-1])["sub_question"] == sub


async def test_question_is_not_conflated_with_a_preference_or_a_form(specialist):
    rt = specialist
    await send(rt, BRIEF)
    await send(rt, SINGLE)
    raw = "我喜欢读书，希望看看兴趣和职业的关系"
    composed = "我的姓名是“示例”\n" + raw
    rt.session.append_user(composed, raw_input=raw, memory_generation=1)
    assert (await invoke(rt, "start_reading", question="职业方向")).ok
    rt.session.state["bazi_result"] = {"pillars": {"day": "甲子"}, "time_known": True}
    for sub in (composed, "用户喜欢读书，简单分析工作方向", "结合日柱甲子与单张牌的象征分析"):
        assert (await invoke(rt, "consult_specialist", system="bazi", sub_question=sub)).ok
        message = brief(rt.model.seen_messages[-1])
        assert message["original_question"] == raw
        assert message["sub_question"] == (raw if sub == composed else sub)


async def test_inactive_memory_keeps_the_existing_question_contract(specialist):
    rt = specialist
    rt.refresh_memory(include_recent=False)
    rt.session.append_user("换个角度看看")
    assert (await invoke(rt, "start_reading", question="工作建议")).ok
    sub = "上次面试失利，想换个角度看看"
    assert (await invoke(rt, "consult_specialist", system="bazi", sub_question=sub)).ok
    assert brief(rt.model.seen_messages[-1])["original_question"] == "工作建议"
