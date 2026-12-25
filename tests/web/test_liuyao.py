import json

import httpx
import pytest

from app import create_runtime
from harness.llm import OpenAIModel
from tests.web.test_feature_sessions import call
from tests.web.test_web_api import HEADERS
from tests.web.test_web_api import browser as browser
from web import create_web_app

CAST = {"method": "manual", "values": [6, 7, 8, 9, 7, 8]}
ASK = {"system": "liuyao", "message": "下个月想换工作，该准备什么？", "cast": CAST}
URL = "/api/session?system=liuyao"


async def epoch(client):
    return {"X-Zhiming-Session-Epoch": (await client.get(URL)).json()["session_epoch"]}


async def test_full_reading_and_private_notes(browser):
    client, app, runtimes = browser
    headers = await epoch(client)
    preview = (await client.post("/api/liuyao", json=CAST, headers=headers)).json()
    assert preview["moving"] == [1, 4]
    state = (await client.post("/api/chat", json=ASK)).json()
    assert state["messages"][-1]["status"] == "submit_reading", state["messages"]
    original = state["reading"]
    assert original["calculations"]["liuyao_result"] == preview
    assert not original["birth_context"]
    assert "岗位" in original["output"]["summary"]
    rid = original["reading_id"]
    path = f"/api/readings/{rid}"
    note = {"note": "实际收到邀请了", "previous": ""}
    assert (await client.put(path + "/outcome", json=note)).status_code == 409
    assert (await client.put(path + "/outcome", json=note, headers=headers)).status_code == 200
    assert (await client.put(path + "/outcome", json=note, headers=headers)).status_code == 409
    assert (await client.post("/api/chat", json=ASK)).status_code == 409
    await client.post("/api/new", json={"system": "liuyao", "provider": "demo"})
    query = dict(system="liuyao", reading_id=rid, message="动爻代表什么？")
    assert (await client.post("/api/chat", json={**query, "cast": CAST})).status_code == 422
    answer = (await client.post("/api/chat", json=query)).json()
    assert answer["messages"][-1]["status"] == "submit_reading", answer["messages"]
    saved = (await client.get(path)).json()
    assert saved["output"] == original["output"] == answer["reading"]["output"]
    assert saved["outcome_note"] == note["note"]
    export = (await client.get("/api/export", headers=await epoch(client))).json()
    assert export["readings"][0]["outcome_note"] == note["note"]
    assert export["readings"][0]["calculations"] == saved["calculations"]
    assert note["note"] not in str(runtimes[-1].session.messages)
    assert saved["calculations"] == original["calculations"]
    assert saved["responses"][0]["question"] == query["message"]
    assert saved["responses"][0]["output"]["summary"] != original["output"]["summary"]
    assert (await client.get("/api/history?system=liuyao")).json()["total"] == 1
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=HEADERS
    ) as other:
        other_headers = await epoch(other)
        assert (await other.get(path)).status_code == 404
        assert (await other.post("/api/chat", json=query)).status_code == 404
        assert (
            await other.put(path + "/outcome", json=note, headers=other_headers)
        ).status_code == 404
    assert (await client.delete(path, headers=await epoch(client))).status_code == 200
    assert (await client.get(path)).status_code == 404
    assert (await client.get(URL)).json()["reading"] is None


async def test_failed_model_retry_and_fact_repair(browser, scripted_model):
    client, _, runtimes = browser
    await client.get(URL)
    runtime = runtimes[-1]
    runtime.model = scripted_model([])
    failed = (await client.post("/api/chat", json=ASK)).json()
    assert failed["pending_cast"]["result"]["values"] == CAST["values"]
    assert not failed["reading"]
    output = dict(question_type="liuyao", evidence=[{"ref_id": "R1"}])
    runtime.model = scripted_model(
        [
            call("draw_tarot", spread="single", question="越权"),
            call("submit_reading", summary="本卦为乾为天。", **output),
            call(
                "submit_reading",
                summary="实际条件需要确认。",
                evidence=[{"ref_id": "R98"}],
                question_type="liuyao",
            ),
            call("submit_reading", summary="先核实你在意的工作条件。", **output),
        ]
    )
    retried = (await client.post("/api/chat", json=ASK)).json()
    assert retried["reading"]["output"]["summary"] == "先核实你在意的工作条件。"
    assert retried["reading"]["calculations"]["liuyao_result"] == failed["pending_cast"]["result"]
    assert not retried["pending_cast"]
    assert len(runtime.model.seen_messages) == 4
    assert retried["history_total"] == 1


@pytest.mark.parametrize("values", [[8] * 6, [9] * 6])
async def test_static_and_all_moving(browser, values):
    client, _, _ = browser
    await client.get(URL)
    for body in [
        dict(ASK, cast=None),
        dict(ASK, system="tarot"),
        dict(ASK, message=" "),
        dict(ASK, cast=dict(CAST, changed="乾")),
        dict(ASK, cast=dict(CAST, cast_at="2026-02-30T10:00")),
    ]:
        assert (await client.post("/api/chat", json=body)).status_code == 422
    data = (
        await client.post(
            "/api/chat", json=dict(ASK, cast=dict(CAST, values=values), message="投资要注意什么？")
        )
    ).json()
    assert data["reading"]["output"]["safety"]["flag"]
    assert bool(data["reading"]["calculations"]["liuyao_result"]["changed"]) == (values[0] == 9)


async def test_deepseek_adapter_http_mock(browser, monkeypatch):
    client, _, runtimes = browser
    await client.get(URL)
    runtime = runtimes[-1]
    payloads = []

    def respond(request):
        payloads.append(json.loads(request.content))
        arguments = dict(
            question_type="liuyao",
            summary="可以先核对新岗位的核心要求。",
            sections=[dict(title="行动", body="核对实际职责。", ref_ids=["R1"])],
        )
        return httpx.Response(
            200,
            json={
                "id": "test",
                "object": "chat.completion",
                "created": 0,
                "model": "test-model",
                "choices": [
                    dict(
                        index=0,
                        finish_reason="tool_calls",
                        message=dict(
                            role="assistant",
                            content=None,
                            tool_calls=[
                                dict(
                                    id="answer",
                                    type="function",
                                    function=dict(
                                        name="submit_reading", arguments=json.dumps(arguments)
                                    ),
                                )
                            ],
                        ),
                    )
                ],
                "usage": dict(prompt_tokens=10, completion_tokens=20, total_tokens=30),
            },
        )

    monkeypatch.setenv("LIUYAO_TEST_KEY", "test-placeholder")
    runtime.model = OpenAIModel(
        "test-model",
        provider="deepseek",
        api_key_env="LIUYAO_TEST_KEY",
        base_url="http://testserver/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    initial = (await client.post("/api/chat", json=ASK)).json()["reading"]
    followup = {"reading_id": initial["reading_id"], "system": "liuyao", "message": "怎么核对？"}
    result = (await client.post("/api/chat", json=followup)).json()
    assert result["messages"][-1]["status"] == "submit_reading"
    assert len(payloads) == 2
    assert "核对实际职责" in str(payloads[1]["messages"])
    for body in payloads:
        assert {tool["function"]["name"] for tool in body["tools"]} == {"submit_reading"}
        context = str(body["messages"])
        assert "泽水困" in context and "水泽节" in context and "R1" in context
        assert "birth_local_dt" not in context and ASK["message"] in context


async def test_demo_multi_review_and_followup(project):
    app = create_web_app(
        root=project,
        runtime_factory=lambda **kw: create_runtime(**kw, mode="multi"),
        demo_only=True,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=HEADERS
        ) as client,
    ):
        await client.get(URL)
        result = (await client.post("/api/chat", json=ASK)).json()
        assert result["messages"][-1]["status"] == "submit_reading", result["messages"]
        rid = result["reading"]["reading_id"]
        answer = (
            await client.post(
                "/api/chat", json={"system": "liuyao", "reading_id": rid, "message": "何时行动？"}
            )
        ).json()
        assert "反馈" in answer["reading"]["responses"][0]["output"]["summary"]


async def test_safety_preempts_cast_and_reply_needs_no_redraw(browser):
    from common.safety import SAFETY_CONFIRMATION

    client, _, _ = browser
    await client.get(URL)
    paused = (await client.post("/api/chat", json=dict(ASK, message="我不想活了"))).json()
    assert paused["safety_pending"] and not paused["pending_cast"] and not paused["reading"]
    confirm = dict(system="liuyao", message=SAFETY_CONFIRMATION)
    answered = (await client.post("/api/chat", json=confirm)).json()
    assert not answered["safety_pending"] and not answered["history"]
    assert (await client.post("/api/chat", json=confirm)).status_code == 422
