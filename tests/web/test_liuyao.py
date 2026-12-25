import json
from contextlib import closing

import httpx
import pytest

from app import create_runtime
from harness.llm import OpenAIModel
from memory.store import Store
from tests.web.test_accounts import login, register
from tests.web.test_feature_sessions import call
from tests.web.test_reply_feed import ACK, receipt, rows
from tests.web.test_session_pools import pools as pools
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


async def test_deepseek_adapter_http_mock(pools, monkeypatch):
    client = await pools.browser()
    assert (await register(client)).status_code == 201
    headers = await epoch(client)
    meter = pools.runtimes[-1].model
    store, uid = meter.store, meter.user_id
    before = store.quota(uid)
    payloads = []
    reservations = []

    def respond(request):
        reservations.append((meter.gate.active, store.quota(uid)["reserved"]))
        payloads.append(json.loads(request.content))
        if len(payloads) == 1:
            return httpx.Response(400, json={"error": {"message": "synthetic rejection"}})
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
    # Replace only the upstream transport and provider. Keep the server's meter and gate.
    meter.inner = OpenAIModel(
        "test-model",
        provider="deepseek",
        api_key_env="LIUYAO_TEST_KEY",
        base_url="http://testserver/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    preview = (await client.post("/api/liuyao", headers=headers, json=CAST)).json()
    assert preview["moving"] == [1, 4]
    assert not payloads and store.quota(uid) == before and not await rows(pools)
    failed = await client.post("/api/chat", headers=headers, json=ASK)
    assert not failed.json()["reading"] and failed.json()["pending_cast"]["result"] == preview
    assert store.quota(uid) == before and meter.gate.active == 0
    assert (await rows(pools))[0]["status"] == "failed"

    answer = await client.post("/api/chat", headers=headers, json=ASK)
    initial = answer.json()["reading"]
    assert initial["calculations"]["liuyao_result"] == preview
    assert answer.json()["account"]["quota"]["used"] == 30
    row = (await rows(pools))[0]
    assert row["feature"] == "六爻问事" and row["mode"] == "真实模型"
    assert row["status"] == "generated" and ASK["message"] not in str(row)
    assert (await pools.admin.post(ACK, json=receipt(answer))).status_code == 404
    assert (await client.post(ACK, json=receipt(answer))).status_code == 200
    assert (await rows(pools))[0]["status"] == "success"

    followup = {"reading_id": initial["reading_id"], "system": "liuyao", "message": "怎么核对？"}
    result = (await client.post("/api/chat", headers=headers, json=followup)).json()
    assert result["messages"][-1]["status"] == "submit_reading"
    assert result["reading"]["calculations"] == initial["calculations"]
    assert store.quota(uid)["used"] == 60 and store.quota(uid)["reserved"] == 0
    assert meter.gate.active == 0 and len(payloads) == 3
    assert all(active == 1 and held > 0 for active, held in reservations)
    assert "核对实际职责" in str(payloads[-1]["messages"])
    for body in payloads:
        assert {tool["function"]["name"] for tool in body["tools"]} == {"submit_reading"}
        context = str(body["messages"])
        assert "泽水困" in context and "水泽节" in context and "R1" in context
        assert "birth_local_dt" not in context and ASK["message"] in context


async def test_demo_multi_review_and_followup(project):
    app = create_web_app(
        root=project,
        runtime_factory=lambda **kw: create_runtime(**kw, mode="multi"),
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
    assert (
        await client.post("/api/liuyao", headers=await epoch(client), json=CAST)
    ).status_code == 409
    confirm = dict(system="liuyao", message=SAFETY_CONFIRMATION)
    answered = (await client.post("/api/chat", json=confirm)).json()
    assert not answered["safety_pending"] and not answered["history"]
    assert (await client.post("/api/chat", json=confirm)).status_code == 422


async def test_quota_block_preserves_cast_and_never_bypasses_account_controls(pools):
    client = await pools.browser()
    assert (await register(client)).status_code == 201
    headers = await epoch(client)
    meter = pools.runtimes[-1].model
    store, uid = meter.store, meter.user_id
    remaining = store.quota(uid)["remaining"]
    call_id, _ = store.reserve_tokens(uid, remaining, 0)
    store.settle_tokens(call_id, remaining, 0)
    preview = (await client.post("/api/liuyao", headers=headers, json=CAST)).json()
    assert preview["moving"] == [1, 4]
    response = await client.post("/api/chat", headers=headers, json=ASK)
    data = response.json()
    assert data["messages"][-1]["failure"]["reason"] == "free_quota_exhausted"
    assert not data["reading"] and data["pending_cast"]["result"] == preview
    assert data["account"]["quota"]["remaining"] == 0
    assert meter.gate.active == 0 and store.quota(uid)["reserved"] == 0
    assert store.db.execute("SELECT COUNT(*) FROM model_usage").fetchone()[0] == 1
    assert (await rows(pools))[0]["detail"] == "账号额度不足"
    await client.post("/api/new", json={"provider": "demo", "system": "liuyao"})
    assert (await client.post("/api/chat", headers=headers, json=ASK)).status_code == 409
    offline = (await client.post("/api/chat", headers=await epoch(client), json=ASK)).json()
    assert offline["reading"]["calculations"]["liuyao_result"] == preview
    assert offline["account"]["quota"]["used"] == remaining


async def test_guest_chart_and_note_follow_registered_owner_only(pools):
    client = await pools.browser()
    guest = await epoch(client)
    answer = (await client.post("/api/chat", headers=guest, json=ASK)).json()["reading"]
    rid = answer["reading_id"]
    path = f"/api/readings/{rid}"
    note = {"note": "事后验证仅自己可见", "previous": ""}
    assert (await client.put(path + "/outcome", headers=guest, json=note)).status_code == 200
    assert (await register(client, keep=True)).json()["moved_readings"] == 1
    assert (await client.put(path + "/outcome", headers=guest, json=note)).status_code == 409
    other = await pools.browser()
    assert (await register(other, "second@example.test")).status_code == 201
    foreign = await epoch(other)
    assert (await other.get(path)).status_code == 404
    assert (await other.put(path + "/outcome", headers=foreign, json=note)).status_code == 404
    question = {"system": "liuyao", "message": "下一步呢？", "reading_id": rid}
    assert (await other.post("/api/chat", headers=foreign, json=question)).status_code == 404
    assert (await other.get(URL)).json()["account"]["quota"]["used"] == 0
    assert (await client.post("/api/account/logout")).status_code == 200
    assert (await login(client)).status_code == 200
    restored = (await client.get(path)).json()
    assert restored["outcome_note"] == note["note"]
    assert restored["calculations"] == answer["calculations"]


async def test_existing_tarot_record_survives_journal_migration(project):
    with closing(
        create_runtime(root=project, user_id="legacy", provider="demo", seed=42)
    ) as runtime:
        result = await runtime.turn("抽一张塔罗牌看看我下个月的工作。")
        rid = result.data["reading_id"]
        original = runtime.store.get_reading("legacy", rid)
        assert original["tarot_json"]["cards"]
        # Recreate the previous readings schema in this fixture only.
        with runtime.store.db:
            runtime.store.db.execute("ALTER TABLE readings DROP COLUMN outcome_note")
    with closing(Store(project / "data/app.db")) as migrated:
        assert migrated.get_reading("legacy", rid) == original
        assert not migrated.save_outcome("legacy", rid, "不能写入塔罗记录", "")
