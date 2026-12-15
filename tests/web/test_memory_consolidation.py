"""Phase four lifecycles, grants and cancellation across the actual web endpoints."""

import asyncio
from contextlib import asynccontextmanager, closing

import pytest

pytest.importorskip("fastapi")

from app import create_runtime
from memory.store import Store
from tests.test_memory_consolidate import Writer
from tests.test_memory_storage import rows
from tests.web.test_accounts import PASSWORD, client_for, register
from tests.web.test_memory_management import change
from web import create_web_app


@asynccontextmanager
async def granted_site(project, writer):
    runtimes = []

    def make_runtime(**kwargs):
        rt = create_runtime(**kwargs, seed=42)
        runtimes.append(rt)
        return rt

    app = create_web_app(project, make_runtime, memory_writer_factory=lambda: writer)
    async with app.router.lifespan_context(app), client_for(app) as client:
        await register(client)
        assert (await change(client, 0, True)).status_code == 200
        yield client, runtimes


async def draw(client, text="我在找工作", **extra):
    result = await client.post("/api/chat", json=dict(message=text, system="tarot", **extra))
    assert result.status_code == 200 and result.json()["reading"]
    return result.json()


async def restart(client, **extra):
    response = await client.post("/api/new", json=dict(system="tarot", **extra))
    assert response.status_code == 200
    return response.json()


async def settled(writer):
    async with asyncio.timeout(4):
        while not writer.closed:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    "action", ["disable", "clear", "delete_fact", "delete_reading", "forget", "delete_account"]
)
async def test_background_writer_is_cancelled_on_invalidation(project, action):
    writer = Writer()
    writer.resume.clear()
    async with granted_site(project, writer) as (client, runtimes):
        if action == "delete_fact":
            from tests.test_memory_storage import add_fact

            add_fact(runtimes[0].store, runtimes[0].session.user_id, "target")
        rid = (await draw(client))["reading"]["reading_id"]
        epoch = (await restart(client))["session_epoch"]
        headers = {"X-Zhiming-Session-Epoch": epoch}
        await asyncio.wait_for(writer.started.wait(), 4)
        user = runtimes[-1].session.user_id
        if action in ("disable", "clear"):
            result = await change(client, 1, False, clear=action == "clear")
        elif action == "delete_fact":
            result = await client.delete("/api/memory/facts/target", headers=headers)
        elif action == "delete_reading":
            result = await client.delete(f"/api/readings/{rid}", headers=headers)
        elif action == "forget":
            result = await client.delete("/api/session", headers=headers)
        else:
            result = await client.post(
                "/api/account/delete", json={"password": PASSWORD}, headers=headers
            )
        assert result.status_code == 200
        await settled(writer)
        with closing(Store(project / "data/app.db")) as db:
            assert not rows(db, "memory_jobs", user)
            assert not rows(db, "memory_facts", user)
            if action not in {"disable", "delete_fact"}:
                assert not rows(db, "episodes", user)


@pytest.mark.parametrize(
    "action", ["logout", "shutdown", "switch", "clear", "deleted", "disable", "stale_input"]
)
async def test_release_and_invalid_input_are_not_conversation_completion(project, action):
    writer = Writer()
    async with granted_site(project, writer) as (client, runtimes):
        data = await draw(client, expected_generation=0 if action == "stale_input" else 1)
        uid = runtimes[0].session.user_id
        headers = {"X-Zhiming-Session-Epoch": data["session_epoch"]}
        if action == "logout":
            assert (await client.post("/api/account/logout", headers=headers)).status_code == 200
        elif action == "switch":
            assert (await register(client, "fresh@example.org")).status_code == 201
        elif action == "clear":
            assert (await client.delete("/api/session", headers=headers)).status_code == 200
        elif action == "deleted":
            assert (
                await client.post(
                    "/api/account/delete", json={"password": PASSWORD}, headers=headers
                )
            ).status_code == 200
        elif action == "disable":
            await change(client, 1, False)
            await change(client, 2, True)
            await restart(client)
        elif action == "stale_input":
            await restart(client)
    with closing(Store(project / "data/app.db")) as db:
        assert not writer.seen and not rows(db, "memory_jobs", uid)
        assert not rows(db, "memory_facts", uid) and not rows(db, "episodes", uid)


async def test_idle_ends_conversation_and_refreshes_next_session(project, monkeypatch):
    writer = Writer()
    async with granted_site(project, writer) as (client, runtimes):
        old = await draw(client)
        assert not writer.seen
        with monkeypatch.context() as patch:
            patch.setattr("web.MAX_IDLE", -1)
            await client.get("/privacy")
        await settled(writer)
        new = (await client.get("/api/session?system=tarot")).json()
        assert new["session_epoch"] != old["session_epoch"]
        snapshot = (await client.get("/api/memory")).json()
        assert snapshot["facts"][0]["value"] == "在找工作"
        assert len(snapshot["episodes"]) == 1 and len(writer.seen) == 1
        assert not rows(runtimes[-1].store, "memory_jobs", runtimes[-1].session.user_id)


async def test_explicit_withdrawal_before_end_suppresses_implicit_input(project):
    writer = Writer()
    async with granted_site(project, writer) as (client, runtimes):
        data = await draw(client)
        response = await client.post(
            "/api/memory/commands",
            headers={"X-Zhiming-Session-Epoch": data["session_epoch"]},
            json={"text": "忘掉我的工作状态", "expected_generation": 1},
        )
        assert response.status_code == 200
        await restart(client)
        assert not writer.seen
        rt = runtimes[-1]
        assert not rows(rt.store, "memory_jobs", rt.session.user_id)
        snapshot = (await client.get("/api/memory")).json()
        assert not snapshot["facts"] and len(snapshot["episodes"]) == 1
