"""Exercise memory controls through the HTTP boundary with isolated accounts."""

import asyncio
import json

import pytest

pytest.importorskip("fastapi")

from app import MEMORY_NOTE
from memory.accounts import PRIVACY_VERSION
from tests.test_memory_storage import TABLES, add_episode, add_fact, add_job, rows
from tests.web.test_accounts import PASSWORD, client_for, login, register
from tests.web.test_accounts import site as site
from web import create_web_app


async def change(client, generation, enabled, **extra):
    body = {"expected_generation": generation, "enabled": enabled}
    if enabled:
        body["consent_version"] = PRIVACY_VERSION
    return await client.put("/api/memory/settings", json={**body, **extra})


def recent(runtime):
    (note,) = [
        m["content"]
        for m in runtime.session.messages
        if m["role"] == "system" and m["content"].startswith(MEMORY_NOTE)
    ]
    return json.loads(note[len(MEMORY_NOTE) :])["recent_readings"]


async def test_memory_requires_separate_current_consent_and_rejects_stale_pages(site):
    client, _, runtimes = site
    assert (await client.get("/api/memory")).status_code == 401
    await client.get("/api/session")
    assert (await client.get("/api/memory")).status_code == 403
    assert (await change(client, 0, True)).status_code == 403
    assert (await client.delete("/api/memory/facts/random")).status_code == 403
    await client.post("/api/chat", json={"message": "访客咨询"})
    assert not runtimes[-1].session.raw_inputs
    await register(client, keep=True)
    view = (await client.get("/api/memory")).json()
    assert view["settings"] == {"enabled": False, "generation": 0, "consent_version": None}
    assert view["privacy_version"] == PRIVACY_VERSION
    assert not recent(runtimes[-1])
    for invalid in (
        {"consent_version": None},
        {"consent_version": "outdated"},
        {"user_id": "another"},
        {"enabled": "true"},
        {"clear": True},
    ):
        result = await client.put(
            "/api/memory/settings",
            json={
                "enabled": True,
                "expected_generation": 0,
                "consent_version": PRIVACY_VERSION,
                **invalid,
            },
        )
        assert result.status_code == 422
    assert (await change(client, 0, True)).json()["settings"]["generation"] == 1
    assert not recent(runtimes[-1])
    assert len(runtimes[-1].store.recent_readings(runtimes[-1].session.user_id)) == 1
    stale = await change(client, 0, False, clear=True)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "memory_changed"
    assert (await client.get("/api/memory")).json()["settings"]["enabled"]


async def test_capture_uses_only_authorized_raw_messages_across_feature_pages(site):
    client, _, runtimes = site
    await register(client)
    chat = {"message": "下个月适合跳槽吗？", "system": "tarot"}
    saved = (await client.post("/api/chat", json=chat)).json()["reading"]
    root, tarot = runtimes
    assert not tarot.session.raw_inputs
    await change(client, 0, True)
    assert recent(root) == recent(tarot) == []
    reply = {
        "system": "tarot",
        "message": "第二张牌具体什么意思？",
        "reading_id": saved["reading_id"],
    }
    result = await client.post("/api/chat", json=reply)
    assert result.json()["reading"]["reading_id"] == saved["reading_id"]
    (raw,) = tarot.session.raw_inputs
    assert raw["text"] == reply["message"] and raw["generation"] == 1
    assert "我选择的牌阵" in tarot.session.user_messages[-1]
    assert "只追问历史解读" in tarot.session.user_messages[-1]
    await client.post("/api/chat", json={"message": "最近工作如何？"})
    assert root.session.raw_inputs
    assert (await change(client, 1, False)).status_code == 200
    assert all(not rt.session.raw_inputs and not recent(rt) for rt in (root, tarot))
    assert (await client.get(f"/api/readings/{saved['reading_id']}")).status_code == 200
    assert (await client.post("/api/chat", json=reply)).json()["reading"]
    assert not tarot.session.raw_inputs
    await change(client, 2, True)
    await client.post("/api/chat", json={"message": "重新开启后的问题"})
    assert [r["generation"] for r in root.session.raw_inputs] == [3]
    user = root.session.user_id
    assert not any(rows(root.store, t, user) for t in TABLES if t != "memory_fts")
    assert {row["kind"] for row in rows(root.store, "memory_fts", user)} == {"reading", "response"}
    cleared = await client.delete(
        "/api/session", headers={"X-Zhiming-Session-Epoch": root.session.id}
    )
    assert cleared.status_code == 200
    assert all(not rt.session.raw_inputs for rt in (root, tarot))
    assert all(not rt.session.allow_history_recall for rt in (root, tarot))
    assert not (await client.get("/api/memory")).json()["settings"]["enabled"]


async def test_existing_rows_are_private_and_manageable_while_disabled(site):
    client, app, runtimes = site
    await register(client)
    await change(client, 0, True)
    rt = runtimes[0]
    store, user = rt.store, rt.session.user_id
    add_fact(store, user, "one")
    add_fact(store, user, "old", status="superseded")
    add_episode(store, user, "only", [], [])
    add_job(store, user)
    async with client_for(app) as other:
        await register(other, "other@example.org")
        assert not (await other.get("/api/memory")).json()["facts"]
        # The same browser can switch accounts while an old dialog is still open.
        stale = {"X-Zhiming-Session-Epoch": rt.session.id}
        assert (await other.get("/api/memory", headers=stale)).status_code == 409
        result = await other.put(
            "/api/memory/settings",
            headers=stale,
            json={"enabled": False, "clear": True, "expected_generation": 0},
        )
        assert result.status_code == 409
        assert (await other.delete("/api/memory/facts/one")).status_code == 404
        epoch = (await other.get("/api/session")).json()["session_epoch"]
        download = await other.get("/api/export", headers={"X-Zhiming-Session-Epoch": epoch})
        assert not download.json()["memory"]["facts"]
        assert (await change(other, 0, False, clear=True)).status_code == 200
        assert rows(store, "memory_jobs", user)
    view = await change(client, 1, False)
    assert len(view.json()["facts"]) == 2
    assert not rows(store, "memory_jobs", user)
    downloaded = await client.get("/api/export", headers={"X-Zhiming-Session-Epoch": rt.session.id})
    exported = downloaded.json()["memory"]
    assert {f["status"] for f in exported["facts"]} == {"active", "superseded"}
    assert exported["episodes"][0]["digest"] == "private digest"
    assert "user_id" not in exported["facts"][0] and not exported["settings"]["enabled"]
    assert "private payload" not in downloaded.text
    deletion = await client.delete("/api/memory/facts/one")
    assert deletion.status_code == 200
    assert [r["fact_id"] for r in deletion.json()["facts"]] == ["old"]
    assert rows(store, "memory_tombstones", user)
    assert (await client.delete("/api/memory/facts/one")).status_code == 404
    cleared = await change(client, deletion.json()["settings"]["generation"], False, clear=True)
    assert cleared.status_code == 200
    assert not any(rows(store, t, user) for t in TABLES)
    assert (await client.get("/api/memory")).headers["cache-control"] == "no-store"


async def test_record_actions_require_the_initiating_page_and_keep_other_account_intact(site):
    client, app, runtimes = site
    await register(client)
    original = (await client.get("/api/session?system=tarot")).json()
    stale = {"X-Zhiming-Session-Epoch": original["session_epoch"]}
    async with client_for(app) as other:
        await register(other, "second@example.org")
        await change(other, 0, True)
        result = (
            await other.post("/api/chat", json={"message": "合成记录", "system": "tarot"})
        ).json()
        rid = result["reading"]["reading_id"]
        rt = runtimes[-1]
        add_fact(rt.store, rt.session.user_id, "retained")
        before = (await other.get("/api/memory")).json()
        for headers in ({}, {"X-Zhiming-Session-Epoch": ""}, stale):
            for method, path in (
                ("GET", "/api/export"),
                ("DELETE", "/api/session?system=tarot"),
                ("DELETE", "/api/readings"),
                ("DELETE", f"/api/readings/{rid}"),
            ):
                response = await other.request(method, path, headers=headers)
                assert response.status_code == 409
                assert response.json()["detail"]["code"] == "session_changed"
                assert "content-disposition" not in response.headers
                assert "synthetic evidence" not in response.text
        assert (await other.get("/api/memory")).json() == before
        assert (await other.get(f"/api/readings/{rid}")).status_code == 200
        # A feature page can export its own account, but a superseded page cannot.
        current = {"X-Zhiming-Session-Epoch": result["session_epoch"]}
        download = await other.get("/api/export", headers=current)
        assert download.json()["memory"]["facts"][0]["fact_id"] == "retained"
        restarted = await other.post("/api/new", json={"system": "tarot"})
        assert restarted.json()["session_epoch"] != result["session_epoch"]
        finished = (await other.get("/api/memory")).json()
        assert finished == {**before, "episodes": finished["episodes"]}
        (episode,) = finished["episodes"]
        assert episode["reading_ids"] == [rid] and episode["session_id"] == result["session_epoch"]
        assert (await other.get("/api/export", headers=current)).status_code == 409
        assert (await other.delete("/api/session", headers=current)).status_code == 409
        assert (await other.get("/api/memory")).json() == finished


async def test_busy_feature_rejects_memory_mutation_and_other_device_can_disable(site):
    client, app, runtimes = site
    await register(client)
    await change(client, 0, True)
    await client.get("/api/session?system=tarot")
    tarot = runtimes[-1]
    original = tarot.turn
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_turn(message, **kwargs):
        started.set()
        await finish.wait()
        return await original(message, **kwargs)

    tarot.turn = slow_turn
    async with client_for(app) as other:
        await login(other)
        pending = asyncio.create_task(
            client.post("/api/chat", json={"message": "这周工作如何？", "system": "tarot"})
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert (await change(other, 1, False, clear=True)).status_code == 409
        finally:
            finish.set()
            await pending
        assert tarot.session.raw_inputs
        assert (await change(other, 1, False)).status_code == 200
        assert not tarot.session.raw_inputs
        assert not (await client.get("/api/memory")).json()["settings"]["enabled"]


async def test_restart_and_account_deletion_clear_persistent_memory(project):
    app = create_web_app(root=project)
    async with app.router.lifespan_context(app), client_for(app) as client:
        await register(client)
        await change(client, 0, True)
        await client.post("/api/chat", json={"message": "抽一张牌"})
        cookies = dict(client.cookies)
    app = create_web_app(root=project)
    async with app.router.lifespan_context(app), client_for(app) as client:
        client.cookies.update(cookies)
        assert (await client.get("/api/memory")).json()["settings"]["enabled"]
        response = await client.post("/api/account/delete", json={"password": PASSWORD})
        assert response.status_code == 200
        client.cookies.update(cookies)
        assert (await client.get("/api/memory")).status_code == 401
