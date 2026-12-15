"""Verify the two web entry points and all contexts of the live account."""

import pytest

pytest.importorskip("fastapi")

from tests.test_memory_tools import BRIEF, FORGET, SINGLE, WORK, core
from tests.web.test_accounts import client_for, register
from tests.web.test_accounts import site as site
from tests.web.test_memory_management import change


async def epoch(client):
    view = (await client.get("/api/session")).json()
    return {"X-Zhiming-Session-Epoch": view["session_epoch"]}


async def command(client, headers, text, generation=1):
    return await client.post(
        "/api/memory/commands",
        headers=headers,
        json={"expected_generation": generation, "text": text},
    )


async def test_intent_check_is_read_only_and_shared_by_features_and_visitors(site):
    client, _, runtimes = site
    path = "/api/memory/intent"
    guest = await epoch(client)
    dream = "忘记带准考证，跑到考场才发现，最后没能参加考试。"
    assert (await client.post(path, json={"text": dream})).status_code == 409
    r = await client.post(path, headers=guest, json={"text": dream})
    assert r.json() == {"is_command": False}
    await register(client)
    h = await epoch(client)
    await change(client, 0, True)
    assert (await client.post(path, headers=guest, json={"text": BRIEF})).status_code == 409
    rt = runtimes[-1]
    for text, expected in [
        (BRIEF, True),
        ("请忘掉我今天设置的回答长度偏好", True),
        ("请记住我今天离职了", True),
        ("你记错了，我喜欢详细一点的回答", True),
        ("记住，今天先详细回答", False),
        ("更正出生时间", False),
        (dream, False),
    ]:
        r = await client.post(path, headers=h, json={"text": text})
        assert r.json() == {"is_command": expected}
    assert not rt.session.raw_inputs and not rt.session.user_messages
    assert not rt.memory_tools.used
    assert not (await client.get("/api/memory")).json()["facts"]
    assert not rt.store.db.execute("SELECT 1 FROM memory_events").fetchone()


async def test_one_of_several_concerns_requires_a_live_and_authorized_selection(site):
    client, app, runtimes = site
    await register(client)
    h = await epoch(client)
    await change(client, 0, True)
    first = (await command(client, h, "记住我最近关注跳槽")).json()["facts"][0]
    await command(client, h, "记住我最近关注搬家")
    correct = "你记错了，请记住我最近关注考研"
    ambiguous = await command(client, h, correct)
    assert ambiguous.status_code == 422 and "更正这条" in ambiguous.json()["detail"]["message"]
    selected = {"fact_id": first["fact_id"], "text": correct, "expected_generation": 1}

    async def post(text):
        return await client.post("/api/memory/commands", headers=h, json={**selected, "text": text})

    async with client_for(app) as other:
        await register(other, "other-target@example.org")
        await change(other, 0, True)
        denied = await other.post("/api/memory/commands", headers=await epoch(other), json=selected)
        assert denied.status_code == 404
        assert not (await other.get("/api/memory")).json()["facts"]
    for invalid in (BRIEF, "忘掉我的关注点", "记住我最近关注考研", "你记错了，我喜欢详细回答"):
        assert (await post(invalid)).status_code == 422
    collision = await post("你记错了，请记住我最近关注搬家")
    assert collision.status_code == 422 and "已存在" in collision.json()["detail"]["message"]
    result = await post(correct)
    assert result.status_code == 200
    assert {f["value"]: f["status"] for f in result.json()["facts"]} == {
        "跳槽": "corrected",
        "搬家": "active",
        "考研": "active",
    }
    assert (await post("你记错了，请记住我最近关注留学")).status_code == 404
    rt = runtimes[0]
    log = (rt.tracer.user_dir(rt.session.user_id) / f"{rt.session.id}.jsonl").read_text(
        encoding="utf8"
    )
    assert not any(term in log for term in (first["fact_id"], "跳槽", "考研", "搬家"))


async def test_chat_does_not_open_a_reading_or_learn_form_text(site):
    client, _, runtimes = site
    await register(client)
    h = await epoch(client)
    body = {"message": BRIEF, "system": "tarot", "raw_input": BRIEF, "memory_only": True}
    assert (await client.post("/api/chat", json=body)).status_code == 409
    body["expected_generation"] = 0
    off = (await client.post("/api/chat", headers=h, json=body)).json()
    assert "未开启" in off["messages"][-1]["text"] and off["history_total"] == 0
    assert (await change(client, 0, True)).status_code == 200
    body["expected_generation"] = 1
    assert (
        await client.post("/api/chat", headers=h, json={**body, "raw_input": None})
    ).status_code == 422
    assert (
        await client.post("/api/chat", headers=h, json={**body, "message": "不要" + BRIEF})
    ).status_code == 422
    assert (
        await client.post(
            "/api/chat",
            headers=h,
            json={"message": "这次说简单点", "memory_only": True, "expected_generation": 1},
        )
    ).status_code == 422
    assert not (await client.get("/api/memory")).json()["facts"]
    result = (await client.post("/api/chat", headers=h, json={**body, "picks": [4, 15, 24]})).json()
    assert result["messages"][-1]["status"] == "memory"
    assert not result["reading"] and not result["history_total"] and not result["tarot_round"]
    assert all(
        core(rt.session.messages) == [{"key": "style.length", "value": "brief"}] for rt in runtimes
    )
    question = "这次说简单点"
    await client.post("/api/chat", headers=h, json={"message": question, "system": "auto"})
    facts = (await client.get("/api/memory")).json()["facts"]
    assert len(facts) == 1 and facts[0]["evidence"] == BRIEF
    forget = (
        await client.post(
            "/api/chat",
            headers=h,
            json={
                "message": FORGET,
                "system": "dream",
                "raw_input": FORGET,
                "expected_generation": 1,
            },
        )
    ).json()
    assert "已撤回" in forget["messages"][-1]["text"]
    assert len(runtimes) == 3 and not any(core(rt.session.messages) for rt in runtimes)
    assert all(BRIEF not in str(rt.session.messages) for rt in runtimes)


async def test_pin_only_current_user_and_live_grant_then_invalidate_all_contexts(site):
    client, app, runtimes = site
    await register(client)
    h = await epoch(client)
    await client.get("/api/session?system=dream")
    await change(client, 0, True)
    assert (await command(client, {}, WORK)).status_code == 409
    assert (await command(client, h, WORK, 0)).status_code == 409
    assert (await command(client, h, "这次说简单点")).status_code == 422
    assert (await command(client, h, "记住我的密码是1234567")).status_code == 422
    data = (await command(client, h, WORK)).json()
    (fact,) = data["facts"]
    assert fact["value"] == "在找工作" and not fact["pinned"]
    assert not any(core(rt.session.messages) for rt in runtimes)
    path = "/api/memory/facts/" + fact["fact_id"]
    payload = {"expected_generation": 1, "pinned": True}
    assert (await client.put(path + "/pin", json=payload)).status_code == 409
    async with client_for(app) as other:
        await register(other, "other-pins@example.org")
        await change(other, 0, True)
        assert (await command(other, h, BRIEF)).status_code == 409
        assert (
            await other.post("/api/chat", headers=h, json={"message": BRIEF})
        ).status_code == 409
        assert (await other.put(path + "/pin", headers=h, json=payload)).status_code == 409
        assert (
            await other.put(path + "/pin", headers=await epoch(other), json=payload)
        ).status_code == 404
        assert not (await other.get("/api/memory")).json()["facts"]
    assert (await client.put(path + "/pin", headers=h, json=payload)).status_code == 200
    assert all(
        core(rt.session.messages) == [{"key": "career.status", "value": "在找工作"}]
        for rt in runtimes[:2]
    )
    assert (await client.delete(path, headers=h)).status_code == 200
    assert not any(core(rt.session.messages) for rt in runtimes)
    assert (await client.put(path + "/pin", headers=h, json=payload)).status_code == 409
    assert (await command(client, h, WORK)).status_code == 409


async def test_tarot_default_respects_explicit_override_and_disable(site):
    client, _, runtimes = site
    await register(client)
    h = await epoch(client)
    await change(client, 0, True)
    await client.get("/api/session?system=tarot")
    assert (await command(client, h, SINGLE)).status_code == 200
    assert (await client.get("/api/session?system=tarot")).json()["memory_spread"] == "single"
    assert (await client.get("/api/session?system=dream")).json()["memory_spread"] is None
    question = {"message": "看看工作", "system": "tarot"}
    for extra, wanted in (({}, "单张牌"), ({"spread": "three_card"}, "三张牌")):
        result = await client.post("/api/chat", headers=h, json={**question, **extra})
        assert result.status_code == 200 and result.json()["reading"]
        assert "我选择的牌阵为：" + wanted in runtimes[1].session.user_messages[-1]
        assert result.json()["memory_spread"] == "single"
    assert (await change(client, 1, False)).status_code == 200
    assert (await client.get("/api/session?system=tarot")).json()["memory_spread"] is None
    assert all(not rt.session.preferences and not core(rt.session.messages) for rt in runtimes)
    assert (await command(client, h, BRIEF, 2)).status_code == 409


async def test_crisis_takes_precedence_over_explicit_commands(site):
    client, _, runtimes = site
    await register(client)
    h = await epoch(client)
    await change(client, 0, True)
    crisis = "记住我不想活了"
    assert (await command(client, h, crisis)).status_code == 422
    res = await client.post("/api/chat", headers=h, json={"message": crisis, "memory_only": True})
    assert res.json()["messages"][-1]["status"] == "crisis_support"
    assert (await command(client, h, BRIEF)).status_code == 422
    assert not runtimes[0].session.raw_inputs
    assert not (await client.get("/api/memory")).json()["facts"]


async def test_page_and_account_dialog_share_limit_until_new_conversation(site):
    client, _, runtimes = site
    await register(client)
    await change(client, 0, True)
    view = (await client.get("/api/session?system=tarot")).json()
    h = {"X-Zhiming-Session-Epoch": view["session_epoch"]}
    for _ in range(4):
        assert (await command(client, h, BRIEF)).status_code == 200
    body = {"message": BRIEF, "system": "tarot", "expected_generation": view["memory_generation"]}
    entry = (await client.post("/api/chat", headers=h, json=body)).json()["messages"][-1]
    assert "没有重复添加" in entry["text"]
    limited = await command(client, h, SINGLE)
    assert limited.status_code == 422 and "5 次" in limited.json()["detail"]["message"]
    state = (
        await client.post("/api/new", headers=h, json={"system": "tarot", "provider": "demo"})
    ).json()
    assert (await command(client, h, SINGLE)).status_code == 409
    fresh = {"X-Zhiming-Session-Epoch": state["session_epoch"]}
    assert (await command(client, fresh, SINGLE)).status_code == 200
    assert runtimes[-1].session.preferences == {"tarot.spread": "single"}


async def test_delayed_chat_must_not_write_after_clear_and_renewal(site):
    client, _, runtimes = site
    await register(client)
    h = await epoch(client)
    await change(client, 0, True)
    generation = (await client.get("/api/session")).json()["memory_generation"]
    await change(client, generation, False, clear=True)
    await change(client, generation + 1, True)
    assert h == await epoch(client)
    for old in ({"expected_generation": generation}, {}):
        r = await client.post("/api/chat", headers=h, json={"message": BRIEF, **old})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "memory_changed"
    assert not (await client.get("/api/memory")).json()["facts"]
    assert not runtimes[0].session.raw_inputs
    delayed = await client.post(
        "/api/chat",
        headers=h,
        json={"message": "看看下个月的事业", "expected_generation": generation},
    )
    assert delayed.status_code == 200 and not runtimes[0].session.raw_inputs
    current = (await client.get("/api/session")).json()["memory_generation"]
    r = await client.post(
        "/api/chat", headers=h, json={"message": BRIEF, "expected_generation": current}
    )
    assert r.status_code == 200 and (await client.get("/api/memory")).json()["facts"]
