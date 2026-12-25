"""Signed send previews and account-scoped notifications in the existing accounts database."""

from __future__ import annotations

import hmac
import json
import secrets
from time import time
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from memory.accounts import AccountStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications(
 id INTEGER PRIMARY KEY,
 confirmation TEXT NOT NULL UNIQUE,
 kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, destination TEXT NOT NULL,
 audience TEXT NOT NULL, sent_at REAL NOT NULL, withdrawn_at REAL,
 recipients INTEGER NOT NULL, readers INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS notification_delivery(
 user_id TEXT NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
 notice_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
 read_at REAL, PRIMARY KEY(user_id,notice_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS notification_target ON notification_delivery(notice_id);
CREATE INDEX IF NOT EXISTS notification_unread ON notification_delivery(user_id,notice_id)
 WHERE read_at IS NULL;
CREATE TRIGGER IF NOT EXISTS notification_forget AFTER DELETE ON notification_delivery
 WHEN NOT EXISTS (SELECT 1 FROM notification_delivery WHERE notice_id=OLD.notice_id)
 BEGIN
   UPDATE notifications SET title='收件账号已注销',body='',destination=''
   WHERE id=OLD.notice_id AND audience='selected';
 END;
CREATE TRIGGER IF NOT EXISTS notification_first_read AFTER UPDATE OF read_at ON notification_delivery
 WHEN OLD.read_at IS NULL AND NEW.read_at IS NOT NULL
 BEGIN UPDATE notifications SET readers=readers+1 WHERE id=NEW.notice_id; END;
"""

PAGE = 20
DELIVERED = """ FROM notification_delivery d JOIN notifications n ON n.id=d.notice_id
 WHERE d.user_id=? AND n.withdrawn_at IS NULL"""


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=40, pattern=r"^[^\r\n\x00]+$")
    body: str = Field(min_length=1, max_length=300, pattern=r"^[^\x00]+$")
    kind: Literal["功能更新", "系统公告", "账号消息"]
    destination: Literal["", "/liuyao", "/quota-request"]
    audience: Literal["all", "selected"]
    users: list[Annotated[str, Field(pattern=r"^acct-[a-f0-9]{32}$")]]

    @model_validator(mode="after")
    def check_audience(self):
        if self.audience == "all":
            if self.kind == "账号消息" or self.users:
                raise ValueError("账号消息或已选账号不能群发给全站。")
        elif not self.users or len(self.users) != len(set(self.users)):
            raise ValueError("请指定接收账号，不要重复选择。")
        return self


class ConfirmSend(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft: Draft
    confirmation: str = Field(pattern=r"^[0-9a-f]{96}$")


class Inbox:
    def __init__(self, accounts: AccountStore):
        self.accounts = accounts
        self.db = accounts.db
        self.db.executescript(SCHEMA)

    def _audience(self, draft):
        if draft.audience == "all":
            return "SELECT user_id FROM accounts", ()
        return "SELECT user_id FROM accounts WHERE user_id IN (SELECT value FROM json_each(?))", (
            json.dumps(draft.users),
        )

    def preview(self, admin, draft: Draft, nonce=None):
        # Bind the exact set, not just its size. No emails or unsent drafts are persisted.
        nonce = nonce or secrets.token_hex(16)
        stamp = hmac.new(self.accounts.device_secret(), digestmod="sha256")
        stamp.update(json.dumps(["notice", admin, nonce, draft.model_dump()]).encode())
        sql, params = self._audience(draft)
        count = 0
        for row in self.db.execute(sql + " ORDER BY user_id", params):
            stamp.update(b"\0" + row[0].encode())
            count += 1
        if not count or (draft.audience == "selected" and count != len(draft.users)):
            from memory.accounts import AccountError

            raise AccountError("audience_changed", "接收账号无效或已注销，请重新选择并预览。")
        return {
            "draft": draft.model_dump(),
            "count": count,
            "confirmation": nonce + stamp.hexdigest(),
        }

    def send(self, admin, request: ConfirmSend):
        from memory.accounts import AccountError

        draft, key = request.draft, request.confirmation
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.db.execute(
                "SELECT id,recipients FROM notifications WHERE confirmation=?", (key,)
            ).fetchone()
            if previous:
                return dict(previous)
            preview = self.preview(admin, draft, key[:32])
            if not hmac.compare_digest(key, preview["confirmation"]):
                raise AccountError(
                    "audience_changed", "通知或接收范围已变化，请返回修改并重新预览。"
                )
            recipients = preview["count"]
            identity = self.db.execute(
                "INSERT INTO notifications(confirmation,kind,title,body,destination,audience,sent_at,recipients) VALUES(?,?,?,?,?,?,?,?)",
                (
                    key,
                    draft.kind,
                    draft.title,
                    draft.body,
                    draft.destination,
                    draft.audience,
                    time(),
                    recipients,
                ),
            ).lastrowid
            sql, params = self._audience(draft)
            self.db.execute(
                "INSERT INTO notification_delivery(user_id,notice_id) SELECT user_id,? FROM ("
                + sql
                + ")",
                (identity, *params),
            )
            result = {"id": identity, "recipients": recipients}
            self.accounts.costs.audit(admin, "send_notification", result)
            return result

    def withdraw(self, admin, identity):
        with self.db:
            updated = self.db.execute(
                "UPDATE notifications SET withdrawn_at=?,body='',destination='' WHERE id=? AND withdrawn_at IS NULL",
                (time(), identity),
            )
            if updated.rowcount:
                self.accounts.costs.audit(admin, "withdraw_notification", {"id": identity})
            return (
                self.db.execute("SELECT 1 FROM notifications WHERE id=?", (identity,)).fetchone()
                is not None
            )

    def history(self, before):
        rows = self.db.execute(
            "SELECT id,kind,title,audience,sent_at,withdrawn_at,recipients,readers FROM notifications "
            "WHERE id<? ORDER BY id DESC LIMIT ?",
            (before, PAGE + 1),
        ).fetchall()
        items = [dict(r) for r in rows[:PAGE]]
        for n in items:
            if n["audience"] == "selected":
                n["names"] = [
                    r[0]
                    for r in self.db.execute(
                        "SELECT a.username FROM notification_delivery d JOIN accounts a USING(user_id) "
                        "WHERE d.notice_id=? ORDER BY d.user_id LIMIT 5",
                        (n["id"],),
                    )
                ]
        return {"items": items, "more": len(rows) > PAGE}

    def unread(self, user):
        return self.db.execute(
            "SELECT COUNT(*)" + DELIVERED + " AND d.read_at IS NULL", (user,)
        ).fetchone()[0]

    def page(self, user, before, viewing):
        rows = self.db.execute(
            "SELECT n.id,n.kind,n.title,substr(n.body,1,72) AS summary,n.sent_at,d.read_at"
            + DELIVERED
            + " AND n.id<? ORDER BY d.notice_id DESC LIMIT ?",
            (user, before, PAGE + 1),
        ).fetchall()
        active = not viewing or bool(
            self.db.execute("SELECT 1" + DELIVERED + " AND n.id=?", (user, viewing)).fetchone()
        )
        return {
            "items": [dict(r) for r in rows[:PAGE]],
            "more": len(rows) > PAGE,
            "unread": self.unread(user),
            "active": active,
        }

    def open(self, user, identity):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT n.id,n.kind,n.title,n.body,n.destination,n.sent_at"
                + DELIVERED
                + " AND n.id=?",
                (user, identity),
            ).fetchone()
            if not row:
                return None
            self.db.execute(
                "UPDATE notification_delivery SET read_at=? WHERE user_id=? AND notice_id=? AND read_at IS NULL",
                (time(), user, identity),
            )
            return {**dict(row), "unread": self.unread(user)}

    def read_all(self, user, through):
        with self.db:
            self.db.execute(
                "UPDATE notification_delivery SET read_at=? WHERE user_id=? AND read_at IS NULL "
                "AND notice_id<=? AND EXISTS(SELECT 1 FROM notifications WHERE id=notice_id AND withdrawn_at IS NULL)",
                (time(), user, through),
            )
            return {"unread": self.unread(user)}

    def export(self, user):
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT n.kind,n.title,n.body,n.destination,n.sent_at,d.read_at"
                + DELIVERED
                + " ORDER BY d.notice_id DESC",
                (user,),
            )
        ]
