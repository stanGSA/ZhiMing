"""Accounts: registration, sign-in, cloud-kept records, guest hand-over and account removal."""

import json
import shutil
import sqlite3
import time
from pathlib import Path

import httpx
import pytest

pytest.importorskip("fastapi")

from app import create_runtime
from memory.accounts import PRIVACY_VERSION, AccountStore, hash_password, verify_password
from memory.store import Store
from web import ACCOUNT_IDLE, MAX_IDLE, create_web_app

HEADERS = {"X-Zhiming-Client": "web", "Origin": "http://testserver"}
EMAIL = "cloud@example.com"
PASSWORD = "abc12345"
BIRTH = {"date": "2001-11-25", "time": "10:11", "location_id": "1803361"}


def client_for(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=HEADERS
    )


@pytest.fixture
async def site(project):
    runtimes = []

    def factory(**kwargs):
        runtime = create_runtime(**kwargs, seed=42)
        runtimes.append(runtime)
        return runtime

    app = create_web_app(root=project, runtime_factory=factory)
    async with app.router.lifespan_context(app):
        async with client_for(app) as client:
            yield client, app, runtimes


async def register(client, email=EMAIL, keep=False, **extra):
    return await client.post(
        "/api/account/register",
        json={
            "email": email,
            "password": PASSWORD,
            "accept_privacy": True,
            "keep_guest_records": keep,
            **extra,
        },
    )


async def login(client, email=EMAIL, password=PASSWORD, keep=False):
    return await client.post(
        "/api/account/login",
        json={"email": email, "password": password, "keep_guest_records": keep},
    )


async def guest_with_records(client):
    await client.get("/api/session")
    await client.put("/api/birth", json=BIRTH)
    reading = (await client.post("/api/chat", json={"message": "下个月的重心"})).json()
    return reading["reading"]["reading_id"]


def database(project):
    return Store(project / "data/app.db")


def test_register_after_memory_rollback(tmp_path):
    """Databases opened by the archived version have three extra account columns."""
    store = AccountStore(tmp_path / "app.db")
    try:
        store.db.executescript("""
            ALTER TABLE accounts ADD COLUMN memory_enabled INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE accounts ADD COLUMN memory_consent_version TEXT;
            ALTER TABLE accounts ADD COLUMN memory_generation INTEGER NOT NULL DEFAULT 0;
        """)
        user = store.create(EMAIL, hash_password(PASSWORD))
        assert store.get(user["user_id"])["email"] == EMAIL
        row = store.db.execute(
            "SELECT memory_enabled, memory_consent_version, memory_generation "
            "FROM accounts WHERE user_id=?",
            (user["user_id"],),
        ).fetchone()
        assert tuple(row) == (0, None, 0)
    finally:
        store.close()


def test_passwords_are_salted_scrypt_hashes():
    first, second = hash_password(PASSWORD), hash_password(PASSWORD)
    assert first.startswith("scrypt$") and first != second
    assert PASSWORD not in first
    assert verify_password(PASSWORD, first) and not verify_password("abc12346", first)
    assert not verify_password(PASSWORD, "scrypt$broken") and not verify_password(PASSWORD, "")


async def test_register_keeps_guest_records_and_birth(site, project):
    client, _, runtimes = site
    reading_id = await guest_with_records(client)
    guest_id = runtimes[0].session.user_id
    info = (await client.get("/api/account")).json()
    assert info == {"account": None, "guest": {"readings": 1, "birth": True}}

    created = await register(client, keep=True)
    assert created.status_code == 201
    assert created.json()["account"]["email"] == EMAIL
    assert created.json()["moved_readings"] == 1
    cookie = created.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert f"Max-Age={ACCOUNT_IDLE}" in cookie

    state = (await client.get("/api/session")).json()
    assert state["account"]["email"] == EMAIL
    assert state["birth"]["date"] == BIRTH["date"]
    assert [item["reading_id"] for item in state["history"]] == [reading_id]
    assert state["history_total"] == 1
    saved = (await client.get(f"/api/readings/{reading_id}")).json()
    assert saved["question"].startswith("下个月的重心")
    store = database(project)
    try:
        # Nothing is left under the guest identity, and the account has no idle deadline.
        assert store.get_reading(guest_id, reading_id) is None
        assert store.get_web_birth(guest_id) is None
        leases = [row[0] for row in store.db.execute("SELECT user_id FROM web_identities")]
        assert guest_id not in leases
        assert not any(user_id.startswith("acct-") for user_id in leases)
    finally:
        store.close()


async def test_register_without_keeping_deletes_guest_records(site, project):
    client, _, runtimes = site
    reading_id = await guest_with_records(client)
    guest = runtimes[0]
    traces = guest.tracer.user_dir(guest.session.user_id)
    assert traces.exists()
    assert (await register(client)).json()["moved_readings"] == 0
    state = (await client.get("/api/session")).json()
    assert state["history"] == [] and state["birth"]["date"] is None
    assert (await client.get(f"/api/readings/{reading_id}")).status_code == 404
    store = database(project)
    try:
        assert store.recent_readings(guest.session.user_id) == []
        assert store.get_profile(guest.session.user_id) == {"version": 0}
    finally:
        store.close()
    assert not traces.exists()


async def test_account_records_survive_a_restart(project):
    def factory(**kwargs):
        return create_runtime(**kwargs, seed=42)

    first = create_web_app(root=project, runtime_factory=factory)
    async with first.router.lifespan_context(first), client_for(first) as client:
        reading_id = await guest_with_records(client)
        await register(client, keep=True)
        before = (await client.get("/api/session")).json()
        cookies = dict(client.cookies)
    restarted = create_web_app(root=project, runtime_factory=factory)
    async with restarted.router.lifespan_context(restarted), client_for(restarted) as client:
        client.cookies.update(cookies)
        entrance = await client.get("/", follow_redirects=False)
        assert entrance.status_code == 303 and entrance.headers["location"] == "/ask"
        after = (await client.get("/api/session")).json()
        assert after["account"] == before["account"]
        assert after["instance"] != before["instance"]
        assert after["birth"] == before["birth"]
        assert after["birth_version"] == before["birth_version"]
        assert [item["reading_id"] for item in after["history"]] == [reading_id]
        restored = (await client.get(f"/api/readings/{reading_id}")).json()
        assert restored["stale"] is False


async def test_account_rules_and_duplicate_emails(site):
    client, _, _ = site
    for body, code in (
        ({"email": "a"}, "invalid_email"),
        ({"email": "云端用户"}, "invalid_email"),
        ({"email": "user@localhost"}, "invalid_email"),
        ({"email": "user @example.com"}, "invalid_email"),
        ({"email": ".user@example.com"}, "invalid_email"),
        ({"email": "user..a@example.com"}, "invalid_email"),
        ({"email": "user@example.c"}, "invalid_email"),
        ({"email": "valid@example.com", "password": "short1"}, "weak_password"),
        ({"email": "valid@example.com", "password": "onlyletters"}, "weak_password"),
        ({"email": "valid1@example.com", "password": "valid1@example.com"}, "weak_password"),
        ({"email": "valid@example.com", "accept_privacy": False}, "privacy_consent_required"),
    ):
        response = await client.post(
            "/api/account/register",
            json={"email": "x@example.com", "password": PASSWORD, "accept_privacy": True, **body},
        )
        assert response.status_code == 422, body
        assert response.json()["detail"]["code"] == code
    created = await register(client, "Stan_1@Example.com")
    assert created.status_code == 201
    assert created.json()["account"]["email"] == "stan_1@example.com"
    await client.post("/api/account/logout")
    # Emails are unique regardless of case and full-width forms.
    taken = await register(client, "ｓｔａｎ_1@example.com")
    assert taken.status_code == 409 and taken.json()["detail"]["code"] == "email_taken"
    assert (await login(client, "STAN_1@EXAMPLE.COM")).status_code == 200


async def test_legacy_non_email_account_can_still_sign_in(site, project):
    client, _, _ = site
    accounts = AccountStore(project / "data/app.db")
    try:
        accounts.create("老用户", hash_password(PASSWORD))
    finally:
        accounts.close()
    signed = await login(client, "老用户")
    assert signed.status_code == 200
    assert signed.json()["account"]["email"] == "老用户"
    assert (await client.get("/api/session")).json()["account"]["email"] == "老用户"


async def test_failed_sign_ins_are_limited(site):
    client, _, _ = site
    await register(client)
    await client.post("/api/account/logout")
    for _ in range(5):
        failed = await login(client, password="wrong-pass1")
        assert failed.status_code == 401
        assert failed.json()["detail"] == {
            "code": "invalid_credentials",
            "message": "邮箱或密码不正确。",
        }
    limited = await login(client)
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 0
    assert limited.json()["detail"]["code"] == "rate_limited"
    unknown = await login(client, "never@example.com")
    assert unknown.json()["detail"]["code"] == "invalid_credentials"


async def test_two_browsers_share_an_account_until_the_password_changes(site):
    client, app, _ = site
    await register(client)
    await client.put("/api/birth", json=BIRTH)
    async with client_for(app) as phone:
        assert (await login(phone)).status_code == 200
        shared = (await phone.get("/api/session")).json()
        assert shared["birth"]["date"] == BIRTH["date"]
        reading = (await phone.post("/api/chat", json={"message": "抽一张牌"})).json()
        mine = (await client.get("/api/session")).json()
        assert mine["history"][0]["reading_id"] == reading["reading"]["reading_id"]

        wrong = await client.post(
            "/api/account/password",
            json={"current_password": "not-it-123", "new_password": "newpass123"},
        )
        assert wrong.status_code == 403 and wrong.json()["detail"]["code"] == "wrong_password"
        changed = await client.post(
            "/api/account/password",
            json={"current_password": PASSWORD, "new_password": "newpass123"},
        )
        assert changed.json() == {"ok": True, "signed_out_elsewhere": 1}
        refused = await phone.post("/api/chat", json={"message": "再问"})
        assert refused.status_code == 401
        assert refused.json()["detail"]["code"] == "session_expired"
        # Reloading the page there starts a guest session; the account is not reachable.
        assert (await phone.get("/api/session")).json()["account"] is None
    assert (await client.get("/api/session")).json()["account"]["email"] == EMAIL
    await client.post("/api/account/logout")
    assert (await login(client)).status_code == 401
    assert (await login(client, password="newpass123")).status_code == 200


async def test_logout_and_account_deletion(site, project):
    client, _, runtimes = site
    await register(client)
    await client.put("/api/birth", json=BIRTH)
    await client.post("/api/chat", json={"message": "抽一张牌"})
    user_id = runtimes[-1].session.user_id
    assert user_id.startswith("acct-")
    traces = runtimes[-1].tracer.user_dir(user_id)
    assert traces.exists()

    out = await client.post("/api/account/logout")
    assert out.status_code == 200 and "zhiming_session=" in out.headers["set-cookie"]
    assert (await client.get("/api/account")).json()["account"] is None
    guest = (await client.get("/api/session")).json()
    assert guest["account"] is None and guest["history"] == []
    assert (await client.post("/api/account/logout")).json()["detail"]["code"] == "not_signed_in"

    await login(client)
    assert (await client.get("/api/session")).json()["history_total"] == 1
    refused = await client.post("/api/account/delete", json={"password": "wrong-pass1"})
    assert refused.status_code == 403
    deleted = await client.post("/api/account/delete", json={"password": PASSWORD})
    assert deleted.status_code == 200
    assert (await client.get("/api/account")).json()["account"] is None
    assert (await login(client)).status_code == 401
    store, accounts = database(project), AccountStore(project / "data/app.db")
    try:
        assert store.recent_readings(user_id) == [] and store.get_web_birth(user_id) is None
        assert accounts.get(user_id) is None
        assert accounts.db.execute("SELECT COUNT(*) FROM account_sessions").fetchone()[0] == 0
    finally:
        store.close()
        accounts.close()
    assert not traces.exists()


async def test_guest_cleanup_never_touches_accounts(project, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr("web.time.time", lambda: now[0])
    app = create_web_app(root=project, runtime_factory=lambda **k: create_runtime(**k, seed=42))
    async with app.router.lifespan_context(app), client_for(app) as owner:
        await register(owner)
        await owner.post("/api/chat", json={"message": "抽一张牌"})
        async with client_for(app) as guest:
            await guest.get("/api/session")
            await guest.post("/api/chat", json={"message": "抽一张牌"})
            now[0] += MAX_IDLE + 1
            assert (await guest.post("/api/chat", json={"message": "再问"})).status_code == 401
        assert (await owner.get("/api/session")).json()["history_total"] == 1
        # A login unused for its whole lifetime ends; the records stay for the next sign-in.
        now[0] += ACCOUNT_IDLE + 1
        expired = await owner.post("/api/chat", json={"message": "再问"})
        assert expired.json()["detail"]["code"] == "session_expired"
        await login(owner)
        assert (await owner.get("/api/session")).json()["history_total"] == 1


async def test_login_merges_guest_records_and_marks_other_births_stale(project):
    store = database(project)
    try:
        account, guest = "acct-merge", "web-merge"
        own = {**BIRTH, "unknown_time": False}
        other = {**own, "date": "1990-01-01"}
        store.save_web_birth(account, own, 4)
        store.save_web_birth(guest, other, 9)
        store.update_profile_fields(account, {"birth_local_dt": "2001-11-25 10:11"}, "账号")
        store.update_profile_fields(guest, {"birth_local_dt": "1990-01-01 10:11"}, "访客")
        for reading_id, birth in (("same", own), ("other", other)):
            store.db.execute(
                "INSERT INTO readings(reading_id,user_id,session_id,question,question_type,"
                "systems_used,signals_json,output_json,kb_version,profile_version,mode,"
                "created_at,birth_context_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    reading_id,
                    guest,
                    "s",
                    "问",
                    "general",
                    '["bazi"]',
                    "[]",
                    json.dumps({"summary": "答"}),
                    "kb",
                    1,
                    "single",
                    "2026-10-29T00:00:00",
                    json.dumps({"version": 9, "birth": birth}),
                ),
            )
        store.db.commit()
        moved = store.merge_user(guest, account, lambda a, b: a == b)
        assert moved == {"readings": 2, "adopted_birth": False}
        # The account keeps its own birth and profile; readings follow its revision.
        assert store.get_web_birth(account) == (own, 4)
        assert store.get_profile(account)["birth_local_dt"] == "2001-11-25 10:11"
        assert store.get_reading(account, "same")["birth_context_json"]["version"] == 4
        assert store.get_reading(account, "other")["birth_context_json"]["version"] == -1
        assert store.get_profile(guest) == {"version": 0}
        assert store.get_web_birth(guest) is None
    finally:
        store.close()


async def guest_with_two_trace_files(client, runtimes):
    """A guest whose ask and tarot conversations each wrote a trace file."""
    reading_id = await guest_with_records(client)
    await client.post("/api/chat", json={"message": "抽一张牌", "system": "tarot"})
    guest = runtimes[0]
    traces = guest.tracer.user_dir(guest.session.user_id)
    assert len(list(traces.glob("*.jsonl"))) == 2
    return reading_id, guest.session.user_id, traces


def account_count(project):
    accounts = AccountStore(project / "data/app.db")
    try:
        return accounts.db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    finally:
        accounts.close()


async def test_a_failed_trace_copy_keeps_the_originals(site, project, monkeypatch):
    client, _, runtimes = site
    reading_id, guest_id, traces = await guest_with_two_trace_files(client, runtimes)
    before = sorted(path.name for path in traces.glob("*.jsonl"))
    real_copy, copies = shutil.copyfile, []

    def second_copy_fails(source, target):
        if Path(source).suffix == ".jsonl" and Path(source).parent == traces:
            copies.append(source)
            if len(copies) == 2:
                raise PermissionError("file in use")
        return real_copy(source, target)

    monkeypatch.setattr(shutil, "copyfile", second_copy_fails)
    refused = await register(client, keep=True)
    monkeypatch.setattr(shutil, "copyfile", real_copy)
    assert refused.status_code == 503
    assert refused.json()["detail"]["code"] == "records_not_moved"
    # No original was moved, the account was not kept and the guest carries on.
    assert sorted(path.name for path in traces.glob("*.jsonl")) == before
    assert account_count(project) == 0
    state = (await client.get("/api/session")).json()
    assert state["account"] is None and state["history_total"] == 2
    store = database(project)
    try:
        assert store.get_reading(guest_id, reading_id) is not None
        assert guest_id in [r[0] for r in store.db.execute("SELECT user_id FROM web_identities")]
    finally:
        store.close()
    retried = await register(client, keep=True)
    assert retried.status_code == 201 and retried.json()["moved_readings"] == 2
    assert not traces.exists()


async def test_a_failed_merge_removes_the_new_account(site, project, monkeypatch):
    client, _, runtimes = site
    reading_id, guest_id, traces = await guest_with_two_trace_files(client, runtimes)

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "merge_user", locked)
    failed = await register(client, keep=True)
    monkeypatch.undo()
    assert failed.status_code == 500
    assert account_count(project) == 0
    assert len(list(traces.glob("*.jsonl"))) == 2  # originals never moved
    assert (await client.get("/api/session")).json()["history_total"] == 2
    retried = await register(client, keep=True)
    assert retried.status_code == 201 and retried.json()["moved_readings"] == 2


async def test_unremovable_guest_traces_keep_the_guest_records(site, project, monkeypatch):
    client, _, runtimes = site
    reading_id = await guest_with_records(client)
    guest_id = runtimes[0].session.user_id

    def busy(*args, **kwargs):
        raise PermissionError("trace file in use")

    monkeypatch.setattr("app.shutil.rmtree", busy)
    refused = await register(client)
    monkeypatch.undo()
    assert refused.status_code == 503
    assert refused.json()["detail"]["code"] == "records_not_removed"
    assert account_count(project) == 0
    store = database(project)
    try:
        assert store.get_reading(guest_id, reading_id) is not None
    finally:
        store.close()
    assert (await register(client)).status_code == 201


async def test_a_leftover_guest_trace_directory_is_cleaned_later(site, project, monkeypatch):
    client, _, runtimes = site
    _, guest_id, traces = await guest_with_two_trace_files(client, runtimes)
    real_rmtree = shutil.rmtree

    def busy(path, *args, **kwargs):
        if Path(path) == traces:
            raise PermissionError("directory in use")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("web.shutil.rmtree", busy)
    assert (await register(client, keep=True)).status_code == 201
    assert len(list(traces.glob("*.jsonl"))) == 2  # copied, then retried by guest cleanup
    monkeypatch.undo()
    store = database(project)
    try:
        # An already expired lease hands the directory to the regular guest cleanup.
        assert guest_id in store.expired_web_identities(time.time())
    finally:
        store.close()
    await client.get("/api/locations")
    assert not traces.exists()


@pytest.mark.parametrize("failure", ["copy", "database"])
@pytest.mark.parametrize("restart", [False, True])
async def test_failed_import_cleanup_survives_account_rollback(
    site, project, monkeypatch, failure, restart
):
    client, _, runtimes = site
    reading_id, guest_id, traces = await guest_with_two_trace_files(client, runtimes)
    guest = (await client.get("/api/session")).json()
    originals = {path.name: path.read_bytes() for path in traces.glob("*.jsonl")}
    real_copy, real_unlink = shutil.copyfile, Path.unlink
    destinations = []

    def copy_file(source, target):
        if Path(source).parent == traces:
            destinations.append(Path(target))
            if failure == "copy" and len(destinations) == 2:
                # A failed copy may already have created a partial destination file.
                Path(target).write_bytes(b"partial trace")
                raise PermissionError("copy interrupted")
        return real_copy(source, target)

    def unlink_file(self, *args, **kwargs):
        if self in destinations:
            raise PermissionError("temporary copy in use")
        return real_unlink(self, *args, **kwargs)

    def merge_failed(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(shutil, "copyfile", copy_file)
    monkeypatch.setattr(Path, "unlink", unlink_file)
    if failure == "database":
        monkeypatch.setattr(Store, "merge_user", merge_failed)
    response = await register(client, keep=True)
    assert response.status_code == (503 if failure == "copy" else 500)
    assert account_count(project) == 0
    assert {path.name: path.read_bytes() for path in traces.glob("*.jsonl")} == originals
    assert destinations and all(path.exists() for path in destinations)
    store = database(project)
    try:
        assert len(store.pending_trace_copies()) == len(destinations)
    finally:
        store.close()
    if restart:
        # Explicitly forgetting the guest must not erase the orphan-copy cleanup queue.
        forgotten = await client.delete(
            "/api/session", headers={"X-Zhiming-Session-Epoch": guest["session_epoch"]}
        )
        assert forgotten.status_code == 200
    monkeypatch.undo()

    if restart:
        restarted = create_web_app(root=project)
        async with restarted.router.lifespan_context(restarted):
            pass  # Startup cleanup needs neither a live guest nor the deleted account.
    else:
        await client.get("/api/locations")
    assert not any(path.exists() for path in destinations)
    store = database(project)
    try:
        assert not store.pending_trace_copies()
        assert (store.get_reading(guest_id, reading_id) is None) == restart
    finally:
        store.close()


async def test_committed_import_keeps_its_trace_copies(site, project):
    client, _, runtimes = site
    _, _, traces = await guest_with_two_trace_files(client, runtimes)
    originals = sorted(path.read_bytes() for path in traces.glob("*.jsonl"))
    assert (await register(client, keep=True)).status_code == 201
    store = database(project)
    try:
        assert not store.pending_trace_copies()
        account_id = store.db.execute("SELECT user_id FROM accounts").fetchone()[0]
    finally:
        store.close()
    await client.get("/api/locations")
    saved = runtimes[0].tracer.user_dir(account_id)
    assert sorted(path.read_bytes() for path in saved.glob("*.jsonl")) == originals
    assert not traces.exists()


async def test_successful_retry_keeps_failed_copies_queued(site, project, monkeypatch):
    client, app, runtimes = site
    assert (await register(client)).status_code == 201
    await client.post("/api/chat", json={"message": "账号原有的问题"})
    account_trace = runtimes[0].tracer.user_dir(runtimes[0].session.user_id)
    account_files = {path: path.read_bytes() for path in account_trace.glob("*.jsonl")}
    async with client_for(app) as guest:
        index = len(runtimes)
        reading_id = await guest_with_records(guest)
        traces = runtimes[index].tracer.user_dir(runtimes[index].session.user_id)
        original_trace = next(traces.glob("*.jsonl")).read_bytes()
        real_copy, real_unlink, real_merge = shutil.copyfile, Path.unlink, Store.merge_user
        destinations, fail = [], [True]

        def copy_file(source, target):
            if Path(source).parent == traces:
                destinations.append(Path(target))
            return real_copy(source, target)

        def unlink_file(self, *args, **kwargs):
            if destinations and self == destinations[0]:
                raise PermissionError("the first attempt's copy remains locked")
            return real_unlink(self, *args, **kwargs)

        def merge(*args, **kwargs):
            if fail[0]:
                raise sqlite3.OperationalError("database is locked")
            return real_merge(*args, **kwargs)

        monkeypatch.setattr(shutil, "copyfile", copy_file)
        monkeypatch.setattr(Path, "unlink", unlink_file)
        monkeypatch.setattr(Store, "merge_user", merge)
        assert (await login(guest, keep=True)).status_code == 500
        fail[0] = False
        assert (await login(guest, keep=True)).status_code == 200
        store = database(project)
        try:
            pending = store.pending_trace_copies()
            assert [item["filename"] for item in pending] == [destinations[0].name]
        finally:
            store.close()
        assert len(destinations) == 2 and destinations[1].read_bytes() == original_trace
        monkeypatch.undo()
        await guest.get("/api/locations")
        assert not destinations[0].exists()
        assert destinations[1].read_bytes() == original_trace
        assert all(path.read_bytes() == content for path, content in account_files.items())
        assert (await guest.get(f"/api/readings/{reading_id}")).status_code == 200


async def test_deleting_records_never_compacts_in_the_event_loop(project, monkeypatch):
    checkpoints, statements = [], []
    monkeypatch.setattr("web.checkpoint", checkpoints.append)
    runtimes = []

    def factory(**kwargs):
        runtime = create_runtime(**kwargs, seed=42)
        runtime.store.db.set_trace_callback(statements.append)
        runtimes.append(runtime)
        return runtime

    app = create_web_app(root=project, runtime_factory=factory)
    async with app.router.lifespan_context(app), client_for(app) as client:
        await guest_with_records(client)
        await register(client)  # deletes the guest's records
        chat = (await client.post("/api/chat", json={"message": "抽一张牌"})).json()
        headers = {"X-Zhiming-Session-Epoch": chat["session_epoch"]}
        assert (await client.delete("/api/readings", headers=headers)).status_code == 200
        assert (await client.delete("/api/session", headers=headers)).status_code == 200
        await client.post("/api/account/delete", json={"password": PASSWORD})
    assert not [s for s in statements if "VACUUM" in s.upper()]
    assert checkpoints  # run in a worker thread instead, and finished before shutdown


async def test_export_states_its_scope_and_the_consent(site):
    client, _, _ = site
    await register(client)
    chat = (await client.post("/api/chat", json={"message": "抽一张牌"})).json()
    data = (
        await client.get("/api/export", headers={"X-Zhiming-Session-Epoch": chat["session_epoch"]})
    ).json()
    assert data["format_version"] == 2
    assert "不是备份" in data["scope"]["purpose"]
    assert any("运行日志" in item for item in data["scope"]["excluded"])
    assert data["account"]["email"] == EMAIL
    assert data["account"]["privacy_version"] == PRIVACY_VERSION
    assert data["account"]["privacy_accepted_at"]
    assert "user_id" not in data["account"]
    (reading,) = data["readings"]
    for key in ("signals", "merge", "specialist_reports", "review_notes", "responses"):
        assert key in reading


async def test_guest_fuzzy_birth_resolved_time_survives_merge_and_relogin(site, monkeypatch):
    client, _, _ = site
    monkeypatch.setattr("web.sample_birth_time", lambda *args, **kwargs: "09:37")
    await client.get("/api/session?system=bazi")
    fuzzy_birth = {
        "date": "2001-11-25",
        "time": "",
        "unknown_time": True,
        "time_period": "forenoon",
        "gender": "male",
        "location_id": "1803361",
    }
    before = (await client.post("/api/chart", json={"system": "bazi", "birth": fuzzy_birth})).json()
    assert "time" in before["chart"]["result"]["pillars"]
    assert "09:37" not in str(before)

    # Register and adopt guest records; then sign out and sign back in.
    await register(client, keep_guest_records=True)
    await client.post("/api/account/logout", json={})
    await login(client)

    restored = (await client.get("/api/session?system=bazi")).json()
    assert restored["birth"]["time"] == ""
    assert restored["birth"]["unknown_time"] is True
    assert restored["birth"]["time_period"] == "forenoon"

    # Re-charting after re-login must reuse the migrated sampled time without re-sampling.
    monkeypatch.setattr(
        "web.sample_birth_time",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not resample")),
    )
    after = (
        await client.post(
            "/api/chart",
            json={
                "system": "bazi",
                "birth": restored["birth"],
                "expected_birth_version": restored["birth_version"],
            },
        )
    ).json()
    assert after["chart"]["result"]["pillars"] == before["chart"]["result"]["pillars"]
    assert after["chart"]["result"]["dayun"] == before["chart"]["result"]["dayun"]
    exported = (
        await client.get("/api/export", headers={"X-Zhiming-Session-Epoch": after["session_epoch"]})
    ).json()
    assert "09:37" not in str(exported)
    assert exported["birth"]["time_period_label"] == "上午"


async def test_legacy_fuzzy_birth_almanac_persists_resolved_time_consistently(
    site, project, monkeypatch
):
    client, _, runtimes = site
    await register(client, keep_guest_records=False)
    await client.get("/api/session")
    user_id = runtimes[-1].session.user_id
    await client.post("/api/account/logout", json={})

    # Seed a pre-upgrade web_births row with unknown_time=True and no resolved_birth_json.
    legacy_birth = {
        "date": "2001-11-25",
        "time": "",
        "unknown_time": True,
        "gender": "male",
        "location_id": "1803361",
        "place": "中国 · 辽宁省 · 鞍山市",
        "zishi_rule": "next_day",
    }
    store = database(project)
    try:
        store.save_web_birth(user_id, legacy_birth, 1, resolved={})
    finally:
        store.close()

    sampled = []

    def fake_sample(*args, **kwargs):
        sampled.append(args)
        return "23:30" if len(sampled) == 1 else "12:00"

    monkeypatch.setattr("web.sample_birth_time", fake_sample)
    await login(client)
    daily_state = (await client.get("/api/session?system=daily")).json()
    assert daily_state["birth_version"] == 1
    assert daily_state["birth"]["time_period"] == "unknown"

    almanac_resp = (
        await client.post(
            "/api/almanac",
            json={"date": "2026-11-26", "birth": daily_state["birth"]},
        )
    ).json()
    assert len(sampled) == 1
    assert "23:30" not in str(almanac_resp)
    assert almanac_resp["ten_god"] is not None

    # Subsequent /api/chart reuses the exact same persisted 23:30 sample without jumping day_master.
    bazi_resp = (
        await client.post(
            "/api/chart",
            json={
                "system": "bazi",
                "birth": daily_state["birth"],
                "expected_birth_version": daily_state["birth_version"],
            },
        )
    ).json()
    assert len(sampled) == 1
    assert bazi_resp["birth_version"] == 1
    assert bazi_resp["chart"]["result"]["day_master"] == almanac_resp["day_master"]
    assert "23:30" not in str(bazi_resp)
    store = database(project)
    try:
        assert store.get_resolved_birth(user_id)["resolved_time"] == "23:30"
    finally:
        store.close()


async def test_private_record_actions_require_current_session_epoch(site):
    first, app, _ = site
    assert (await register(first)).is_success
    stale = (await first.get("/api/session?system=tarot")).json()["session_epoch"]
    async with client_for(app) as second:
        assert (await register(second, "second@example.org")).is_success
        reading_id = await guest_with_records(second)
        state = (await second.get("/api/session?system=tarot")).json()
        epoch = state["session_epoch"]
        header = "X-Zhiming-Session-Epoch"
        for method, path in [
            ("GET", "/api/export"),
            ("DELETE", "/api/readings"),
            ("DELETE", f"/api/readings/{reading_id}"),
            ("DELETE", "/api/session"),
        ]:
            for headers in ({}, {header: ""}, {header: stale}):
                response = await second.request(method, path, headers=headers)
                assert response.status_code == 409
                assert response.json()["detail"]["code"] == "session_changed"
                assert "content-disposition" not in response.headers
                assert "second@example.org" not in response.text
        current = (await second.get("/api/session?system=tarot")).json()
        assert current["history"] == state["history"]
        assert [item["reading_id"] for item in current["history"]] == [reading_id]
        exported = await second.get("/api/export", headers={header: epoch})
        assert exported.status_code == 200
        assert exported.json()["account"]["email"] == "second@example.org"

        await second.post("/api/new", json={"system": "tarot"})
        assert (await second.get("/api/export", headers={header: epoch})).status_code == 409


async def test_followup_must_belong_to_reading_owner(site):
    first, app, runtimes = site
    assert (await register(first)).is_success
    reading_id = await guest_with_records(first)
    async with client_for(app) as second:
        assert (await register(second, "second@example.org")).is_success
        await second.get("/api/session")
        runtime = runtimes[-1]
        runtime.session.state["active_reading_id"] = reading_id
        runtime.session.user_messages.append("合成追问")
        with pytest.raises(ValueError, match="记录不属于当前用户"):
            runtime.store.save_response(runtime.session, {})
        assert (
            runtime.store.db.execute(
                "SELECT COUNT(*) FROM reading_responses WHERE reading_id=?", (reading_id,)
            ).fetchone()[0]
            == 0
        )
