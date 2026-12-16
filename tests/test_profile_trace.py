import json

from common.schemas import EmptyInput
from evals.week23 import execute
from harness.loop import run_turn
from harness.models import ModelResponse, ToolCall, ToolResult
from harness.registry import Registry, Tool
from harness.session import Session
from harness.trace import Tracer
from scripts.failure_taxonomy import scan_traces
from scripts.live_test import check_profile, records


async def test_profile_trace_redacts_success_cache_read_and_replay(runtime, scripted_model):
    name = "测试林晓"
    question = f"我叫{name}。请只保存我的姓名，其他信息先不填写。"
    arguments = dict(field="name", value=name, evidence=f"我叫{name}")
    write = ToolCall(
        id="save",
        name="update_profile",
        arguments=arguments,
        raw_arguments="原始未修复参数",
        arguments_repaired=True,
    )
    runtime.model = scripted_model(
        [
            ModelResponse(tool_calls=[write, ToolCall(id="read", name="get_profile")]),
            ModelResponse(text="已记录"),
        ]
    )
    observed = []
    runtime.tracer.listeners.append(observed.append)
    outcome = await runtime.turn(question)
    calls = [r for r in records(runtime) if r["event"] == "tool_result"]
    assert all(check_profile(outcome, runtime, calls).values())
    assert calls[0]["call"]["arguments_repaired"]
    assert calls[0]["call"]["arguments"] == {"field": "name"}
    assert calls[1]["call"]["arguments"] == {}
    assert all(row["result"]["data"] == {"profile_version": 1} for row in calls)
    feedback = [m for m in runtime.model.seen_messages[-1] if m["role"] == "tool"]
    assert len(feedback) == 2
    assert all(json.loads(m["content"])["data"]["profile"]["name"] == name for m in feedback)

    # The labelled evaluation runner logs outside run_turn and can hit the same cache.
    cached = await execute(runtime, "update_profile", arguments)
    assert cached.cached and cached.data["profile"]["name"] == name
    assert records(runtime)[-1]["result"]["cached"]
    assert observed == records(runtime)
    saved = json.dumps(observed, ensure_ascii=False)
    assert name not in saved and write.raw_arguments not in saved
    runtime.store.db.execute(
        "UPDATE profile_history SET evidence=? WHERE user_id=? AND version=1",
        (f"不在本轮原话中{name}", runtime.session.user_id),
    )
    assert not check_profile(outcome, runtime, calls)["correct_evidence"]


async def test_profile_trace_redacts_guard_and_json_errors(runtime, scripted_model):
    secret = "仅存在于拒绝输入中"
    runtime.model = scripted_model(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="bad-evidence",
                        name="update_profile",
                        arguments=dict(field="name", value=secret, evidence=secret),
                    ),
                    ToolCall(id="bad-field", name="update_profile", arguments={"field": secret}),
                    ToolCall(id="extra", name="get_profile", arguments={secret: 1}),
                    ToolCall(
                        id="syntax",
                        name="update_profile",
                        raw_arguments='{"value":"' + secret,
                        argument_error=True,
                    ),
                ]
            ),
            ModelResponse(text="结束"),
        ]
    )
    await runtime.turn("无关消息")
    assert runtime.store.get_profile(runtime.session.user_id) == {"version": 0}
    rows = records(runtime)
    assert secret not in json.dumps(rows, ensure_ascii=False)
    calls = [r for r in rows if r["event"] == "tool_result"]
    assert [r["result"]["code"] for r in calls] == ["validation_failed"] + ["invalid_arguments"] * 3
    assert all(r["trace_redacted"] and r["call"]["raw_arguments"] is None for r in calls)
    assert calls[-1]["call"]["argument_error"]
    assert scan_traces(runtime.tracer.root) == {"原始参数已脱敏，无法重放": 1}
    legacy = {"event": "tool_result", "call": {"argument_error": True, "raw_arguments": "[]"}}
    (runtime.tracer.root / "legacy.jsonl").write_text(json.dumps(legacy), encoding="utf-8")
    assert scan_traces(runtime.tracer.root) == {
        "原始参数已脱敏，无法重放": 1,
        "严格解析可通过（非对象等）": 1,
    }


async def test_trace_view_is_independent_of_model_result_and_fails_closed(tmp_path, scripted_model):
    registry = Registry()
    session, tracer = Session("test"), Tracer(tmp_path)

    def broken(arguments, data):
        raise ValueError("private-error")

    registry.register(
        Tool(
            "filtered",
            "",
            EmptyInput,
            lambda a, s: {"count": 2, "items": ["private-item"]},
            model_result=lambda data: {"visible": data["items"]},
            trace_view=lambda args, data: ({}, {"count": data["count"]}),
        )
    )
    registry.register(
        Tool(
            "broken",
            "",
            EmptyInput,
            lambda a, s: ToolResult(data={"private": 1}),
            trace_view=broken,
        )
    )
    registry.register(Tool("plain", "", EmptyInput, lambda a, s: {"standard": True}))
    calls = [
        ToolCall(id="one", name="filtered"),
        ToolCall(id="two", name="broken"),
        ToolCall(id="three", name="update_profile", arguments={"value": "private-unknown"}),
        ToolCall(id="four", name="plain"),
    ]
    model = scripted_model([ModelResponse(tool_calls=calls), ModelResponse(text="done")])
    await run_turn(session, "q", model, registry, tracer)
    first = next(m for m in model.seen_messages[-1] if m.get("tool_call_id") == "one")
    assert json.loads(first["content"])["data"] == {"visible": ["private-item"]}
    trace = (tracer.user_dir(session.user_id) / f"{session.id}.jsonl").read_text(encoding="utf-8")
    assert "private" not in trace
    rows = [r for r in map(json.loads, trace.splitlines()) if r["event"] == "tool_result"]
    assert rows[0]["result"]["data"] == {"count": 2}
    assert rows[1]["result"]["data"] == {}
    assert rows[2]["result"]["code"] == "unknown_tool"
    assert rows[3]["call"] == calls[3].model_dump()
    assert rows[3]["result"] == ToolResult(data={"standard": True}).model_dump()
