"""Exercise the server-planned memory tools with a real registry and isolated accounts."""

import json
from contextlib import ExitStack, closing

import pytest

from agents.schemas import ConsultInput
from app import create_runtime
from common.schemas import StartInput
from harness.context import compact_context
from harness.guard import Guard
from harness.models import ModelResponse, ToolCall
from memory.accounts import AccountStore
from memory.render import CORE_LIMIT, MEMORY_NOTE, core_note

BRIEF = "请记住我喜欢简短回答"
SINGLE = "记住我喜欢塔罗单张牌"
WORK = "请记住我在找工作"
FORGET = "忘掉我的回答长度偏好"


@pytest.fixture
def account(project, scripted_model):
    with ExitStack() as stack:
        store = stack.enter_context(closing(AccountStore(project / "data/app.db")))
        user = store.create("memory-tools@example.org", "dummy")["user_id"]
        store.set_memory_enabled(user, True)

        def open_runtime(mode="single"):
            model = scripted_model([ModelResponse(text="收到") for _ in range(6)])
            rt = stack.enter_context(
                closing(create_runtime(root=project, user_id=user, model=model, mode=mode))
            )
            rt.refresh_memory(include_recent=store.memory_settings(user)["enabled"])
            return rt

        yield open_runtime, store, user


async def send(runtime, text, generation=1):
    return await runtime.turn(text, raw_input=text, memory_generation=generation)


def core(messages):
    (msg,) = [m for m in messages if m["role"] == "system" and m["content"].startswith(MEMORY_NOTE)]
    return json.loads(msg["content"][len(MEMORY_NOTE) :]).get("memory", [])


async def test_correction_survives_restart_and_withdrawal_survives_compaction(account):
    reopen, _, _ = account
    rt = reopen()
    assert (await send(rt, BRIEF)).data["op"] == "ADD"
    assert not rt.model.seen_messages and not rt.session.user_messages and not rt.session.raw_inputs
    await send(rt, "这次说简单点")
    assert core(rt.model.seen_messages[-1]) == [{"key": "style.length", "value": "brief"}]
    assert rt.session.raw_inputs[0]["text"] == "这次说简单点"
    second = reopen()
    assert (await send(second, "你记错了，我喜欢详细回答")).data["op"] == "CORRECT"
    assert core(reopen().session.messages) == [{"key": "style.length", "value": "detailed"}]
    await send(rt, "下一次的问题")
    assert core(rt.model.seen_messages[-1]) == [{"key": "style.length", "value": "detailed"}]
    rt.session.pinned_reading_id = "existing-reading"
    assert (await send(rt, FORGET)).data["op"] == "RETRACT"
    assert rt.session.pinned_reading_id == "existing-reading"
    compact_context(rt.session, rt.registry, force=True)
    await send(rt, "还可以补充什么？")
    history = rt.model.seen_messages[-1]
    assert not core(history) and not core(reopen().session.messages)
    for term in [BRIEF, FORGET, "喜欢详细回答", "style.length", "detailed"]:
        assert term not in str(history)


async def test_tools_do_not_accept_unbound_calls_or_rewritten_evidence(account):
    reopen, _, user = account
    rt = reopen()
    s = rt.session
    source = s.capture_input(BRIEF, 1)
    args = dict(
        message_id=source["message_id"], start=0, end=len(BRIEF), key="style.length", value="brief"
    )

    def denied(**changes):
        call = ToolCall(name="remember", id="test", arguments={**args, **changes})
        return Guard(rt.registry).check(call, s)[1]

    assert denied()
    rt.memory_tools.pending = source
    assert not denied()
    assert denied(key="other") and denied(value="detailed")
    assert denied(message_id="another") and denied(start=1) and denied(end=len(BRIEF) + 1)
    assert denied(unknown=True) and denied(start=False)
    s.role = "tarot"
    assert denied().code == "permission_denied"
    s.role = "orchestrator"
    source["text"] = "不要" + BRIEF
    assert denied(start=2, end=len(source["text"]))
    source["text"] = BRIEF
    s.capture_input("后一个问题", 1)
    assert denied()
    assert rt.store.memory.active_facts(user) == []


async def test_commands_require_live_authorization_and_never_fall_through_to_model(account):
    reopen, accounts, user = account
    rt = reopen()
    accounts.set_memory_enabled(user, False)
    assert (await send(rt, BRIEF)).data["reason"] == "stale"
    off = reopen()
    assert (await send(off, BRIEF, None)).data["reason"] == "disabled"
    accounts.set_memory_enabled(user, True)
    assert not rt.store.memory.active_facts(user)
    assert not rt.model.seen_messages and not off.model.seen_messages


async def test_sensitive_rejection_and_guard_limit_do_not_log_evidence(account):
    reopen, _, user = account
    rt = reopen()
    sensitive = "记住我喜欢详细回答，我的政治立场是……"
    assert (await send(rt, sensitive)).data["reason"] == "sensitive"
    for op in ("ADD", "NOOP", "NOOP", "NOOP", "NOOP"):
        assert (await send(rt, WORK)).data["op"] == op
    assert (await send(rt, BRIEF)).data["reason"] == "limit"
    assert len(rt.store.memory.active_facts(user)) == 1
    log = (rt.tracer.user_dir(user) / f"{rt.session.id}.jsonl").read_text(encoding="utf8")
    for term in ("在找工作", "政治立场", BRIEF, "brief", "message_id"):
        assert term not in log
    assert "sensitive" in log and "career.status" in log and "validation_failed" in log
    assert (await send(reopen(), BRIEF)).data["op"] == "ADD"


async def test_tarot_default_is_scoped_to_the_tarot_specialist(account):
    reopen, _, _ = account
    rt = reopen("multi")
    for text in [BRIEF, SINGLE]:
        assert (await send(rt, text)).data["op"] == "ADD"
    session = rt.session
    session.append_user("分析一下我的工作")
    start = rt.registry.tools["start_reading"].handler
    start(StartInput(question="工作", systems=["tarot", "bazi"]), session)
    assert session.state["requested_spread"] == "single"
    service = rt.registry.tools["consult_specialist"].handler.__self__
    for system in ("bazi", "tarot"):
        child = service.spawn(
            service.specs[system], ConsultInput(system=system, sub_question="工作"), session
        )
        assert ("默认牌阵为 single" in str(child.messages)) == (system == "tarot")
        assert child.state["requested_spread"] == ("single" if system == "tarot" else None)
        assert "style.length" not in str(child.messages)
        assert not child.raw_inputs
    session.append_user("用三张再看看")
    start(StartInput(question="工作", systems=["tarot"]), session)
    assert session.state["requested_spread"] == "three_card"


def test_render_uses_only_current_verified_values_and_preserves_json_under_budget():
    def fact(key, value, **kwargs):
        return dict(
            {
                "key": key,
                "value": value,
                "pinned": False,
                "status": "active",
                "evidence": "private-source",
            },
            **kwargs,
        )

    facts = [
        fact("career.status", "在找工作"),
        fact("style.length", "brief"),
        fact("style.length", "detailed", status="corrected"),
        fact("style.tone", "bad-value"),
        fact("concern.current", "跳槽", pinned=True),
        fact("unknown", "private", pinned=True),
    ]
    s, included = core_note(
        {"name": "样本", "big": "哈" * 4000}, [{"summary": "占" * 5000}] * 3, facts
    )
    assert included == (("style.length", "brief"), ("concern.current", "跳槽"))
    assert len(s) <= CORE_LIMIT and "private" not in s
    obj = json.loads(s[len(MEMORY_NOTE) :])
    assert obj["profile"] == {"name": "样本"}
    assert obj["memory"] == [
        {"key": "style.length", "value": "brief"},
        {"key": "concern.current", "value": "跳槽"},
    ]
