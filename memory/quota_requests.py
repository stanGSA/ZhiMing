"""Manual free-quota requests, sharing the account and cost-control transaction."""

from datetime import datetime, timedelta
from time import time

from memory.accounts import SHANGHAI, AccountError, AccountStore

REWARD_TOKENS = 100_000
WEEKLY_LIMIT = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_requests(
  user_id TEXT PRIMARY KEY REFERENCES accounts(user_id) ON DELETE CASCADE,
  source TEXT NOT NULL CHECK(source IN ('github', 'feedback')),
  github_login TEXT NOT NULL COLLATE NOCASE,
  fork_url TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('pending', 'needs_details', 'approved', 'closed')),
  reply TEXT NOT NULL DEFAULT '',
  revision INTEGER NOT NULL DEFAULT 1,
  awarded_tokens INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS quota_requests_queue ON quota_requests(status, updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS quota_requests_rewarded_github
  ON quota_requests(github_login) WHERE status='approved' AND github_login<>'';
"""


class QuotaRequests:
    def __init__(self, accounts: AccountStore):
        self.accounts = accounts
        self.db = accounts.db
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(quota_requests)")}
            if "fork_url" not in columns:
                self.db.execute(
                    "ALTER TABLE quota_requests ADD COLUMN fork_url TEXT NOT NULL DEFAULT ''"
                )

    def enabled(self) -> bool:
        return self.accounts.costs._get("quota_requests_enabled") is not False

    def set_enabled(self, enabled: bool, admin: str) -> None:
        with self.db:
            self.accounts.costs._put("quota_requests_enabled", enabled)
            self.accounts.costs.audit(admin, "quota_requests_setting", {"enabled": enabled})

    def offer(self, now: float | None = None) -> dict:
        today = datetime.fromtimestamp(time() if now is None else now, SHANGHAI)
        monday = (today - timedelta(days=today.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        awarded = self.db.execute(
            "SELECT COUNT(*) FROM admin_audit "
            "WHERE action='approve_quota_request' AND at>=? AND at<?",
            (monday.timestamp(), (monday + timedelta(days=7)).timestamp()),
        ).fetchone()[0]
        return {
            "enabled": self.enabled(),
            "tokens": REWARD_TOKENS,
            "weekly_limit": WEEKLY_LIMIT,
            "weekly_remaining": max(0, WEEKLY_LIMIT - awarded),
            "next_week_at": (monday + timedelta(days=7)).timestamp(),
        }

    def get(self, user_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT source,github_login,fork_url,message,status,reply,revision,awarded_tokens,"
            "created_at,updated_at FROM quota_requests WHERE user_id=?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None

    def queue(self, status: str, offset: int) -> dict:
        where = "WHERE r.status=?" if status else ""
        params = (status,) if status else ()
        rows = self.db.execute(
            "SELECT r.*,a.username AS email FROM quota_requests r "
            f"JOIN accounts a ON a.user_id=r.user_id {where} "
            "ORDER BY r.updated_at DESC,r.user_id LIMIT 51 OFFSET ?",
            (*params, offset),
        ).fetchall()
        counts = self.db.execute(
            "SELECT status,COUNT(*) AS total FROM quota_requests GROUP BY status"
        ).fetchall()
        return {
            "items": [dict(row) for row in rows[:50]],
            "more": len(rows) > 50,
            "counts": {row["status"]: row["total"] for row in counts},
            "offer": self.offer(),
        }

    def submit(
        self,
        user_id: str,
        source: str,
        github_login: str,
        message: str,
        revision: int | None,
        *,
        fork_url: str = "",
    ) -> dict:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.get(user_id)
            if previous and (
                previous["status"] == "pending"
                and previous["source"] == source
                and previous["github_login"] == github_login
                and previous["fork_url"] == fork_url
                and previous["message"] == message
                and previous["revision"] == (revision or 0) + 1
            ):
                return previous
            if not self.enabled():
                raise AccountError("quota_offer_paused", "免费额度申请暂时关闭。")
            if self.accounts.token_limit(user_id) is None:
                raise AccountError("quota_request_unlimited", "你的账号已不限额，无需申请。")
            if previous and (
                previous["status"] != "needs_details" or revision != previous["revision"]
            ):
                raise AccountError("quota_request_changed", "已有申请或状态已更新，请刷新查看。")
            if not previous and revision is not None:
                raise AccountError("quota_request_changed", "申请状态已更新，请刷新查看。")
            now = time()
            if previous:
                self.db.execute(
                    "UPDATE quota_requests SET source=?,github_login=?,fork_url=?,message=?,"
                    "status='pending',reply='',revision=revision+1,updated_at=? WHERE user_id=?",
                    (source, github_login, fork_url, message, now, user_id),
                )
            else:
                self.db.execute(
                    "INSERT INTO quota_requests"
                    "(user_id,source,github_login,fork_url,message,status,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,'pending',?,?)",
                    (user_id, source, github_login, fork_url, message, now, now),
                )
            return self.get(user_id)

    def review(
        self,
        user_id: str,
        revision: int,
        status: str,
        reply: str,
        admin: str,
        verified_github: bool,
    ) -> dict:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.get(user_id)
            if previous is None:
                raise AccountError("quota_request_missing", "找不到这条申请。")
            if (
                previous["status"] == status
                and previous["revision"] == revision + 1
                and previous["reply"] == reply
            ):
                return previous
            if previous["status"] != "pending" or previous["revision"] != revision:
                raise AccountError("quota_request_changed", "申请状态已更新，请刷新后再处理。")
            if status != "approved" and not reply:
                raise AccountError("quota_reply_required", "请填写给申请人的处理意见。")
            now = time()
            awarded = 0
            if status == "approved":
                offer = self.offer(now)
                if not offer["enabled"]:
                    raise AccountError("quota_offer_paused", "请先开放免费额度申请。")
                if not offer["weekly_remaining"]:
                    raise AccountError("quota_week_full", "本周名额已用完，申请保留待审核。")
                if self.accounts.token_limit(user_id) is None:
                    raise AccountError("quota_request_unlimited", "该账号已不限额。")
                if previous["source"] == "github" and not verified_github:
                    raise AccountError(
                        "quota_github_unverified", "请先确认已人工核对 GitHub 申请。"
                    )
                if (
                    previous["github_login"]
                    and self.db.execute(
                        "SELECT 1 FROM quota_requests WHERE status='approved' AND github_login=?",
                        (previous["github_login"],),
                    ).fetchone()
                ):
                    raise AccountError("quota_github_claimed", "该 GitHub 用户名已有到账记录。")
                awarded = offer["tokens"]
                self.accounts.costs.grant(user_id, awarded, admin, now)
                self.accounts.costs.audit(
                    admin,
                    "approve_quota_request",
                    {
                        "user_id": user_id,
                        "tokens": awarded,
                        "source": "fork" if previous["fork_url"] else previous["source"],
                    },
                    now,
                )
            else:
                self.accounts.costs.audit(
                    admin, "review_quota_request", {"user_id": user_id, "status": status}, now
                )
            self.db.execute(
                "UPDATE quota_requests SET status=?,reply=?,awarded_tokens=?,"
                "revision=revision+1,updated_at=? WHERE user_id=?",
                (status, reply, awarded, now, user_id),
            )
            return self.get(user_id)
