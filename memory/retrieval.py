"""Consent-scoped, offline retrieval. Only locators leave this module.

The source tables own identity, dates and membership. FTS can propose a key,
but neither an orphaned index row nor another account's hit can create a result.
"""

from __future__ import annotations

import calendar
import json
import math
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Protocol
from zoneinfo import ZoneInfo

from common.birth_sampling import redact_sampled_time_text
from common.input_evidence import RANGE_EXPR, chinese_number
from memory.claims import KEYS, valid_value
from memory.topics import TopicQuery, labels, located_topic

if TYPE_CHECKING:
    import sqlite3

    from memory.store import Store

BEIJING = ZoneInfo("Asia/Shanghai")
MIN_SCORE = 0.20
DECAY_DAYS = {"fact": 90, "episode": 30, "reading": 60, "response": 60}


class Retriever(Protocol):
    def search(
        self,
        user_id: str,
        query: str,
        *,
        generation: int,
        system: str | Sequence[str] | None = None,
        question_type: str | None = None,
        topic: str | None = None,
        kinds: Sequence[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        exclude_id: str | None = None,
        automatic: bool = False,
    ) -> list[dict]: ...


def _bigrams(text: str) -> Iterator[str]:
    # Only word characters reach MATCH, even for a model-supplied FTS expression.
    for word in re.findall(r"[^\W_]+", text.casefold()):
        if len(word) == 1:
            yield word
        for i in range(len(word) - 1):
            yield word[i : i + 2]


def index_item(
    db: sqlite3.Connection,
    user_id: str,
    kind: str,
    item_id: str,
    *texts: str,
    parent_id: str | None = None,
) -> None:
    """Append one new immutable version, in the source's write transaction."""
    tokens = " ".join(_bigrams(" ".join(texts)))
    db.execute(
        "INSERT INTO memory_fts(item_id,kind,parent_id,user_id,tokens) VALUES(?,?,?,?,?)",
        (item_id, kind, parent_id, user_id, tokens),
    )


def _prose(value) -> Iterator[str]:
    """Include nested section text but never use evidence or reference IDs as keywords."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for part in value:
            yield from _prose(part)
    elif isinstance(value, dict):
        for key, part in value.items():
            if key not in {"ref_ids", "memory_refs", "evidence", "systems_used", "verdict"}:
                yield from _prose(part)


def _redact(row: sqlite3.Row, text: str) -> str:
    context = json.loads(row["birth_context_json"] or "{}") or {}
    return redact_sampled_time_text(
        text,
        context.get("_sampled_time"),
        (context.get("birth") or {}).get("time_period") or "unknown",
    )


def _question(row: sqlite3.Row) -> str:
    # Never index or replay appended form values, spread hints or a restoration instruction.
    text = row["question"]
    if text.startswith("我的姓名是“"):
        text = text.partition("\n")[2]
    return _redact(row, text.partition("\n")[0].strip()) or "未命名问题"


def _answer(row: sqlite3.Row) -> str:
    return _redact(row, " ".join(_prose(json.loads(row["output_json"]))))


def index_readings(
    db: sqlite3.Connection,
    user_id: str,
    *,
    reading_id: str | None = None,
    response_id: str | None = None,
) -> None:
    """Index one insert, or backfill after the account accepts the current policy."""
    if response_id is None:
        sql = (
            "SELECT reading_id,question,output_json,tarot_json,birth_context_json "
            "FROM readings WHERE user_id=?"
        )
        params = [user_id]
        if reading_id is not None:
            sql += " AND reading_id=?"
            params.append(reading_id)
        for row in db.execute(sql, params):
            cards = (json.loads(row["tarot_json"] or "null") or {}).get("cards", [])
            index_item(
                db,
                user_id,
                "reading",
                row["reading_id"],
                _question(row),
                _answer(row),
                *(c.get("name", "") for c in cards),
            )
    if reading_id is None:
        sql = (
            "SELECT r.response_id,r.reading_id,r.question,r.output_json,p.birth_context_json "
            "FROM reading_responses r "
            "JOIN readings p ON p.reading_id=r.reading_id AND p.user_id=r.user_id WHERE r.user_id=?"
        )
        params = [user_id]
        if response_id is not None:
            sql += " AND r.response_id=?"
            params.append(response_id)
        for row in db.execute(sql, params):
            index_item(
                db,
                user_id,
                "response",
                row["response_id"],
                _question(row),
                _answer(row),
                parent_id=row["reading_id"],
            )


def _month(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def date_range(query: str, today: date) -> tuple[date | None, date | None]:
    """Inclusive dates; callers convert stored UTC timestamps to the account UI's timezone."""
    if span := RANGE_EXPR.search(query):
        start = date(*map(int, span.groups()[:3]))
        end = date(
            int(span[4] or start.year),
            int(span[5] or span[7] or start.month),
            int(span[6] or span[8] or span[9]),
        )
        return start, end
    iso = re.search(r"(?<!\d)(\d{4})[-/](\d{1,2})(?:[-/](\d{1,2}))?(?!\d)", query)
    if iso:
        y, m, d = iso.groups()
        if d:
            day = date(int(y), int(m), int(d))
            return day, day
        return _month(int(y), int(m))
    if "上个月" in query or "上月" in query:
        last = today.replace(day=1) - timedelta(days=1)
        return _month(last.year, last.month)
    if "本月" in query or "这个月" in query:
        return _month(today.year, today.month)
    for name, offset in (("昨天", 1), ("前天", 2), ("今天", 0)):
        if name in query:
            day = today - timedelta(days=offset)
            return day, day
    if "上周" in query or "本周" in query:
        monday = today - timedelta(days=today.weekday() + (7 if "上周" in query else 0))
        return monday, monday + timedelta(days=6)
    year = today.year
    year_marker = re.search(r"(\d{4}|今|去|前)年", query)
    if year_marker:
        token = year_marker[1]
        year = int(token) if token.isdigit() else year - {"今": 0, "去": 1, "前": 2}[token]
    num = r"(\d{1,2}|[一二三四五六七八九十]{1,3})"
    match = re.search(rf"(?<!\d){num}月(?:{num}[日号])?", query)
    if match:
        month = chinese_number(match[1])
        if match[2]:
            day = date(year, month, chinese_number(match[2]))
            return day, day
        return _month(year, month)
    if year_marker:
        return date(year, 1, 1), date(year, 12, 31)
    return None, None


def _period(query: str, since: str | None, until: str | None, now: datetime):
    if not (since or until):
        return date_range(query, now.astimezone(BEIJING).date())
    lo = date.fromisoformat(since) if since else None
    hi = date.fromisoformat(until) if until else None
    if lo and hi and lo > hi:
        raise ValueError("起始日期不能晚于结束日期。")
    return lo, hi


def _when(item: dict) -> datetime:
    stamp = datetime.fromisoformat(item["created_at"])
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _day(item: dict) -> date:
    return _when(item).astimezone(BEIJING).date()


def _in_range(item: dict, lo: date | None, hi: date | None) -> bool:
    return (lo is None or _day(item) >= lo) and (hi is None or _day(item) <= hi)


_TOPIC_END = (
    r"(?:时|的?时候|的?那次|[，,。！？!?；;]|抽(?:到|了|的|过|牌)|"
    r"的?(?:塔罗|八字|占星|姓名|梦境)?(?:牌面|解读|记录|结果|问题|建议))"
)


def explicit_topic(query: str) -> str | None:
    # An explicit phrase constrains all routes, even if the model rewrites its query.
    match = re.search(
        r"[「“](.{1,30}?)[」”]|(?:(?:聊|(?<![请追询])问)(?:了|过|到)?的?|关于)"
        r"([^，,。！？!?；;]{2,30}?)" + _TOPIC_END,
        query,
    )
    if not match:
        # "上个月的上海换工作记录" omits 聊/关于. Only treat a known
        # subject as a constraint here, not a generic request like 上次抽牌时.
        short = re.search(
            r"(?:上(?:一)?[次回]|上个?月|上周|昨天|前天)的?"
            r"([^，,。！？!?；;]{2,24}?)" + _TOPIC_END,
            query,
        )
        return short[1] if short and labels(short[1]) else located_topic(query)
    value = (match[1] or match[2]).strip(" 「」“”")
    if re.search(r"什么|哪个|上次|这次", value) or re.fullmatch(
        r"(?:塔罗|八字|占星|姓名|梦境|历史|追问)?(?:解读|记录|牌面|问题|结果)?", value
    ):
        return located_topic(query)
    return value


def _systems(system: str | Sequence[str] | None) -> set[str]:
    return {system} if isinstance(system, str) else set(system or ())


def _topic_matches(catalog: list[dict], focus: TopicQuery) -> set[tuple[str, str]]:
    """Resolve old and new records from the same sanitized source fields.

    Parent questions give context to short follow-ups. An episode locator exposes
    every linked reading to peek, so a mixed episode cannot satisfy a narrow scope.
    """
    if not (focus.explicit or focus.terms):
        return set()
    matched: set[tuple[str, str]] = set()
    for row in catalog:
        kind = row["kind"]
        if kind == "episode":
            ids = row["reading_ids"]
            eligible = bool(ids) and all(("reading", rid) in matched for rid in ids)
        else:
            eligible = focus.matches(
                row.get("value", row["question"]),
                question_type=row["question_type"],
                topic=KEYS[row["key"]].get("topic") if kind == "fact" else None,
            )
            if (
                kind == "response"
                and not eligible
                and ("reading", row["parent_id"]) in matched
                and not labels(row["question"])
            ):
                eligible = True
        if eligible:
            matched.add((kind, row["item_id"]))
    return matched


def _score(item: dict, now: datetime, relevance: float, match: bool) -> float:
    days = max(0, (now - _when(item)).total_seconds() / 86400)
    recency = math.exp(-days / DECAY_DAYS[item["kind"]])
    importance = min(1, item.get("importance", 0.5) + 0.05 * item["use_count"])
    return 0.50 * relevance + 0.25 * recency + 0.15 * importance + 0.10 * match


def _top(items: list[dict]) -> list[dict]:
    ordered = sorted(items, key=lambda i: (i["score"], _when(i), i["item_id"]), reverse=True)
    kept: list[dict] = []
    covered: set[str] = set()
    for item in ordered:
        if item["kind"] == "episode":
            covered.update(item["reading_ids"])
            kept = [i for i in kept if i["kind"] != "reading" or i["item_id"] not in covered]
        if item["kind"] == "reading" and (
            item["item_id"] in covered or sum(i["kind"] == "reading" for i in kept) >= 2
        ):
            continue
        kept.append(item)
        if len(kept) == 5:
            break
    return kept


class SQLiteRetriever:
    def __init__(self, store: Store):
        self.store = store
        self.db = store.db

    @contextmanager
    def _snapshot(self, user_id: str, generation: int) -> Iterator[None]:
        """Authorization, FTS and source metadata must describe one database state."""
        self.db.execute("SAVEPOINT recall_snapshot")
        try:
            self.store.memory.require_grant(user_id, generation)
            yield
        finally:
            self.db.execute("RELEASE recall_snapshot")

    def _history(self, user_id: str, exclude_id: str | None) -> Iterator[dict]:
        rows = self.db.execute(
            "SELECT reading_id,question,question_type,systems_used,created_at,birth_context_json FROM readings "
            "WHERE user_id=? AND reading_id IS NOT ? ORDER BY created_at DESC,reading_id DESC",
            (user_id, exclude_id),
        )
        for row in rows:
            yield dict(
                kind="reading",
                item_id=row["reading_id"],
                parent_id=None,
                question=_question(row),
                question_type=row["question_type"],
                systems=json.loads(row["systems_used"]),
                created_at=row["created_at"],
            )

    def previous(
        self,
        user_id: str,
        query: str,
        *,
        generation: int,
        system: str | Sequence[str] | None = None,
        question_type: str | None = None,
        exclude_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
        topic: str | None = None,
    ) -> list[dict]:
        """Resolve 上次 without BM25. Return *all* ties on the newest Beijing day."""
        systems = _systems(system)
        topic = topic or explicit_topic(query)
        focus = TopicQuery(query, topic)
        lo, hi = _period(query, since, until, datetime.now(UTC))
        with self._snapshot(user_id, generation):
            rows = [
                item
                for item in self._history(user_id, exclude_id)
                if (not systems or systems.intersection(item["systems"]))
                and (not question_type or question_type == item["question_type"])
                and (
                    not (topic or focus.terms)
                    or focus.matches(item["question"], question_type=item["question_type"])
                )
                and _in_range(item, lo, hi)
            ]
        rows.sort(key=_when, reverse=True)
        return [row for row in rows if _day(row) == _day(rows[0])]

    def _catalog(self, user_id: str, exclude_id: str | None, automatic: bool) -> Iterator[dict]:
        # Read only locators, not potentially large old calculations and model output.
        parents = {row["item_id"]: row for row in self._history(user_id, exclude_id)}
        yield from parents.values()
        responses = self.db.execute(
            "SELECT r.response_id,r.reading_id,r.question,r.created_at,p.birth_context_json "
            "FROM reading_responses r JOIN readings p ON p.reading_id=r.reading_id "
            "AND p.user_id=r.user_id WHERE r.user_id=?",
            (user_id,),
        )
        response_ids = set()
        for row in responses:
            parent = parents.get(row["reading_id"])
            if parent:
                response_ids.add(row["response_id"])
                yield dict(
                    kind="response",
                    item_id=row["response_id"],
                    parent_id=row["reading_id"],
                    question=_question(row),
                    created_at=row["created_at"],
                    question_type=parent["question_type"],
                    systems=parent["systems"],
                )
        for fact in self.store.memory.active_facts(user_id):
            key = fact["key"]
            if not valid_value(key, fact["value"]):
                continue
            spec = KEYS[key]
            if automatic and (fact["pinned"] or spec.get("core") or key == "tarot.spread"):
                continue
            yield dict(
                kind="fact",
                item_id=fact["fact_id"],
                parent_id=None,
                question="",
                question_type=None,
                systems=spec.get("systems", []),
                key=key,
                scope=fact["scope"],
                value=fact["value"],
                confirmed_at=fact["confirmed_at"],
                created_at=fact["confirmed_at"],
                importance=fact["importance"],
                use_count=fact["use_count"],
            )
        for row in self.db.execute("SELECT * FROM episodes WHERE user_id=?", (user_id,)):
            reading_ids = json.loads(row["reading_ids"])
            linked_responses = json.loads(row["response_ids"])
            if not parents.keys() >= set(reading_ids) or not response_ids.issuperset(
                linked_responses
            ):
                continue
            yield dict(
                kind="episode",
                item_id=row["episode_id"],
                parent_id=None,
                question="",
                question_type=None,
                systems=sorted({s for rid in reading_ids for s in parents[rid]["systems"]}),
                created_at=row["ended_at"],
                digest=row["digest"],
                reading_ids=reading_ids,
                response_ids=linked_responses,
                topics=json.loads(row["topics"]),
            )

    def _hits(
        self, user_id: str, query: str, focus: TopicQuery, narrow: bool
    ) -> dict[tuple[str, str], float]:
        original = list(dict.fromkeys(_bigrams(query)))[:96]
        # A synonym is one FTS phrase of adjacent bigrams. An isolated 工作
        # from 换工作 would incorrectly retrieve 找工作 and every other job.
        phrases = [" ".join(_bigrams(word)) for word in focus.phrases[:48]]
        if not original and not phrases:
            return {}
        expression = " OR ".join(f'"{token}"' for token in dict.fromkeys(original + phrases))
        if narrow:
            required = " OR ".join(f'"{phrase}"' for phrase in phrases)
            expression = (
                required if query.strip() in focus.phrases else f"({required}) AND ({expression})"
            )
        rows = self.db.execute(
            "SELECT kind,item_id,bm25(memory_fts) AS rank FROM memory_fts "
            "WHERE user_id=? AND memory_fts MATCH ?",
            (user_id, expression),
        )
        return {(row["kind"], row["item_id"]): -row["rank"] for row in rows}

    def search(
        self,
        user_id: str,
        query: str,
        *,
        generation: int,
        system: str | Sequence[str] | None = None,
        question_type: str | None = None,
        topic: str | None = None,
        kinds: Sequence[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        exclude_id: str | None = None,
        automatic: bool = False,
    ) -> list[dict]:
        now = datetime.now(UTC)
        systems = _systems(system)
        topic = topic or (located_topic(query) if automatic else explicit_topic(query))
        focus = TopicQuery(query, topic)
        narrow = not topic and bool(focus.phrases)
        try:
            lo, hi = _period(query, since, until, now)
        except ValueError:
            if not automatic or since or until:
                raise
            # A malformed date in the new question does not block a reading.
            lo = hi = None
        dated = bool(lo or hi)
        with self._snapshot(user_id, generation):
            hits = self._hits(user_id, query, focus, narrow)
            counts = {
                (r["kind"], r["item_id"]): r["use_count"]
                for r in self.db.execute("SELECT * FROM memory_usage WHERE user_id=?", (user_id,))
            }
            catalog = list(self._catalog(user_id, exclude_id, automatic))

        # The automatic system is a ranking hint. An explicit recall filter
        # constrains *every* route, including the fallback.
        pool = []
        candidates = []
        matching = _topic_matches(catalog, focus)
        for item in catalog:
            kind = item["kind"]
            if kinds is not None and kind not in kinds:
                continue
            key = (kind, item["item_id"])
            same_topic = key in matching
            if topic and not same_topic:
                continue
            # System and date alone cannot justify injecting a different
            # subject. A precise FTS phrase can still locate an answer.
            if narrow and not same_topic and (key not in hits or kind == "episode"):
                # Retain the existing fallback for unclassified legacy questions
                # on a broad request only when no topic evidence is available.
                if not (
                    automatic
                    and focus.broad
                    and not matching
                    and kind == "reading"
                    and not labels(item["question"], item["question_type"])
                ):
                    continue
            same_system = bool(systems.intersection(item["systems"]))
            if systems and not automatic and not same_system:
                continue
            in_period = dated and _in_range(item, lo, hi)
            if dated and not in_period and (not automatic or since or until):
                continue
            same_type = bool(question_type and question_type == item["question_type"])
            match = same_system or same_type
            item.setdefault("use_count", counts.get(key, 0))
            routes = []
            if (
                same_topic
                or match
                or any(
                    isinstance(tag, str) and tag and tag in query for tag in item.get("topics", ())
                )
            ):
                routes.append("structured")
            if in_period:
                routes.append("time")
            if key in hits:
                routes.append("fts")
            item["routes"] = routes
            if routes:
                candidates.append((item, hits.get(key, 0), match))
            elif automatic and kind == "reading":
                pool.append(item)

        if not candidates and automatic:
            return [{**item, "routes": ["fallback"]} for item in pool[:3]]
        # SQLite returns negative BM25 values. Divide by the strongest eligible
        # hit, treating no-match as the zero baseline and tied top hits equally.
        best = max((rel for _, rel, _ in candidates), default=0)
        ranked = []
        for item, rel, match in candidates:
            item["score"] = _score(item, now, rel / best if best else 0, match)
            # An explicit date must still retrieve a record from years ago.
            if not automatic or "time" in item["routes"] or item["score"] >= MIN_SCORE:
                ranked.append(item)
        # For a single concrete subject prefer the requested system if it
        # survived the cut. Cross-system matches still work when it did not.
        if automatic and systems and not dated and not focus.broad and len(focus.terms) == 1:
            if any(r["kind"] != "fact" and systems.intersection(r["systems"]) for r in ranked):
                ranked = [
                    r for r in ranked if r["kind"] == "fact" or systems.intersection(r["systems"])
                ]
        return _top(ranked)
