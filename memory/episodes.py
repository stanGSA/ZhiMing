"""Deterministic session locators. Never pass a digest to a memory writer."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from memory.history import render_snapshot
from memory.retrieval import BEIJING, _question, _redact, index_item
from memory.topics import labels

SYSTEM_LABELS = {
    "bazi": "八字",
    "astro": "西方占星",
    "tarot": "塔罗",
    "name": "姓名五格",
    "dream": "解梦",
    "daily": "每日运势",
}


def _line(row, *, response=False):
    day = datetime.fromisoformat(row["created_at"]).astimezone(BEIJING).date()
    systems = "、".join(SYSTEM_LABELS.get(s, s) for s in json.loads(row["systems_used"]))
    title = "追问" if response else "问题"
    lines = [f"{day} · {systems} · {title}：{_question(row)}"]
    if not response:
        state = {
            key: json.loads(row[key] or "null")
            for key in ("tarot_json", "calculations_json", "birth_context_json")
        }
        facts = [
            value
            for key, value in render_snapshot(state).items()
            if key.startswith(("tarot:", "daily:card")) or key.endswith("_pillar")
        ]
        if facts:
            lines.append("计算快照：" + "；".join(facts))
    summary = json.loads(row["output_json"]).get("summary")
    if summary:
        lines.append("当时的解释（模型生成）：" + _redact(row, summary))
    return "\n".join(lines)


def write_episode(
    db: sqlite3.Connection,
    user_id: str,
    session_id: str,
    reading_ids: list[str],
    response_ids: list[str],
    *,
    enabled: bool,
    existing=None,
) -> None:
    """Rebuild exclusively from surviving records. Called inside the owner's transaction."""
    replies = db.execute(
        "SELECT r.*,p.birth_context_json,p.systems_used FROM reading_responses r "
        "JOIN readings p ON p.reading_id=r.reading_id AND p.user_id=r.user_id "
        "WHERE r.user_id=? AND r.response_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY r.created_at,r.response_id",
        (user_id, json.dumps(response_ids)),
    ).fetchall()
    # A follow-up to an older reading needs its parent's ID for peek_reading.
    parents = set(reading_ids).union(r["reading_id"] for r in replies)
    readings = db.execute(
        "SELECT * FROM readings WHERE user_id=? AND reading_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY created_at,reading_id",
        (user_id, json.dumps(sorted(parents))),
    ).fetchall()
    identity = existing["episode_id"] if existing else session_id
    if existing:
        db.execute(
            "DELETE FROM memory_fts WHERE user_id=? AND kind='episode' AND item_id=?",
            (user_id, identity),
        )
        db.execute("DELETE FROM episodes WHERE user_id=? AND episode_id=?", (user_id, identity))
    if not readings:
        return
    # A parent may predate consent even within this session. Keep it as a
    # locator only, including when pruning the digest after another deletion.
    direct = set(reading_ids)
    current = [
        r
        for r in readings
        if r["reading_id"] in direct
        and (
            identity != session_id
            or (
                r["session_id"] == session_id
                and (not existing or r["created_at"] >= existing["started_at"])
            )
        )
    ]
    entries = sorted([*current, *replies], key=lambda r: r["created_at"])
    if not entries:
        return
    digest = "\n".join(_line(r, response="response_id" in r.keys()) for r in entries)
    topics = sorted(
        {r["question_type"] for r in current}
        | {tag for r in entries for tag in json.loads(r["systems_used"])}
        | {tag for r in current for tag in labels(_question(r), r["question_type"])}
        | {tag for r in replies for tag in labels(_question(r))}
    )
    db.execute(
        "INSERT INTO episodes(episode_id,user_id,session_id,started_at,ended_at,reading_ids,"
        "response_ids,topics,digest) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            identity,
            user_id,
            session_id,
            existing["started_at"] if existing else entries[0]["created_at"],
            existing["ended_at"] if existing else datetime.now(UTC).isoformat(),
            json.dumps([r["reading_id"] for r in readings]),
            json.dumps([r["response_id"] for r in replies]),
            json.dumps(topics, ensure_ascii=False),
            digest,
        ),
    )
    if enabled:
        index_item(db, user_id, "episode", identity, digest)
