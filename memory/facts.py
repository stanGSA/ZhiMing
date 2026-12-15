"""Account memory storage shared by the account and application connections.

Consent changes and deletions commit together with invalidation of old inputs.
Claim and pin operations also work within an existing caller's transaction.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from memory.claims import equivalent_values
from memory.retrieval import index_item, index_readings

if TYPE_CHECKING:
    from memory.claims import Claim


def _now() -> datetime:
    return datetime.now(UTC)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _fact_view(row: sqlite3.Row) -> dict:
    fact = dict(row)
    for name in ("user_id", "confirmed_session", "confirmed_sequence", "status_changed_at"):
        fact.pop(name)
    fact["pinned"] = bool(fact["pinned"])
    return fact


class MemoryStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.executescript("""
        CREATE TABLE IF NOT EXISTS memory_facts(
          fact_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, key TEXT NOT NULL,
          scope TEXT NOT NULL DEFAULT 'user',
          cardinality TEXT NOT NULL DEFAULT 'single' CHECK(cardinality IN ('single','multi')),
          value TEXT NOT NULL, evidence TEXT NOT NULL, source_message_id TEXT NOT NULL,
          evidence_start INTEGER NOT NULL, evidence_end INTEGER NOT NULL,
          source_session TEXT, actor TEXT NOT NULL,
          valid_from TEXT NOT NULL, valid_to TEXT, known_at TEXT NOT NULL,
          confirmed_at TEXT NOT NULL, expires_at TEXT,
          status TEXT NOT NULL CHECK(status IN
            ('active','superseded','corrected','retracted','expired')),
          superseded_by TEXT, pinned INTEGER NOT NULL DEFAULT 0, importance REAL NOT NULL,
          last_used_at TEXT, use_count INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS memory_facts_live ON memory_facts(user_id,status,key);
        CREATE UNIQUE INDEX IF NOT EXISTS memory_facts_single ON memory_facts(user_id,scope,key)
          WHERE status='active' AND cardinality='single';
        CREATE TABLE IF NOT EXISTS memory_tombstones(
          user_id TEXT NOT NULL, key TEXT NOT NULL, scope TEXT NOT NULL,
          value_hash TEXT NOT NULL, retracted_at TEXT NOT NULL,
          PRIMARY KEY(user_id,key,scope,value_hash));
        CREATE TABLE IF NOT EXISTS memory_jobs(
          job_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
          consent_version TEXT NOT NULL, memory_generation INTEGER NOT NULL DEFAULT 0,
          payload TEXT NOT NULL, created_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS memory_jobs_user ON memory_jobs(user_id);
        CREATE TABLE IF NOT EXISTS episodes(
          episode_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
          started_at TEXT NOT NULL, ended_at TEXT NOT NULL,
          reading_ids TEXT NOT NULL, response_ids TEXT NOT NULL,
          topics TEXT NOT NULL, digest TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS episodes_user ON episodes(user_id,ended_at);
        CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
          item_id UNINDEXED, kind UNINDEXED, parent_id UNINDEXED, user_id UNINDEXED, tokens);
        CREATE TABLE IF NOT EXISTS memory_usage(
          user_id TEXT NOT NULL, kind TEXT NOT NULL, item_id TEXT NOT NULL,
          use_count INTEGER NOT NULL, last_used_at TEXT NOT NULL,
          PRIMARY KEY(user_id, kind, item_id));
        CREATE TABLE IF NOT EXISTS memory_events(
          event_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, fact_id TEXT, op TEXT NOT NULL,
          key TEXT NOT NULL, reason TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS memory_events_user ON memory_events(user_id);
        """)
        # Existing phase-one rows have no ordering information beyond confirmed_at.
        # Keep the original source and evidence unchanged on a later confirmation.
        additions = {
            "memory_jobs": {
                "extractor": "TEXT NOT NULL DEFAULT 'rules'",
                "available_at": "TEXT",
                "lease": "TEXT",
            },
            "memory_facts": {
                "confirmed_session": "TEXT",
                "confirmed_sequence": "INTEGER",
                "status_changed_at": "TEXT",
            },
            "memory_tombstones": {"source_session": "TEXT", "source_sequence": "INTEGER"},
        }
        for table, fields in additions.items():
            columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            if not fields.keys() <= columns:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                    for name, datatype in fields.items():
                        if name not in existing:
                            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {datatype}")
        self._accounts_ready = False

    @contextmanager
    def _write(self) -> Iterator[None]:
        if self.db.in_transaction:
            # In particular, do not commit a caller's memory_job_write early.
            yield
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def _has_accounts(self) -> bool:
        if not self._accounts_ready:
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(accounts)")}
            self._accounts_ready = "memory_generation" in columns
        return self._accounts_ready

    def enabled(self, user_id: str) -> bool:
        from memory.accounts import PRIVACY_VERSION

        return self._has_accounts() and bool(
            self.db.execute(
                "SELECT 1 FROM accounts WHERE user_id=? AND memory_enabled=1 "
                "AND memory_consent_version=?",
                (user_id, PRIVACY_VERSION),
            ).fetchone()
        )

    def require_grant(self, user_id: str, generation: int) -> None:
        from memory.accounts import PRIVACY_VERSION, StaleMemoryError

        if (
            not self._has_accounts()
            or not self.db.execute(
                "SELECT 1 FROM accounts WHERE user_id=? AND memory_enabled=1 "
                "AND memory_generation=? AND memory_consent_version=?",
                (user_id, generation, PRIVACY_VERSION),
            ).fetchone()
        ):
            raise StaleMemoryError("记忆授权已失效，请刷新后重试。")

    def refresh_index(self, user_id: str) -> None:
        """Caller holds the grant change / guest import transaction."""
        self.db.execute("DELETE FROM memory_fts WHERE user_id=?", (user_id,))
        if not self.enabled(user_id):
            return
        for fact in self.active_facts(user_id):
            index_item(self.db, user_id, "fact", fact["fact_id"], fact["key"], fact["value"])
        for row in self.db.execute(
            "SELECT episode_id,digest FROM episodes WHERE user_id=?", (user_id,)
        ):
            index_item(self.db, user_id, "episode", row["episode_id"], row["digest"])
        # AccountStore also runs standalone, before the first Store has opened.
        if self.db.execute("PRAGMA table_info(readings)").fetchone():
            index_readings(self.db, user_id)

    def record_usage(self, user_id: str, items: Iterable[dict], generation: int) -> None:
        """Count each source once per accepted answer, never on retrieval or review."""
        from memory.accounts import StaleMemoryError

        tables = {
            "reading": ("readings", "reading_id"),
            "response": ("reading_responses", "response_id"),
            "episode": ("episodes", "episode_id"),
        }
        with self._write():
            self.require_grant(user_id, generation)
            now = _now().isoformat()
            for kind, item_id in {(item["kind"], item["item_id"]) for item in items}:
                if kind == "fact":
                    updated = self.db.execute(
                        "UPDATE memory_facts SET use_count=use_count+1,last_used_at=? "
                        "WHERE user_id=? AND fact_id=? AND status='active' AND valid_to IS NULL "
                        "AND (expires_at IS NULL OR expires_at>?)",
                        (now, user_id, item_id, now),
                    ).rowcount
                elif kind in tables:
                    table, identity = tables[kind]
                    updated = self.db.execute(
                        "INSERT INTO memory_usage(user_id,kind,item_id,use_count,last_used_at) "
                        f"SELECT user_id,?,{identity},1,? FROM {table} WHERE user_id=? AND {identity}=? "
                        "ON CONFLICT(user_id,kind,item_id) DO UPDATE SET "
                        "use_count=use_count+1,last_used_at=excluded.last_used_at",
                        (kind, now, user_id, item_id),
                    ).rowcount
                else:
                    updated = 0
                if not updated:
                    raise StaleMemoryError("引用的记忆已失效，请重新查询。")

    def active_facts(self, user_id: str) -> list[dict]:
        """Read grant and facts in one snapshot, without acquiring a write lock."""
        from memory.accounts import PRIVACY_VERSION

        if not self._has_accounts():
            return []
        rows = self.db.execute(
            "SELECT f.* FROM memory_facts f JOIN accounts a ON a.user_id=f.user_id "
            "WHERE f.user_id=? AND a.memory_enabled=1 AND a.memory_consent_version=? "
            "AND f.status='active' AND f.valid_to IS NULL "
            "AND (f.expires_at IS NULL OR f.expires_at>?) "
            "ORDER BY f.pinned DESC,f.confirmed_at DESC,f.fact_id",
            (user_id, PRIVACY_VERSION, _now().isoformat()),
        )
        return [_fact_view(row) for row in rows]

    def _event(
        self,
        user_id: str,
        op: str,
        key: str,
        reason: str,
        actor: str,
        fact_id: str | None,
        *,
        event_id: str | None = None,
    ) -> None:
        self.db.execute(
            "INSERT INTO memory_events(event_id,user_id,fact_id,op,key,reason,actor,at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                event_id or uuid.uuid4().hex,
                user_id,
                fact_id,
                op,
                key,
                reason,
                actor,
                _now().isoformat(),
            ),
        )

    def claim_event(
        self, user_id: str, message_id: str, claim: Claim
    ) -> tuple[str, sqlite3.Row | None]:
        """Use the same decision identity during screening and transactional replay."""
        key, item = claim.target
        fields = [user_id, key, message_id]
        legacy = _hash(json.dumps(fields))
        # Earlier versions processed at most one item per key. Respect their
        # existing decisions without recording the raw item or message ID.
        event_id = _hash(json.dumps([*fields, item])) if item is not None else legacy
        previous = self.db.execute(
            "SELECT fact_id FROM memory_events WHERE user_id=? AND event_id IN (?,?)",
            (user_id, event_id, legacy),
        ).fetchone()
        return event_id, previous

    def withdrawal_markers(
        self, user_id: str, key: str, scope: str, value: str | None, *, any_value: bool = False
    ) -> sqlite3.Cursor:
        """Include whole-field withdrawals and hashes of previously supported spellings."""
        hashes = [_hash(v) for v in equivalent_values(key, value)]
        return self.db.execute(
            "SELECT retracted_at,source_session,source_sequence FROM memory_tombstones "
            "WHERE user_id=? AND key=? AND scope=? "
            "AND (? OR value_hash='' OR value_hash IN (SELECT value FROM json_each(?)))",
            (user_id, key, scope, any_value, json.dumps(hashes)),
        )

    def apply_claim(
        self,
        user_id: str,
        *,
        generation: int,
        session_id: str,
        source: dict,
        claim: Claim,
        fact_id: str | None = None,
        actor: str = "user_explicit",
    ) -> dict:
        """Check trusted input against its parsed claim, then reconcile it exactly once."""
        from memory.accounts import StaleMemoryError
        from memory.claims import KEYS, automatic_claims, parse_claim

        if actor not in ("user_explicit", "consolidator", "ui"):
            raise ValueError("Unknown memory actor")
        if source["generation"] != generation:
            raise StaleMemoryError("该消息不属于当前记忆授权。")
        implicit = actor == "consolidator"
        supported = (
            claim in automatic_claims(source["text"])
            if implicit
            else claim == parse_claim(source["text"])
        )
        key = claim.key if claim.key in KEYS else ""
        with self._write():
            self.require_grant(user_id, generation)
            event_id, previous = self.claim_event(user_id, source["message_id"], claim)
            if not supported:
                # Do not let fabricated offsets consume a later, valid retry.
                result = ("REJECT", "invalid_evidence", None, 0)
                event_id = None
            elif previous:
                return dict(op="NOOP", key=key, reason="duplicate", fact_id=previous[0], count=0)
            elif claim.op == "reject":
                result = ("REJECT", claim.reason or "unsupported", None, 0)
            elif not key or (KEYS[key].get("scope") == "reading" and not implicit):
                result = ("REJECT", "unsupported", None, 0)
            else:
                self.expire_due(user_id)
                result = self._reconcile(
                    user_id, session_id, source, claim, fact_id, actor, KEYS[key]
                )
            op, reason, target, count = result
            self._event(user_id, op, key, reason, actor, target, event_id=event_id)
            return dict(op=op, key=key, reason=reason, fact_id=target, count=count)

    def _reconcile(
        self,
        user_id: str,
        session_id: str,
        source: dict,
        claim: Claim,
        fact_id: str | None,
        actor: str,
        spec: dict,
    ) -> tuple[str, str, str | None, int]:
        key, value = claim.key, claim.value
        scope = "user"
        if spec.get("scope") == "reading":
            rid = source.get("reading_id")
            if (
                not rid
                or not self.db.execute(
                    "SELECT 1 FROM readings WHERE user_id=? AND reading_id=?", (user_id, rid)
                ).fetchone()
            ):
                return "REJECT", "missing_reading", None, 0
            scope = f"reading:{rid}"
        evidence = source["text"][claim.start : claim.end]
        timestamp = datetime.fromisoformat(source["created_at"])
        if not evidence or timestamp.tzinfo is None:
            return "REJECT", "invalid_evidence", None, 0
        timestamp = timestamp.astimezone(UTC)
        at, sequence = timestamp.isoformat(), source["sequence"]
        multi = spec.get("cardinality") == "multi"
        correcting_multi = multi and claim.op == "correct"
        forgetting = claim.op == "forget"
        rows = self.db.execute(
            "SELECT * FROM memory_facts WHERE user_id=? AND key=? AND scope=? "
            "AND status='active' AND valid_to IS NULL",
            (user_id, key, scope),
        ).fetchall()
        selected = None
        if fact_id is not None:
            selected = next((r for r in rows if r["fact_id"] == fact_id), None)
            if selected is None or not (
                forgetting or (correcting_multi and key == "concern.current")
            ):
                return "REJECT", "not_found", None, 0
            # Check the owner and current version before reporting a collision.
            # A correction cannot merge two independently pinned concerns.
            if correcting_multi and any(
                r["fact_id"] != fact_id and r["value"] == value for r in rows
            ):
                return "REJECT", "value_exists", None, 0

        def outdated(last_at, last_session, last_sequence):
            # Only one session's sequence numbers are comparable. An equal timestamp
            # in a different session cannot establish that this input is newer.
            if at != last_at:
                return at < last_at
            return session_id != last_session or last_sequence is None or sequence <= last_sequence

        if forgetting and multi and value is not None:
            matches = [r for r in rows if r["value"] in evidence]
            if len(matches) > 1:
                return "REJECT", "ambiguous", None, 0
            if not matches and fact_id is None:
                # Even before its first extraction, a named item can be withdrawn.
                self._tombstone(user_id, key, scope, _hash(value), at, session_id, sequence)
                return "NOOP", "not_found", None, 0
            if not matches or matches[0]["value"] != value:
                return "REJECT", "not_found", None, 0
        if selected is not None:
            rows = [selected]
            if forgetting and value is None:
                value = selected["value"]
        if correcting_multi:
            # A correction names the replacement, not the old item. Neither
            # a pin nor an existing copy of the new value identifies a target.
            if len(rows) > 1:
                return "REJECT", "ambiguous_correction", None, 0
        elif multi and value is not None:
            rows = [r for r in rows if r["value"] == value]
        value_hash = _hash(value) if value else ""
        # A later withdrawal may have changed which item appears to be the
        # sole candidate. This only matters when inferring the correction target.
        markers = self.withdrawal_markers(
            user_id, key, scope, value, any_value=correcting_multi and fact_id is None
        )
        if any(
            outdated(m["retracted_at"], m["source_session"], m["source_sequence"]) for m in markers
        ):
            return "NOOP", "stale_source", None, 0
        if any(
            outdated(r["confirmed_at"], r["confirmed_session"], r["confirmed_sequence"])
            for r in rows
        ):
            return "NOOP", "stale_source", None, 0
        if forgetting:
            if claim.setting_days_ago is not None:
                # Match the calendar dates shown in the account's memory panel.
                # A stale "yesterday" request cannot remove a newer preference.
                zone = ZoneInfo("Asia/Shanghai")
                requested = timestamp.astimezone(zone).date() - timedelta(
                    days=claim.setting_days_ago
                )
                if (
                    not rows
                    or datetime.fromisoformat(rows[0]["confirmed_at"]).astimezone(zone).date()
                    != requested
                ):
                    return "REJECT", "not_found", None, 0
            if value and rows and rows[0]["value"] not in equivalent_values(key, value):
                # The user can deny an earlier, still pending job search while
                # their current status is e.g. employed. Fence only the denied
                # value without retiring or reconfirming the unrelated record.
                if fact_id is None and key == "career.status":
                    self._tombstone(user_id, key, scope, value_hash, at, session_id, sequence)
                    return "NOOP", "not_found", None, 0
                return "REJECT", "not_found", None, 0
            if fact_id is not None and not rows:
                return "REJECT", "not_found", None, 0
            for row in rows:
                self._retire(row, "retracted", at)
            # A withdrawn single-valued field must not be repopulated by a
            # delayed, different value from before this withdrawal.
            marker = "" if rows and not multi else value_hash
            self._tombstone(user_id, key, scope, marker, at, session_id, sequence)
            if not rows:
                return "NOOP", "not_found", None, 0
            return "RETRACT", "forgotten", rows[0]["fact_id"] if len(rows) == 1 else None, len(rows)

        previous = rows[0] if rows else None
        ttl = spec.get("ttl_days")
        expires = (timestamp + timedelta(days=ttl)).isoformat() if ttl else None
        if expires and expires <= _now().isoformat():
            return "NOOP", "stale_source", None, 0
        if previous and previous["value"] in equivalent_values(key, value):
            self.db.execute(
                "UPDATE memory_facts SET confirmed_at=?,confirmed_session=?,confirmed_sequence=?,"
                "expires_at=? WHERE user_id=? AND fact_id=?",
                (at, session_id, sequence, expires, user_id, previous["fact_id"]),
            )
            return "NOOP", "confirmed", previous["fact_id"], 0

        identity = uuid.uuid4().hex
        op, reason = "ADD", "new"
        pinned = False
        if previous:
            if claim.op == "correct":
                op, reason = "CORRECT", "corrected"
                self._retire(previous, "corrected", previous["valid_from"], replacement=identity)
                if correcting_multi:
                    pinned = previous["pinned"]
                    # An ordinary add checks its own value only. Prevent a
                    # delayed confirmation from reviving the corrected item.
                    self._tombstone(
                        user_id, key, "user", _hash(previous["value"]), at, session_id, sequence
                    )
            else:
                op, reason = "SUPERSEDE", "changed"
                self._retire(previous, "superseded", at, replacement=identity)
        self.db.execute(
            "INSERT INTO memory_facts(fact_id,user_id,key,scope,cardinality,value,evidence,"
            "source_message_id,evidence_start,evidence_end,source_session,actor,valid_from,"
            "known_at,confirmed_at,confirmed_session,confirmed_sequence,expires_at,status,importance,pinned) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?,?)",
            (
                identity,
                user_id,
                key,
                scope,
                spec.get("cardinality", "single"),
                value,
                evidence,
                source["message_id"],
                claim.start,
                claim.end,
                session_id,
                actor,
                at,
                _now().isoformat(),
                at,
                session_id,
                sequence,
                expires,
                spec.get("importance", 0.5),
                pinned,
            ),
        )
        index_item(self.db, user_id, "fact", identity, key, value)
        return op, reason, identity, 1

    def _tombstone(
        self,
        user_id: str,
        key: str,
        scope: str,
        value_hash: str,
        at: str,
        session_id: str | None = None,
        sequence: int | None = None,
    ) -> None:
        self.db.execute(
            "INSERT INTO memory_tombstones(user_id,key,scope,value_hash,retracted_at,"
            "source_session,source_sequence) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(user_id,key,scope,value_hash) DO UPDATE SET "
            "retracted_at=excluded.retracted_at,source_session=excluded.source_session,"
            "source_sequence=excluded.source_sequence WHERE excluded.retracted_at>=retracted_at",
            (user_id, key, scope, value_hash, at, session_id, sequence),
        )

    def set_pinned(self, user_id: str, fact_id: str, pinned: bool, generation: int) -> bool:
        with self._write():
            self.require_grant(user_id, generation)
            fact = self.db.execute(
                "SELECT key,pinned FROM memory_facts WHERE user_id=? AND fact_id=? "
                "AND status='active' AND valid_to IS NULL AND (expires_at IS NULL OR expires_at>?)",
                (user_id, fact_id, _now().isoformat()),
            ).fetchone()
            if not fact:
                return False
            if fact["pinned"] != pinned:
                self.db.execute(
                    "UPDATE memory_facts SET pinned=? WHERE user_id=? AND fact_id=?",
                    (pinned, user_id, fact_id),
                )
                self._event(
                    user_id, "PIN" if pinned else "UNPIN", fact["key"], "user_choice", "ui", fact_id
                )
            return True

    def _retire(
        self,
        row: sqlite3.Row,
        status: str,
        valid_to: str | None,
        *,
        replacement: str | None = None,
    ) -> None:
        owner = (row["user_id"], row["fact_id"])
        changed_at = row["expires_at"] if status == "expired" else _now().isoformat()
        self.db.execute(
            "UPDATE memory_facts SET status=?,valid_to=?,superseded_by=?,pinned=0,status_changed_at=? "
            "WHERE user_id=? AND fact_id=?",
            (status, valid_to, replacement, changed_at, *owner),
        )
        self.db.execute(
            "DELETE FROM memory_fts WHERE user_id=? AND kind='fact' AND item_id=?", owner
        )

    def expire_due(self, user_id: str | None = None) -> set[str]:
        """Expire by confirmation time; do not infer when a real-world fact ceased to be true."""
        now = _now()
        cutoff = (now - timedelta(days=30)).isoformat()
        scope = " AND user_id=?" if user_id is not None else ""
        owner = (user_id,) if user_id is not None else ()
        due = "status='active' AND expires_at<=?"
        purge = "status IN ('expired','corrected','retracted') AND status_changed_at<=?"
        if not self.db.execute(
            f"SELECT 1 FROM memory_facts WHERE (({due}) OR ({purge})){scope} LIMIT 1",
            (now.isoformat(), cutoff, *owner),
        ).fetchone():
            return set()
        with self._write():
            rows = self.db.execute(
                f"SELECT * FROM memory_facts WHERE {due}{scope}", (now.isoformat(), *owner)
            ).fetchall()
            for row in rows:
                self._retire(row, "expired", row["valid_to"])
                self._event(row["user_id"], "EXPIRE", row["key"], "ttl", "system", row["fact_id"])
            removed = self.db.execute(
                f"DELETE FROM memory_facts WHERE {purge}{scope} RETURNING user_id,fact_id",
                (cutoff, *owner),
            ).fetchall()
            for row in removed:
                self._remove_links(row["user_id"], row["fact_id"])
        return {r["user_id"] for r in rows}

    def invalidate(self, user_id: str, *, disable: bool = False) -> None:
        # Jobs may hold multiple messages. Discard the entire old batch even if
        # only one fact was removed, before it can be handed to an extractor.
        self.db.execute("DELETE FROM memory_jobs WHERE user_id=?", (user_id,))
        # CLI/guest databases can exist before the first AccountStore is opened.
        if self._has_accounts():
            assignments = "memory_generation=memory_generation+1"
            if disable:
                assignments += ",memory_enabled=0,memory_consent_version=NULL"
            self.db.execute(f"UPDATE accounts SET {assignments} WHERE user_id=?", (user_id,))

    def clear(self, user_id: str) -> None:
        self.invalidate(user_id, disable=True)
        for table in (
            "memory_facts",
            "memory_tombstones",
            "episodes",
            "memory_fts",
            "memory_usage",
            "memory_events",
        ):
            self.db.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))

    def data(self, user_id: str) -> dict:
        """Management/export includes retained history, even while recall is off."""
        self.expire_due(user_id)
        facts = self.db.execute(
            "SELECT * FROM memory_facts WHERE user_id=? ORDER BY known_at DESC,fact_id",
            (user_id,),
        )
        episodes = self.db.execute(
            "SELECT * FROM episodes WHERE user_id=? ORDER BY ended_at DESC,episode_id",
            (user_id,),
        )
        data = {
            "facts": [_fact_view(row) for row in facts],
            "episodes": [dict(row) for row in episodes],
        }
        for episode in data["episodes"]:
            episode.pop("user_id")
            for field in ("reading_ids", "response_ids", "topics"):
                episode[field] = json.loads(episode[field])
        return data

    def delete_fact(self, user_id: str, fact_id: str) -> bool:
        fact = self.db.execute(
            "DELETE FROM memory_facts WHERE user_id=? AND fact_id=? RETURNING key,scope,value",
            (user_id, fact_id),
        ).fetchone()
        if fact is None:
            return False
        self.invalidate(user_id)
        self._remove_links(user_id, fact_id)
        self._tombstone(
            user_id, fact["key"], fact["scope"], _hash(fact["value"]), _now().isoformat()
        )
        self._event(user_id, "RETRACT", fact["key"], "user_deleted", "ui", fact_id)
        return True

    def _remove_links(self, user_id: str, fact_id: str) -> None:
        self.db.execute(
            "DELETE FROM memory_fts WHERE user_id=? AND kind='fact' AND item_id=?",
            (user_id, fact_id),
        )
        self.db.execute(
            "UPDATE memory_facts SET superseded_by=NULL WHERE user_id=? AND superseded_by=?",
            (user_id, fact_id),
        )

    def remove_readings(self, user_id: str, reading_ids: list[str]) -> None:
        """Remove derived data after the owned readings and responses were deleted."""
        self.invalidate(user_id)
        ids = json.dumps(reading_ids)
        self.db.execute(
            "DELETE FROM memory_fts WHERE user_id=?1 AND ("
            "(kind='reading' AND item_id IN (SELECT value FROM json_each(?2))) OR "
            "(kind='response' AND parent_id IN (SELECT value FROM json_each(?2))) OR "
            "(kind='fact' AND item_id IN (SELECT fact_id FROM memory_facts WHERE user_id=?1 "
            "AND scope IN (SELECT 'reading:'||value FROM json_each(?2)))))",
            (user_id, ids),
        )
        for table in ("memory_facts", "memory_tombstones"):
            self.db.execute(
                f"DELETE FROM {table} WHERE user_id=? AND scope IN "
                "(SELECT 'reading:'||value FROM json_each(?))",
                (user_id, ids),
            )
        # A follow-up may belong to a different session from its parent reading.
        affected = self.db.execute(
            "SELECT * FROM episodes WHERE user_id=? AND ("
            "EXISTS(SELECT 1 FROM json_each(reading_ids) WHERE value IN "
            "(SELECT value FROM json_each(?))) OR "
            "EXISTS(SELECT 1 FROM json_each(response_ids) WHERE NOT EXISTS "
            "(SELECT 1 FROM reading_responses WHERE user_id=? AND response_id=value)))",
            (user_id, ids, user_id),
        ).fetchall()
        for episode in affected:
            self._prune_episode(user_id, episode)
        self.db.execute(
            "DELETE FROM memory_usage WHERE user_id=?1 AND ("
            "(kind='reading' AND item_id IN (SELECT value FROM json_each(?2))) OR "
            "(kind='response' AND item_id NOT IN "
            "(SELECT response_id FROM reading_responses WHERE user_id=?1)) OR "
            "(kind='episode' AND item_id NOT IN (SELECT episode_id FROM episodes WHERE user_id=?1)))",
            (user_id, ids),
        )

    def _prune_episode(self, user_id: str, episode: sqlite3.Row) -> None:
        from memory.episodes import write_episode

        write_episode(
            self.db,
            user_id,
            episode["session_id"],
            json.loads(episode["reading_ids"]),
            json.loads(episode["response_ids"]),
            enabled=self.enabled(user_id),
            existing=episode,
        )
