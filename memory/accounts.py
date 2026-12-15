"""Browser accounts: registration, password hashes and login tokens.

Passwords are kept only as salted scrypt hashes. A login token is random; the database keeps
its SHA-256, so a copy of the database cannot be replayed as a browser cookie. Records that
belong to an account live in the ordinary business tables (memory/store.py) under its user id.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from memory.facts import MemoryStore

# Bump when the privacy notice (web_static/privacy.html) changes in substance.
PRIVACY_VERSION = "2026-12-15.4"
SCRYPT = {"n": 2**14, "r": 8, "p": 1}
EMAIL_LOCAL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+")
EMAIL_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
EMAIL_TLD = re.compile(r"(?:[A-Za-z]{2,}|xn--[A-Za-z0-9-]{2,})")


class AccountError(ValueError):
    """A refusal the browser can show as is."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class StaleMemoryError(ValueError):
    """An intervening consent change or deletion invalidated this request."""


def email_key(value: str) -> str:
    """Account emails (and legacy usernames) are unique regardless of case and full/half width."""
    return unicodedata.normalize("NFKC", value).strip().casefold()


username_key = email_key


def check_email(value: str) -> str:
    email = unicodedata.normalize("NFKC", value).strip().lower()
    local, sep, domain = email.partition("@")
    if (
        not sep
        or "@" in domain
        or len(email) > 254
        or not (1 <= len(local) <= 64)
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or not EMAIL_LOCAL.fullmatch(local)
        or "." not in domain
    ):
        raise AccountError("invalid_email", "请输入有效的邮箱地址。")
    labels = domain.split(".")
    if not all(EMAIL_LABEL.fullmatch(label) for label in labels) or not EMAIL_TLD.fullmatch(
        labels[-1]
    ):
        raise AccountError("invalid_email", "请输入有效的邮箱地址。")
    return email


def check_password(password: str, email: str = "") -> None:
    if len(password) < 8:
        raise AccountError("weak_password", "密码至少需要 8 个字符。")
    if len(password) > 128:
        raise AccountError("weak_password", "密码不能超过 128 个字符。")
    kinds = sum(bool(re.search(p, password)) for p in (r"[A-Za-z]", r"\d", r"[^A-Za-z\d]"))
    if kinds < 2:
        raise AccountError("weak_password", "密码需包含字母、数字、符号中的至少两类。")
    if email and email_key(password) == email_key(email):
        raise AccountError("weak_password", "密码不能与邮箱相同。")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, maxmem=64 << 20, **SCRYPT)
    encode = base64.b64encode
    return "scrypt${n}${r}${p}${salt}${digest}".format(
        **SCRYPT, salt=encode(salt).decode(), digest=encode(digest).decode()
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = encoded.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest, validate=True)
        actual = hashlib.scrypt(
            password.encode(),
            salt=base64.b64decode(salt, validate=True),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=64 << 20,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# Checked against when a name is unknown, so a miss takes as long as a wrong password.
_DUMMY_HASH: list[str] = []


def dummy_verify(password: str) -> bool:
    if not _DUMMY_HASH:
        _DUMMY_HASH.append(hash_password(secrets.token_urlsafe(16)))
    verify_password(password, _DUMMY_HASH[0])
    return False


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AccountStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS accounts(user_id TEXT PRIMARY KEY, username TEXT NOT NULL,
          username_key TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
          privacy_version TEXT NOT NULL, privacy_accepted_at TEXT NOT NULL,
          created_at TEXT NOT NULL, password_changed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS account_sessions(token_hash TEXT PRIMARY KEY,
          user_id TEXT NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
          created_at REAL NOT NULL, expires_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS account_sessions_user ON account_sessions(user_id);
        """)
        self.memory = MemoryStore(self.db)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(accounts)")}
            for name, definition in (
                ("memory_enabled", "INTEGER NOT NULL DEFAULT 0 CHECK(memory_enabled IN (0,1))"),
                ("memory_consent_version", "TEXT"),
                ("memory_generation", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE accounts ADD COLUMN {name} {definition}")

    @staticmethod
    def public(row) -> dict:
        return {
            "user_id": row["user_id"],
            "email": row["username"],
            "created_at": row["created_at"],
            "privacy_version": row["privacy_version"],
            "privacy_accepted_at": row["privacy_accepted_at"],
        }

    def create(self, email: str, password_hash: str) -> dict:
        now = datetime.now(UTC).isoformat()
        user_id = "acct-" + uuid.uuid4().hex
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO accounts(user_id,username,username_key,password_hash,"
                    "privacy_version,privacy_accepted_at,created_at,password_changed_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        user_id,
                        email,
                        email_key(email),
                        password_hash,
                        PRIVACY_VERSION,
                        now,
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise AccountError("email_taken", "该邮箱已被注册，请直接登录或换一个邮箱。") from exc
        return self.get(user_id)

    def get(self, user_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM accounts WHERE user_id=?", (user_id,)).fetchone()
        return self.public(row) if row else None

    def memory_settings(self, user_id: str) -> dict:
        row = self.db.execute(
            "SELECT memory_enabled,memory_consent_version,memory_generation FROM accounts "
            "WHERE user_id=?",
            (user_id,),
        ).fetchone()
        if row is None:
            raise KeyError(user_id)
        version = row["memory_consent_version"]
        return {
            "enabled": bool(row["memory_enabled"]) and version == PRIVACY_VERSION,
            "consent_version": version,
            "generation": row["memory_generation"],
        }

    def set_memory_enabled(
        self,
        user_id: str,
        enabled: bool,
        *,
        clear: bool = False,
        expected_generation: int | None = None,
    ) -> dict:
        if enabled and clear:
            raise ValueError("清空长期记忆时必须同时关闭开关。")
        version = PRIVACY_VERSION if enabled else None
        with self.db:
            # Lock before comparing so another connection cannot revoke consent
            # between the comparison and a destructive clear (or a new grant).
            self.db.execute("BEGIN IMMEDIATE")
            current = self.memory_settings(user_id)
            if expected_generation is not None and expected_generation != current["generation"]:
                raise StaleMemoryError("记忆设置已变化，请刷新后重试。")
            changed = self.db.execute(
                "UPDATE accounts SET memory_enabled=?,memory_consent_version=? WHERE user_id=? "
                "AND (memory_enabled!=? OR memory_consent_version IS NOT ?)",
                (enabled, version, user_id, enabled, version),
            ).rowcount
            if clear:
                self.memory.clear(user_id)
            elif changed:
                self.memory.invalidate(user_id)
                # Index only after consent, including records created before
                # this feature and while the account had recall switched off.
                self.memory.refresh_index(user_id)
            return self.memory_settings(user_id)

    @contextmanager
    def memory_job_write(
        self, user_id: str, job_id: str, generation: int, *, lease: str | None = None
    ) -> Iterator[sqlite3.Connection]:
        """Authorize a completed job and commit its result once, in the same transaction.

        Never hold this transaction during extraction or a model request. A deletion may
        have cancelled the job while a worker still had the old inputs in memory.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            claimed = self.db.execute(
                "DELETE FROM memory_jobs WHERE user_id=? AND job_id=? AND memory_generation=? "
                "AND lease IS ? AND consent_version=? AND EXISTS (SELECT 1 FROM accounts a "
                "WHERE a.user_id=memory_jobs.user_id AND a.memory_enabled=1 "
                "AND a.memory_generation=memory_jobs.memory_generation "
                "AND a.memory_consent_version=memory_jobs.consent_version)",
                (user_id, job_id, generation, lease, PRIVACY_VERSION),
            ).rowcount
            if not claimed:
                raise StaleMemoryError("记忆任务已失效。")
            yield self.db

    def credentials(self, identifier: str) -> tuple[dict, str] | None:
        row = self.db.execute(
            "SELECT * FROM accounts WHERE username_key=?", (email_key(identifier),)
        ).fetchone()
        return (self.public(row), row["password_hash"]) if row else None

    def password_hash(self, user_id: str) -> str | None:
        row = self.db.execute(
            "SELECT password_hash FROM accounts WHERE user_id=?", (user_id,)
        ).fetchone()
        return row[0] if row else None

    def set_password(self, user_id: str, password_hash: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE accounts SET password_hash=?, password_changed_at=? WHERE user_id=?",
                (password_hash, datetime.now(UTC).isoformat(), user_id),
            )

    def delete(self, user_id: str) -> None:
        with self.db:
            self.memory.clear(user_id)
            self.db.execute("DELETE FROM account_sessions WHERE user_id=?", (user_id,))
            self.db.execute("DELETE FROM accounts WHERE user_id=?", (user_id,))

    def open_session(self, user_id: str, now: float, expires_at: float) -> str:
        token = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute(
                "INSERT INTO account_sessions VALUES(?,?,?,?)",
                (token_digest(token), user_id, now, expires_at),
            )
        return token

    def session_user(self, token: str, now: float) -> str | None:
        row = self.db.execute(
            "SELECT user_id FROM account_sessions WHERE token_hash=? AND expires_at>?",
            (token_digest(token), now),
        ).fetchone()
        return row[0] if row else None

    def extend_session(self, token: str, expires_at: float) -> None:
        with self.db:
            self.db.execute(
                "UPDATE account_sessions SET expires_at=MAX(expires_at,?) WHERE token_hash=?",
                (expires_at, token_digest(token)),
            )

    def revoke(self, token: str) -> None:
        with self.db:
            self.db.execute(
                "DELETE FROM account_sessions WHERE token_hash=?", (token_digest(token),)
            )

    def revoke_others(self, user_id: str, keep: str) -> list[str]:
        """End every other login of the account; returns the ended token hashes."""
        rows = self.db.execute(
            "SELECT token_hash FROM account_sessions WHERE user_id=? AND token_hash<>?",
            (user_id, token_digest(keep)),
        ).fetchall()
        with self.db:
            self.db.execute(
                "DELETE FROM account_sessions WHERE user_id=? AND token_hash<>?",
                (user_id, token_digest(keep)),
            )
        return [row[0] for row in rows]

    def purge_sessions(self, now: float) -> list[str]:
        rows = self.db.execute(
            "SELECT token_hash FROM account_sessions WHERE expires_at<=?", (now,)
        ).fetchall()
        if rows:
            with self.db:
                self.db.execute("DELETE FROM account_sessions WHERE expires_at<=?", (now,))
        return [row[0] for row in rows]

    def close(self) -> None:
        self.db.close()
