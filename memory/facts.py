"""Account memory storage shared by the account and application connections.

Mutations use the caller's transaction. A consent change or deletion must commit
together with invalidation of any work that still holds the old inputs.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime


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
        CREATE TABLE IF NOT EXISTS memory_events(
          event_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, fact_id TEXT, op TEXT NOT NULL,
          key TEXT NOT NULL, reason TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS memory_events_user ON memory_events(user_id);
        """)

    def invalidate(self, user_id: str, *, disable: bool = False) -> None:
        # Jobs may hold multiple messages. Discard the entire old batch even if
        # only one fact was removed, before it can be handed to an extractor.
        self.db.execute("DELETE FROM memory_jobs WHERE user_id=?", (user_id,))
        # CLI/guest databases can exist before the first AccountStore is opened.
        if "memory_generation" in {r[1] for r in self.db.execute("PRAGMA table_info(accounts)")}:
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
            "memory_events",
        ):
            self.db.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))

    def data(self, user_id: str) -> dict:
        """Management/export includes retained history, even while recall is off."""
        facts = self.db.execute(
            "SELECT * FROM memory_facts WHERE user_id=? ORDER BY known_at DESC,fact_id",
            (user_id,),
        )
        episodes = self.db.execute(
            "SELECT * FROM episodes WHERE user_id=? ORDER BY ended_at DESC,episode_id",
            (user_id,),
        )
        data = {"facts": [dict(row) for row in facts], "episodes": [dict(row) for row in episodes]}
        for fact in data["facts"]:
            fact.pop("user_id")
            fact["pinned"] = bool(fact["pinned"])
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
        self.db.execute(
            "DELETE FROM memory_fts WHERE user_id=? AND kind='fact' AND item_id=?",
            (user_id, fact_id),
        )
        self.db.execute(
            "UPDATE memory_facts SET superseded_by=NULL WHERE user_id=? AND superseded_by=?",
            (user_id, fact_id),
        )
        now = datetime.now(UTC).isoformat()
        value_hash = hashlib.sha256(fact["value"].encode()).hexdigest()
        self.db.execute(
            "INSERT INTO memory_tombstones(user_id,key,scope,value_hash,retracted_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(user_id,key,scope,value_hash) DO UPDATE SET "
            "retracted_at=MAX(retracted_at,excluded.retracted_at)",
            (user_id, fact["key"], fact["scope"], value_hash, now),
        )
        self.db.execute(
            "INSERT INTO memory_events(event_id,user_id,fact_id,op,key,reason,actor,at) "
            "VALUES(?,?,?,'RETRACT',?,'user_deleted','ui',?)",
            (uuid.uuid4().hex, user_id, fact_id, fact["key"], now),
        )
        return True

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

    def _prune_episode(self, user_id: str, episode: sqlite3.Row) -> None:
        identity = (user_id, episode["episode_id"])
        self.db.execute(
            "DELETE FROM memory_fts WHERE user_id=? AND kind='episode' AND item_id=?", identity
        )
        # The previous digest and topics may contain the deleted question. Only
        # derive the replacement from surviving records owned by this user.
        readings = self.db.execute(
            "SELECT reading_id,question,question_type,systems_used FROM readings WHERE user_id=? "
            "AND reading_id IN (SELECT value FROM json_each(?)) ORDER BY created_at,reading_id",
            (user_id, episode["reading_ids"]),
        ).fetchall()
        responses = self.db.execute(
            "SELECT response_id,question FROM reading_responses WHERE user_id=? "
            "AND response_id IN (SELECT value FROM json_each(?)) ORDER BY created_at,response_id",
            (user_id, episode["response_ids"]),
        ).fetchall()
        if not readings and not responses:
            self.db.execute("DELETE FROM episodes WHERE user_id=? AND episode_id=?", identity)
            return
        topics = [
            {"question_type": r["question_type"], "systems": json.loads(r["systems_used"])}
            for r in readings
        ]
        self.db.execute(
            "UPDATE episodes SET reading_ids=?,response_ids=?,topics=?,digest=? "
            "WHERE user_id=? AND episode_id=?",
            (
                json.dumps([r["reading_id"] for r in readings]),
                json.dumps([r["response_id"] for r in responses]),
                json.dumps(topics, ensure_ascii=False),
                "\n".join(r["question"] for r in [*readings, *responses]),
                *identity,
            ),
        )
