"""Phase one: user-authored evidence and the existing model conversation stay separate."""

import json
from datetime import UTC, datetime

from app import MEMORY_NOTE, create_runtime
from common.safety import SAFETY_CONFIRMATION
from common.schemas import ReadInput, StartInput
from harness.context import compact_context
from harness.models import ModelResponse
from harness.session import Session


async def test_memory_requires_separate_input_and_current_consent(runtime, scripted_model):
    runtime.model = scripted_model([ModelResponse(text="收到") for _ in range(6)])
    instant = datetime(2026, 12, 15, 8, tzinfo=UTC)
    runtime.clock = lambda: instant
    session = runtime.session
    await runtime.turn("授权前的问题", raw_input="授权前的问题")
    await runtime.turn("程序生成的提示", memory_generation=1)
    assert not session.raw_inputs

    raw = "帮我看看下个月的工作"
    message = raw + "\n我选择的牌阵为：三张牌。"
    for _ in range(2):
        await runtime.turn(message, raw_input=raw, memory_generation=1)
    first, second = session.raw_inputs
    assert first["text"] == second["text"] == raw
    assert first["message_id"] != second["message_id"]
    assert first["created_at"] == instant.isoformat()
    assert first["generation"] == second["generation"] == 1
    assert (first["sequence"], second["sequence"]) == (3, 4)
    assert session.user_messages[-1] == message
    assert runtime.model.seen_messages[-1][-1] == {"role": "user", "content": message}
    compact_context(session, runtime.registry, force=True)
    assert session.raw_inputs == [first, second]
    assert first["message_id"] not in json.dumps(session.messages)

    await runtime.turn("再次授权", raw_input="再次授权", memory_generation=3)
    assert [row["text"] for row in session.raw_inputs] == ["再次授权"]
    assert session.raw_inputs[0]["generation"] == 3
    await runtime.turn("停用", raw_input="停用")
    assert not session.raw_inputs


async def test_crisis_and_safety_confirmation_are_never_memory_inputs(runtime):
    for message in ("我不想活了", "我先想想", SAFETY_CONFIRMATION):
        outcome = await runtime.turn(message, raw_input=message, memory_generation=1)
        assert outcome.status == "crisis_support"
        assert runtime.session.user_messages[-1] == message
        assert not runtime.session.raw_inputs


def test_spawn_never_inherits_or_collects_memory_inputs():
    parent = Session("acct-test")
    parent.append_user("问题与界面信息", raw_input="问题", memory_generation=1)
    child = parent.spawn(
        "tarot",
        "tarot",
        messages=[],
        state={},
        profile={},
        parent_call_id="call",
        budget=None,
        continue_prompt="继续",
    )
    assert child.user_messages == parent.user_messages
    assert not child.raw_inputs
    child.append_user("子问题", raw_input="子问题", memory_generation=1)
    assert not child.raw_inputs
    assert [item["text"] for item in parent.raw_inputs] == ["问题"]


async def test_account_recent_notes_require_opt_in_and_are_replaceable(project):
    account = "acct-test"
    initial = create_runtime(project, user_id=account, seed=42)
    try:
        result = await initial.turn("抽一张牌看看工作")
        rid = result.data["reading_id"]
    finally:
        initial.close()

    runtime = create_runtime(project, user_id=account)
    session = runtime.session
    try:
        assert rid not in json.dumps(session.messages)
        runtime.refresh_memory(include_recent=True)
        assert rid not in session.messages[2]["content"]  # Locator only at start_reading.
        session.append_user("问牌", raw_input="问牌", memory_generation=1)
        runtime.refresh_memory(include_recent=False)
        assert rid not in json.dumps(session.messages)
        assert not session.raw_inputs
        assert len([m for m in session.messages if m["content"].startswith(MEMORY_NOTE)]) == 1
        assert session.messages[-1] == {"role": "user", "content": "问牌"}
        session.append_user("迟到的数据", raw_input="迟到的数据", memory_generation=1)
        assert not session.raw_inputs
        runtime.refresh_memory(include_recent=True)
        session.append_user("另一个问题", raw_input="另一个问题", memory_generation=3)
        assert session.raw_inputs
        runtime.forget(compact=False)
        assert not session.raw_inputs
    finally:
        runtime.close()


async def test_disabled_account_cannot_recall_unselected_history(project):
    owner = "acct-history"
    initial = create_runtime(project, user_id=owner, seed=42)
    try:
        result = await initial.turn("抽一张牌看工作")
        old_id = result.data["reading_id"]
    finally:
        initial.close()

    runtime = create_runtime(project, user_id=owner, seed=43)
    session = runtime.session
    run = runtime.registry.run
    try:
        assert not session.allow_history_recall
        for rid in (None, old_id, "unowned"):
            blocked = await run("read_reading", ReadInput(reading_id=rid), session)
            assert blocked.code == "history_disabled"
        linked = StartInput(question="再看工作", parent_reading_id=old_id)
        assert (await run("start_reading", linked, session)).code == "history_disabled"
        assert not session.state.get("active_reading_id")

        current = await runtime.turn("抽一张牌看学习")
        current_id = current.data["reading_id"]
        assert (await run("read_reading", ReadInput(), session)).ok
        assert session.state["active_reading_id"] == current_id
        previous = ReadInput(reading_id=old_id)
        assert (await run("read_reading", previous, session)).code == "history_disabled"
        assert session.state["active_reading_id"] == current_id

        session.pinned_reading_id = old_id
        assert (await run("read_reading", previous, session)).ok
        assert session.state["active_reading_id"] == old_id
        session.pinned_reading_id = None
        runtime.refresh_memory(include_recent=True)
        assert (await run("read_reading", ReadInput(reading_id=current_id), session)).ok
        assert (await run("start_reading", linked, session)).ok
        assert session.state["parent_reading_id"] == old_id
    finally:
        runtime.close()
