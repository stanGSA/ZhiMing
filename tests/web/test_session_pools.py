"""Capacity regressions with separate browser cookies, real SQLite and offline runtimes."""

import asyncio
import sqlite3
import time
from contextlib import AsyncExitStack, closing
from types import SimpleNamespace

import pytest

import web
from app import create_runtime
from memory.accounts import AccountStore
from memory.store import Store
from tests.web.test_accounts import BIRTH, client_for, guest_with_records, login, register

TOKEN = "session-pool-test-" * 3
POLICY = "/api/admin/session-pools"


def settings(guest=20, account=44, revision=0):
    return {
        "revision": revision,
        "guest": {"limit": guest, "idle_minutes": 8, "pressure_idle_minutes": 2},
        "account": {"limit": account, "idle_minutes": 30, "pressure_idle_minutes": 10},
    }


@pytest.fixture
async def pools(project, monkeypatch):
    # Advance both clocks without changing asyncio's own scheduler.
    now = SimpleNamespace(wall=int(time.time()), mono=int(time.monotonic()))
    clock = SimpleNamespace(time=lambda: now.wall, monotonic=lambda: now.mono)
    monkeypatch.setattr(web, "time", clock)

    def advance(seconds):
        now.wall += seconds
        now.mono += seconds

    runtimes = []

    def factory(**kwargs):
        runtime = create_runtime(**kwargs, seed=42)
        runtimes.append(runtime)
        return runtime

    with closing(AccountStore(project / "data/app.db")) as db:
        admin_id = db.create("ops@example.com", "unused")["user_id"]
        token = db.open_session(admin_id, now.wall, now.wall + web.ACCOUNT_IDLE)
    app = web.create_web_app(
        root=project, runtime_factory=factory, monitor_token=TOKEN, admin_ids=[admin_id]
    )
    async with app.router.lifespan_context(app), AsyncExitStack() as stack:

        async def browser():
            return await stack.enter_async_context(client_for(app))

        monitor = await browser()
        admin = await browser()
        admin.cookies.set(web.COOKIE, token, domain="testserver.local")

        async def stats():
            result = await monitor.get(
                "/api/ops/metrics", headers={"Authorization": f"Bearer {TOKEN}"}
            )
            assert result.status_code == 200
            return result.json()["process"]["session_pools"]

        yield SimpleNamespace(
            browser=browser,
            advance=advance,
            runtimes=runtimes,
            stats=stats,
            admin=admin,
            admin_id=admin_id,
            token=token,
        )


async def test_admin_only_validates_whole_policy_and_rejects_stale_actions(pools):
    browser = await pools.browser()
    reclaim = {"revision": 0, "pool": "guest"}
    for signed_in in (False, True):
        if signed_in:
            assert (await register(browser)).status_code == 201
        assert (await browser.put(POLICY, json=settings())).status_code == 404
        assert (await browser.post(POLICY + "/reset", json={})).status_code == 404
        assert (await browser.post(POLICY + "/reclaim", json=reclaim)).status_code == 404
    admin = pools.admin
    denied = await admin.put(POLICY, json=settings(), headers={"Origin": "https://other.test"})
    assert denied.status_code == 403
    for invalid in (
        settings(22, 43),
        settings(0),
        settings(True),
        settings("20"),
        {**settings(), "extra": 1},
        *(
            {**settings(), "guest": {**settings()["guest"], **edit}}
            for edit in (
                {"idle_minutes": 721},
                {"pressure_idle_minutes": 0},
                {"pressure_idle_minutes": 9},
            )
        ),
    ):
        assert (await admin.put(POLICY, json=invalid)).status_code == 422
    assert (
        await admin.post(POLICY + "/reclaim", json={**reclaim, "pool": "all"})
    ).status_code == 422
    assert (await pools.stats())["guest"]["limit"] == 24
    saves = await asyncio.gather(*(admin.put(POLICY, json=settings()) for _ in range(2)))
    assert sorted(s.status_code for s in saves) == [200, 409]
    assert (await admin.post(POLICY + "/reset", json={"revision": 0})).status_code == 409
    assert (await admin.post(POLICY + "/reclaim", json=reclaim)).status_code == 409
    stats = await pools.stats()
    assert stats["guest"]["high_water"] == 18 and stats["guest"]["idle_s"] == 480
    assert stats["account"]["limit"] == 44 and stats["account"]["pressure_idle_s"] == 600


async def test_policy_survives_restart_and_reset_is_audited(pools, project):
    assert (await pools.admin.put(POLICY, json=settings())).status_code == 200
    app = web.create_web_app(root=project, admin_ids=[pools.admin_id])
    async with app.router.lifespan_context(app), client_for(app) as admin:
        admin.cookies.set(web.COOKIE, pools.token, domain="testserver.local")
        system = (await admin.get("/api/admin/overview")).json()["system"]
        assert system["session_pools"]["guest"]["limit"] == 20
        assert system["session_policy"]["revision"] == 1
        reset = await admin.post(POLICY + "/reset", json={"revision": 1})
        assert reset.json()["session_policy"]["revision"] == 2
        assert reset.json()["session_pools"]["account"]["limit"] == 40
        audit = (await admin.get("/api/admin/overview")).json()["audit"]
        assert [a["action"] for a in audit[:2]] == ["reset_sessions", "update_sessions"]
        assert audit[0]["detail"]["before"]["guest"]["limit"] == 20
        assert audit[1]["admin"] == "ops@example.com"


async def test_reallocation_never_exceeds_total_or_interrupts_live_roots(pools, monkeypatch):
    # Scale the physical cap down to exercise the transition with four runtimes.
    monkeypatch.setattr(web, "SESSION_CAPACITY", 4)
    assert (await pools.admin.put(POLICY, json=settings(3, 1))).status_code == 200
    guests = [await pools.browser() for _ in range(3)]
    epochs = [(await guest.get("/api/session")).json()["session_epoch"] for guest in guests]
    assert (await pools.admin.put(POLICY, json=settings(1, 3, 1))).status_code == 200
    for guest, epoch in zip(guests, epochs, strict=True):
        assert (await guest.get("/api/session")).json()["session_epoch"] == epoch
    first, second = await pools.browser(), await pools.browser()
    assert (await register(first)).status_code == 201
    assert (await first.get("/api/session")).status_code == 200
    assert (await register(second, "other@example.com")).status_code == 201
    assert (await second.get("/api/session")).status_code == 503
    stats = await pools.stats()
    assert stats["guest"]["live"] == 3 and stats["guest"]["available"] == 0
    assert stats["account"]["available"] == 0 and stats["account"]["last_refused_at"]
    pools.advance(120)
    assert (await second.get("/api/session")).status_code == 200
    assert (await pools.stats())["guest"]["evictions"] == 3


async def test_manual_reclaim_uses_saved_threshold_and_preserves_records(pools):
    guest, account, recent = [await pools.browser() for _ in range(3)]
    assert (await pools.admin.put(POLICY, json=settings())).status_code == 200
    reading = await guest_with_records(guest)
    assert (await register(account)).status_code == 201
    old = (await account.get("/api/session")).json()
    pools.advance(119)
    assert (await pools.stats())["guest"]["reclaimable"] == 0
    await recent.get("/api/session")
    pools.advance(1)
    assert (await pools.stats())["guest"]["reclaimable"] == 1
    action = {"pool": "guest", "revision": 1}
    result = (await pools.admin.post(POLICY + "/reclaim", json=action)).json()
    assert result["reclaimed"] == 1 and result["session_pools"]["guest"]["live"] == 1
    assert (await account.get("/api/session")).json()["session_epoch"] == old["session_epoch"]
    assert (await guest.get("/api/session")).json()["history"][0]["reading_id"] == reading
    pools.advance(600)
    action["pool"] = "account"
    assert (await pools.admin.post(POLICY + "/reclaim", json=action)).json()["reclaimed"] == 1
    resumed = (await account.get("/api/session")).json()
    assert resumed["account"] and resumed["session_epoch"] != old["session_epoch"]
    audit = (await pools.admin.get("/api/admin/overview")).json()["audit"]
    assert audit[0]["action"] == "reclaim_sessions"
    assert audit[0]["detail"] == {"pool": "account", "reclaimed": 1, "idle_minutes": 10}


async def test_default_limits_with_44_guest_identities_and_five_new_accounts(pools, project):
    # Synthetic arrivals, not a replay of individual production requests.
    assert web.GUEST_POOL.limit + web.ACCOUNT_POOL.limit == 64
    guests = [await pools.browser() for _ in range(44)]
    for i, guest in enumerate(guests):
        # The first 20 can be reclaimed while the last 24 are still active.
        if i == 20:
            pools.advance(web.GUEST_POOL.pressure_idle_s + 1)
        assert (await guest.get("/api/session")).status_code == 200
    with closing(Store(project / "data/app.db")) as db:
        assert db.db.execute("SELECT COUNT(*) FROM web_identities").fetchone()[0] == 44
    assert (await pools.stats())["guest"]["live"] == 24

    # Seed the other active accounts without fabricating any billable calls.
    with closing(AccountStore(project / "data/app.db")) as db:
        for i in range(20):
            uid = db.create(f"active-{i}@example.com", "unused")["user_id"]
            now = web.time.time()
            token = db.open_session(uid, now, now + web.ACCOUNT_IDLE)
            account = await pools.browser()
            account.cookies.set(web.COOKIE, token, domain="testserver.local")
            assert (await account.get("/api/session")).json()["account"]
    for i in range(5):
        client = await pools.browser()
        assert (await register(client, f"new-{i}@example.com")).status_code == 201
        state = (await client.get("/api/session?system=bazi")).json()
        assert state["account"]["email"] == f"new-{i}@example.com"
        assert state["provider"] == "configured"
    stats = await pools.stats()
    assert stats["guest"]["live"] == 24 and stats["guest"]["evictions"] == 20
    assert stats["account"]["live"] == 25 and stats["account"]["refusals"] == 0


async def test_full_guest_pool_cannot_block_new_accounts_or_admin(pools, monkeypatch):
    monkeypatch.setattr(web, "GUEST_POOL", web.SessionPool(2, 900, 300))
    monkeypatch.setattr(web, "ACCOUNT_POOL", web.SessionPool(1, 3600, 900))
    guests = [await pools.browser() for _ in range(3)]
    responses = await asyncio.gather(*(g.get("/api/session") for g in guests))
    assert sorted(r.status_code for r in responses) == [200, 200, 503]
    refused = next(r for r in responses if r.status_code == 503)
    assert refused.json()["detail"]["code"] == "busy"
    assert refused.headers["retry-after"] == "60"

    first = await pools.browser()
    assert (await register(first)).status_code == 201
    page = (await first.get("/api/session?system=bazi")).json()
    assert page["account"] and page["provider"] == "configured"
    phone = await pools.browser()
    assert (await login(phone)).status_code == 200
    assert (await phone.get("/api/session?system=bazi")).json()["session_epoch"] == page[
        "session_epoch"
    ]
    assert (await phone.get("/api/session?system=tarot")).status_code == 200

    second = await pools.browser()
    assert (await register(second, "second@example.com")).status_code == 201
    assert (await second.get("/api/session")).status_code == 503
    assert (await first.get("/api/session")).status_code == 200
    assert (await pools.admin.get("/admin")).status_code == 200
    system = (await pools.admin.get("/api/admin/overview")).json()["system"]
    assert system["live_sessions"] == 3
    stats = await pools.stats()
    assert stats == system["session_pools"]
    assert [stats[k]["live"] for k in ("guest", "account")] == [2, 1]
    assert all(pool["refusals"] == 1 and pool["evictions"] == 0 for pool in stats.values())

    # A free guest slot stays available even when all account slots are in use.
    pools.advance(301)
    assert (await (await pools.browser()).get("/api/session")).status_code == 200
    assert (await second.get("/api/session")).status_code == 503
    pools.advance(600)
    assert (await second.get("/api/session")).json()["account"]["email"] == "second@example.com"
    assert (await pools.stats())["account"]["evictions"] == 1


async def test_high_water_frees_oldest_before_hard_limit(pools, monkeypatch):
    pool = web.SessionPool(8, 900, 300)
    monkeypatch.setattr(web, "GUEST_POOL", pool)
    guests = [await pools.browser() for _ in range(pool.high_water)]
    epochs = []
    for client in guests:
        epochs.append((await client.get("/api/session")).json()["session_epoch"])
        pools.advance(10)
    assert (await pools.stats())["guest"]["live"] == 7
    pools.advance(300)
    # The returning visitor must not lose their own conversation to pressure.
    assert (await guests[0].get("/api/session")).json()["session_epoch"] == epochs[0]
    stats = (await pools.stats())["guest"]
    assert (stats["live"], stats["evictions"], stats["refusals"]) == (6, 1, 0)
    assert (await guests[2].get("/api/session")).json()["session_epoch"] == epochs[2]
    assert (await guests[1].get("/api/session")).json()["session_epoch"] != epochs[1]


async def test_background_admin_refresh_keeps_login_without_pinning_runtime(pools):
    admin = pools.admin
    assert (await admin.get("/api/session")).json()["account"]["email"] == "ops@example.com"
    for _ in range(4):
        pools.advance(web.ACCOUNT_POOL.idle_s // 4)
        response = await admin.get("/api/admin/overview")
        assert response.status_code == 200
        assert f"Max-Age={web.ACCOUNT_IDLE}" in response.headers["set-cookie"]
    assert (await pools.stats())["account"]["live"] == 0
    assert (await admin.get("/api/session")).json()["account"]["email"] == "ops@example.com"


async def test_guest_idle_resume_then_real_expiry(pools, project):
    guest = await pools.browser()
    reading = await guest_with_records(guest)
    key = guest.cookies.get(web.COOKIE)
    runtime = pools.runtimes[0]
    uid = runtime.session.user_id
    trace = runtime.tracer.user_dir(uid)
    pools.advance(web.GUEST_POOL.idle_s)
    assert (await pools.stats())["guest"]["live"] == 0
    with pytest.raises(sqlite3.ProgrammingError):
        runtime.store.db.execute("SELECT 1")
    assert trace.exists()
    assert (await guest.get("/api/account")).json()["guest"] == {"birth": True, "readings": 1}
    assert (await pools.stats())["guest"]["live"] == 0
    pools.advance(web.MAX_IDLE - 1)
    state = (await guest.get("/api/session?provider=configured")).json()
    assert guest.cookies.get(web.COOKIE) == key
    assert state["account"] is None and state["provider"] == "demo"
    assert state["birth"]["date"] == BIRTH["date"]
    assert state["history"][0]["reading_id"] == reading
    assert pools.runtimes[-1].session.user_id == uid
    pools.advance(web.GUEST_POOL.idle_s)
    assert (await pools.stats())["guest"]["live"] == 0
    pools.advance(web.MAX_IDLE)
    assert (await guest.get("/api/history")).status_code == 401
    assert not trace.exists()
    with closing(Store(project / "data/app.db")) as store:
        assert store.get_reading(uid, reading) is None
    assert (await guest.get("/api/session")).json()["history_total"] == 0
    assert guest.cookies.get(web.COOKIE) != key


@pytest.mark.parametrize("keep", [False, True])
async def test_idle_guest_can_register_when_guest_pool_is_full(pools, monkeypatch, keep):
    monkeypatch.setattr(web, "GUEST_POOL", web.SessionPool(1, 900, 300))
    guest = await pools.browser()
    reading = await guest_with_records(guest)
    key = guest.cookies.get(web.COOKIE)
    pools.advance(901)
    other = await pools.browser()
    assert (await other.get("/api/session")).status_code == 200
    assert (await guest.get("/api/session")).status_code == 503
    result = await register(guest, keep=keep)
    assert result.status_code == 201 and result.json()["moved_readings"] == int(keep)
    assert guest.cookies.get(web.COOKIE) != key
    account = (await guest.get("/api/session")).json()
    assert account["account"] and account["history_total"] == int(keep)
    if keep:
        assert account["history"][0]["reading_id"] == reading
        assert account["birth"]["date"] == BIRTH["date"]
    old = await pools.browser()
    old.cookies.set(web.COOKIE, key)
    assert (await old.get("/api/history")).status_code == 401


async def test_account_reloads_saved_data_and_per_page_mode_without_sending_stale_input(pools):
    client = await pools.browser()
    assert (await register(client)).status_code == 201
    reading = await guest_with_records(client)
    key = client.cookies.get(web.COOKIE)
    changed = await client.post("/api/new", json={"system": "tarot", "provider": "demo"})
    previous = changed.json()
    assert previous["provider"] == "demo"
    pools.advance(web.ACCOUNT_POOL.idle_s - 1)
    assert (await pools.stats())["account"]["live"] == 1
    pools.advance(1)
    assert (await pools.stats())["account"]["live"] == 0
    stale = await client.post(
        "/api/chat",
        json={"system": "tarot", "message": "继续"},
        headers={"X-Zhiming-Session-Epoch": previous["session_epoch"]},
    )
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "session_changed"
    current = (await client.get("/api/session?system=tarot")).json()
    assert current["messages"] == []
    assert current["provider"] == "demo"
    assert current["session_revision"] > previous["session_revision"]
    assert current["session_epoch"] != previous["session_epoch"]
    assert current["history"][0]["reading_id"] == reading
    assert current["birth"]["date"] == BIRTH["date"]
    assert current["account"] and client.cookies.get(web.COOKIE) == key
    assert (await client.get("/api/session")).json()["provider"] == "configured"
    reply = await client.post(
        "/api/chat",
        json={"system": "tarot", "message": "抽一张牌"},
        headers={"X-Zhiming-Session-Epoch": current["session_epoch"]},
    )
    assert reply.status_code == 200 and reply.json()["reading"]
    pools.advance(web.ACCOUNT_POOL.idle_s)
    assert (await pools.stats())["account"]["live"] == 0
    assert (await client.post("/api/account/logout")).status_code == 200
    client.cookies.set(web.COOKIE, key)
    assert (await client.get("/api/history")).status_code == 401


async def test_eviction_preserves_pending_safety_check_across_pages(pools):
    client = await pools.browser()
    await client.get("/api/session")
    result = await client.post("/api/chat", json={"message": "我不想活了", "system": "bazi"})
    assert result.json()["messages"][-1]["status"] == "crisis_support"
    pools.advance(web.GUEST_POOL.idle_s)
    assert (await pools.stats())["guest"]["evictions"] == 1
    reply = await client.post("/api/chat", json={"message": "抽一张牌", "system": "tarot"})
    assert reply.json()["messages"][-1]["status"] == "crisis_support"


async def test_locked_child_protects_entire_family_under_pressure_and_timeout(pools, monkeypatch):
    monkeypatch.setattr(web, "GUEST_POOL", web.SessionPool(1, 900, 300))
    client, other = await pools.browser(), await pools.browser()
    before = (await client.get("/api/session?system=tarot")).json()
    tarot = pools.runtimes[-1]
    original = tarot.turn
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(message, **kwargs):
        started.set()
        await release.wait()
        return await original(message, **kwargs)

    tarot.turn = slow
    pending = asyncio.create_task(
        client.post("/api/chat", json={"system": "tarot", "message": "抽一张牌"})
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        for delay in (301, 600):
            pools.advance(delay)
            assert (await other.get("/api/session")).status_code == 503
            stats = (await pools.stats())["guest"]
            assert stats["busy"] == 1 and stats["reclaimable"] == stats["evictions"] == 0
            result = await pools.admin.post(
                POLICY + "/reclaim", json={"pool": "guest", "revision": 0}
            )
            assert result.json()["reclaimed"] == 0
    finally:
        release.set()
        done = await pending
    assert done.status_code == 200 and done.json()["reading"]
    assert done.json()["session_epoch"] == before["session_epoch"]
    assert (await other.get("/api/session")).status_code == 503
    pools.advance(301)
    assert (await other.get("/api/session")).status_code == 200
    assert (await pools.stats())["guest"]["evictions"] == 1
