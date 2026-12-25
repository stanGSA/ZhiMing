"""Authenticated notification lifecycle, transaction and data isolation regressions."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from memory.accounts import AccountError, AccountStore
from memory.inbox import ConfirmSend, Draft
from tests.web.test_accounts import register
from tests.web.test_session_pools import pools as pools

ADMIN = "/api/admin/notifications"
MAIL = "/api/inbox"
DRAFT = {
    "title": "春日更新",
    "body": "第一行\n第二行",
    "kind": "功能更新",
    "destination": "/liuyao",
    "audience": "all",
    "users": [],
}


async def prepare(admin, draft=DRAFT):
    r = await admin.post(ADMIN + "/preview", json=draft)
    assert r.status_code == 200, r.text
    result = r.json()
    return result.pop("count"), result


async def account(pools, name):
    client = await pools.browser()
    email = name + "@example.test"
    assert (await register(client, email)).status_code == 201
    state = (await client.get("/api/session")).json()
    client.headers["X-Zhiming-Inbox"] = state["inbox_key"]
    [match] = (await pools.admin.get("/api/admin/accounts", params={"q": name})).json()["items"]
    assert match["email"] == email
    return client, match["user_id"]


async def test_send_snapshot_duplicate_and_late_joiner(pools):
    first, _ = await account(pools, "earlier")
    count, body = await prepare(pools.admin)
    assert count == 2 and not (await first.get(MAIL)).json()["items"]
    joining, _ = await account(pools, "joining")
    assert (await pools.admin.post(ADMIN, json=body)).status_code == 409
    count, body = await prepare(pools.admin)
    assert count == 3
    changed = {**body, "draft": dict(DRAFT, body="和预览不一致")}
    assert (await pools.admin.post(ADMIN, json=changed)).status_code == 409
    a, b = await asyncio.gather(*(pools.admin.post(ADMIN, json=body) for _ in range(2)))
    assert a.json() == b.json() == {"id": 1, "recipients": 3}
    later, _ = await account(pools, "later")
    assert (await later.get(MAIL)).json()["items"] == []
    for c in (first, joining):
        view = await c.get(MAIL)
        assert view.headers["cache-control"] == "no-store"
        assert view.json()["unread"] == 1
        assert "body" not in view.json()["items"][0]
        assert (await c.get(MAIL + "/unread")).json()["unread"] == 1
    assert (await pools.admin.post(ADMIN, json=body)).json() == a.json()
    [item] = (await pools.admin.get(ADMIN)).json()["items"]
    assert item["readers"] == 0 and "names" not in item


async def test_personal_mail_permissions_read_and_recall(pools):
    a, aid = await account(pools, "partner")
    b, bid = await account(pools, "reader")
    outsider, _ = await account(pools, "stranger")
    guest = await pools.browser()
    draft = dict(
        DRAFT, users=[aid, bid], audience="selected", kind="账号消息", destination="/quota-request"
    )
    count, body = await prepare(pools.admin, draft)
    assert count == 2
    assert (
        await pools.admin.post(ADMIN, json=body, headers={"Origin": "https://another.test"})
    ).status_code == 403
    for c in (outsider, guest):
        assert (await c.get(ADMIN)).status_code == 404
        assert (await c.post(ADMIN + "/preview", json=draft)).status_code == 404
        assert (await c.post(ADMIN, json=body)).status_code == 404
    assert (await pools.admin.post(ADMIN, json=body)).status_code == 200
    path = MAIL + "/1/read"
    for c in (guest, outsider):
        assert (await c.post(ADMIN + "/1/withdraw")).status_code == 404
    assert (await guest.get(MAIL)).status_code == 403
    assert (await guest.post(path)).status_code == 403
    assert (await outsider.post(path)).status_code == 404
    assert (await outsider.get(MAIL)).json()["items"] == []
    assert (await outsider.get("/api/export")).json()["notifications"] == []
    assert (await a.post(path, headers={"Origin": "https://another.test"})).status_code == 403
    assert (
        await a.post(path, headers={"X-Zhiming-Inbox": b.headers["X-Zhiming-Inbox"]})
    ).status_code == 409
    assert (await a.get(MAIL)).json()["unread"] == 1
    for _ in range(2):
        item = (await a.post(path)).json()
        assert item["body"] == draft["body"] and item["unread"] == 0
    [history] = (await pools.admin.get(ADMIN)).json()["items"]
    assert history["readers"] == 1 and len(history["names"]) == 2
    assert (await a.get("/api/export")).json()["notifications"][0]["read_at"]
    assert (await b.get(MAIL)).json()["unread"] == 1
    for _ in range(2):
        assert (await pools.admin.post(ADMIN + "/1/withdraw")).status_code == 200
    for c in (a, b):
        data = (await c.get(MAIL + "?viewing=1")).json()
        assert not data["items"] and not data["active"] and data["unread"] == 0
        assert (await c.post(path)).status_code == 404
        assert (await c.get("/api/export")).json()["notifications"] == []
        await c.post(MAIL + "/read-all?through=1")
    [withdrawn] = (await pools.admin.get(ADMIN)).json()["items"]
    assert withdrawn["withdrawn_at"] and withdrawn["readers"] == 1


async def test_validate_audience_contents_and_links(pools):
    _, uid = await account(pools, "chosen")
    for update in [
        {"kind": "账号消息"},
        {"kind": "个人"},
        {"destination": "javascript:alert(1)"},
        {"destination": "//another.test"},
        {"destination": "/admin"},
        {"title": " \n "},
        {"body": " "},
        {"title": "文" * 41},
        {"body": "字" * 301},
        {"title": "甲\n乙"},
        {"users": [uid]},
        {"audience": "selected"},
        {"audience": "selected", "users": [uid, uid]},
        {"audience": "selected", "users": ["missing"]},
        {"unknown": "x"},
    ]:
        r = await pools.admin.post(ADMIN + "/preview", json={**DRAFT, **update})
        assert r.status_code == 422, update
    missing = dict(DRAFT, audience="selected", users=[uid, "acct-" + "0" * 32])
    assert (await pools.admin.post(ADMIN + "/preview", json=missing)).status_code == 409
    assert (
        await pools.admin.post(ADMIN, json={"draft": DRAFT, "confirmation": "1" * 96})
    ).status_code == 409
    assert (await pools.admin.get(ADMIN)).json()["items"] == []


async def test_new_mail_does_not_get_marked_read_by_old_list(pools):
    user, _ = await account(pools, "inbox")
    for i in range(22):
        _, body = await prepare(pools.admin, dict(DRAFT, title=str(i)))
        assert (await pools.admin.post(ADMIN, json=body)).status_code == 200
    latest = (await user.get(MAIL)).json()
    assert latest["more"] and latest["unread"] == 22
    assert [x["id"] for x in latest["items"]] == list(range(22, 2, -1))
    older = (await user.get(MAIL + "?before=3")).json()
    assert not older["more"] and [x["id"] for x in older["items"]] == [2, 1]
    for _ in range(2):
        assert (await user.post(MAIL + "/read-all?through=21")).json() == {"unread": 1}
    assert (await pools.admin.get(ADMIN + "?before=3")).json()["items"][0]["readers"] == 1
    assert (await user.get(MAIL)).json()["items"][0]["read_at"] is None


def test_legacy_db_atomic_rollback_concurrent_send_and_deletion(tmp_path):
    path = tmp_path / "accounts.db"
    with closing(AccountStore(path)) as db:
        old = db.create("archived@example.test", "unused")["user_id"]
        db.db.executescript("DROP TABLE notification_delivery; DROP TABLE notifications;")
    with closing(AccountStore(path)) as db:
        admin = "operator"

        def preview():
            draft = db.inbox.preview(admin, Draft(**DRAFT))
            draft.pop("count")
            return ConfirmSend(**draft)

        stale = preview()
        db.delete(old)
        uid = db.create("archived@example.test", "unused")["user_id"]

        with pytest.raises(AccountError, match="接收范围"):
            db.inbox.send(admin, stale)
        send = preview()
        db.db.executescript(
            "CREATE TRIGGER reject BEFORE INSERT ON notification_delivery BEGIN SELECT RAISE(ABORT,'fail'); END;"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.inbox.send(admin, send)
        assert db.db.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0
        db.db.execute("DROP TRIGGER reject")

    def deliver(_):
        with closing(AccountStore(path)) as db:
            return db.inbox.send(admin, send)

    with ThreadPoolExecutor(2) as workers:
        assert list(workers.map(deliver, range(2))) == [{"id": 1, "recipients": 1}] * 2
    with closing(AccountStore(path)) as db:
        assert db.inbox.unread(uid) == 1 and db.inbox.open(uid, 1)["body"] == DRAFT["body"]
        db.delete(uid)
        replacement = db.create("archived@example.test", "unused")["user_id"]
        assert db.inbox.unread(replacement) == 0
        assert not db.db.execute("SELECT * FROM notification_delivery").fetchall()
        assert db.db.execute("SELECT readers FROM notifications").fetchone()[0] == 1
        assert (
            db.db.execute(
                "SELECT COUNT(*) FROM admin_audit WHERE action='send_notification'"
            ).fetchone()[0]
            == 1
        )


def test_private_message_erased_only_after_final_account_deletion(tmp_path):
    with closing(AccountStore(tmp_path / "accounts.db")) as db:
        people = [db.create(x, "unused")["user_id"] for x in ("first", "second")]
        draft = Draft(**dict(DRAFT, audience="selected", users=people, kind="账号消息"))
        request = db.inbox.preview("operator", draft)
        request.pop("count")
        db.inbox.send("operator", ConfirmSend(**request))
        db.delete(people[0])
        assert db.inbox.open(people[1], 1)["body"] == DRAFT["body"]
        db.delete(people[1])
        row = db.db.execute(
            "SELECT title,body,destination,readers,recipients FROM notifications"
        ).fetchone()
        assert tuple(row) == ("收件账号已注销", "", "", 1, 2)
