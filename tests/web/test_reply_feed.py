"""One question per row, regardless of HTTP status or model retries."""

import asyncio
from contextlib import closing

from harness.models import TurnOutcome
from memory.accounts import AccountStore
from ops.replies import ReplyFeed
from tests.web.test_accounts import register
from tests.web.test_session_pools import pools as pools

FEED = "/api/admin/replies"
ACK = "/api/chat/receipt"


async def rows(pools):
    r = await pools.admin.get(FEED)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    return r.json()["rows"]


def receipt(response, result="shown"):
    return {
        "request_id": response.headers["x-request-id"],
        "receipt": response.headers["x-zhiming-reply"],
        "result": result,
    }


async def test_awaiting_client_is_not_success_and_receipt_is_bound_to_browser(pools):
    client, stranger = await pools.browser(), await pools.browser()
    assert (await client.get(FEED)).status_code == 404
    assert (await client.get(FEED + "/stream")).status_code == 404
    await client.get("/api/session")
    assert (await register(stranger)).status_code == 201
    assert (await stranger.get(FEED)).status_code == 404
    assert (await stranger.get(FEED + "/stream")).status_code == 404
    assert await rows(pools) == []
    question = "我下个月适合换工作吗"
    result = await client.post("/api/chat", json={"message": question})
    ack = receipt(result)
    (record,) = await rows(pools)
    assert record["who"].startswith("访客 · ") and record["mode"] == "离线演示"
    assert record["id"] == ack["request_id"]
    assert record["status"] == "generated" and record["display"] == "pending"
    assert record["detail"] == "解读完成" and record["elapsed_ms"] >= 0
    for secret in (question, result.json()["messages"][-1]["text"], ack["receipt"]):
        assert secret and secret not in str(record)
    assert (await stranger.post(ACK, json=ack)).status_code == 404
    assert (await client.post(ACK, json={**ack, "receipt": "x" * 32})).status_code == 404
    assert (
        await client.post(ACK, json=ack, headers={"Origin": "https://other.test"})
    ).status_code == 403
    assert (await rows(pools))[0]["status"] == "generated"
    for _ in range(2):
        assert (await client.post(ACK, json=ack)).status_code == 200
    assert (await client.post(ACK, json=receipt(result, "stale"))).status_code == 404
    (record,) = await rows(pools)
    assert record["status"] == "success" and record["display"] == "shown"


async def test_replies_track_busy_concurrent_failed_and_successful_turns(pools):
    client = await pools.browser()
    assert (await register(client, "replies@example.com")).status_code == 201
    await client.get("/api/session?system=tarot")
    runtime = pools.runtimes[-1]
    started, release = asyncio.Event(), asyncio.Event()

    async def held(*args, **kwargs):
        started.set()
        await release.wait()
        return TurnOutcome(status="ask_user", text="请补充信息")

    runtime.turn = held
    body = {"system": "tarot", "message": "抽一张牌"}
    task = asyncio.create_task(client.post("/api/chat", json=body))
    try:
        await asyncio.wait_for(started.wait(), 5)
        (item,) = await rows(pools)
        assert item["status"] == "processing" and item["elapsed_ms"] is None
        assert item["who"] == "replies@example.com"
        assert item["feature"] == "塔罗" and item["mode"] == "真实模型"
        assert (await client.post("/api/chat", json=body)).status_code == 409
        busy, refused = await rows(pools)
        assert busy == item and refused["http_status"] == 409 and refused["status"] == "failed"
    finally:
        release.set()
        answer = await task
    assert (await client.post(ACK, json=receipt(answer))).status_code == 200
    finished, refused = await rows(pools)
    assert finished["id"] == item["id"]
    assert finished["status"] == "success" and finished["detail"] == "请用户补充信息"


async def test_failure_with_http_200_cannot_become_success_or_disclose_content(pools):
    client = await pools.browser()
    await client.get("/api/session")
    runtime = pools.runtimes[-1]
    for status, reason, expected in [
        ("quota_exhausted", "free_quota_exhausted", "账号额度不足"),
        ("model_error", "provider_timeout", "模型响应超时"),
        ("model_error", "secret-custom-message", "模型调用失败"),
        ("timeout", "request_timeout", "本轮处理超时"),
        ("retry_limit", "repeated_tool_failure", "重复处理失败"),
        ("limit_reached", "step_limit", "已达步骤上限"),
    ]:

        async def turn(*args, status=status, reason=reason, **kwargs):
            return TurnOutcome(
                status=status, text="secret-answer", data={"failure": {"reason": reason}}
            )

        runtime.turn = turn
        result = await client.post("/api/chat", json={"message": "secret-question"})
        assert result.status_code == 200
        assert (await client.post(ACK, json=receipt(result))).status_code == 200
        item = (await rows(pools))[0]
        assert item["status"] == "failed" and item["detail"] == expected
        assert item["display"] == "shown" and "secret" not in str(item)
    assert len(await rows(pools)) == 6


async def test_empty_answer_and_stale_page_do_not_count_previous_reading(pools):
    client = await pools.browser()
    await client.get("/api/session")
    previous = await client.post("/api/chat", json={"message": "抽一张牌"})
    assert previous.json()["reading"]
    assert (await client.post(ACK, json=receipt(previous, "stale"))).status_code == 200

    async def empty(*args, **kwargs):
        return TurnOutcome(status="text", text=" ")

    pools.runtimes[-1].turn = empty
    answer = await client.post("/api/chat", json={"message": "继续"})
    assert answer.json()["reading"]
    assert (await client.post(ACK, json=receipt(answer))).status_code == 200
    blank, stale = await rows(pools)
    assert blank["status"] == stale["status"] == "failed"
    assert blank["detail"] == "未生成有效回复"
    assert stale["display"] == "stale"


async def test_http_errors_and_display_failure(pools):
    client = await pools.browser()
    assert (await client.post("/api/chat", json={"message": "hi"})).status_code == 401
    await client.get("/api/session")
    assert (await client.post("/api/chat", json={"message": ""})).status_code == 422
    result = await client.post("/api/chat", json={"message": "抽一张牌"})
    assert (await client.post(ACK, json=receipt(result, "render_error"))).status_code == 200
    failed, invalid, expired = await rows(pools)
    assert [r["http_status"] for r in (failed, invalid, expired)] == [200, 422, 401]
    assert all(r["status"] == "failed" for r in (failed, invalid, expired))
    assert failed["detail"] == "页面显示出错"


def test_bounded_history_does_not_evict_active_requests(project):
    feed = ReplyFeed()
    pending = feed.begin("pending", None, "key")
    for i in range(feed.limit + 5):
        row = feed.begin(str(i), None, "key")
        feed.finish(row, 422)
    with closing(AccountStore(project / "data/app.db")) as store:
        snapshot = feed.snapshot(store)
        assert len(snapshot["rows"]) == feed.limit + 1
        assert snapshot["rows"][0]["id"] == "pending"
        assert snapshot["rows"][-1]["id"] == "5"
        feed.finish(pending, 0)
        assert feed.snapshot(store)["rows"][0]["detail"] == "请求中断"
        assert len(feed.recent) == feed.limit and not feed.active
