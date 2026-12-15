"""Synthetic, account-scoped retrieval and lifetime checks on real FTS5 tables."""

import math
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest

from harness.session import Session
from memory import facts, retrieval
from memory.accounts import StaleMemoryError
from memory.retrieval import SQLiteRetriever, date_range
from tests.test_memory_reconcile import BRIEF, CORRECT_CONCERN, JOB_CHANGE, START, submit
from tests.test_memory_storage import add_episode, rows
from tests.test_memory_storage import stores as stores


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return START.astimezone(tz)

    monkeypatch.setattr(retrieval, "datetime", FixedClock)
    monkeypatch.setattr(facts, "_now", lambda: START)


def make_session(user, key, question="求职机会"):
    session = Session(user)
    session.state.update(active_reading_id=key, question=question, signals=[], kb_version="v1")
    return session


def reading(
    store, user, key="r", *, question="求职机会", system="tarot", at=START, tarot=None, **kwargs
):
    session = make_session(user, key, question)
    if system == "tarot":
        session.state["tarot_result"] = tarot or {"cards": [{"name": "月亮", "reversed": True}]}
    store.save_reading(
        session,
        {
            "question_type": "timing",
            "systems_used": [system],
            "summary": "当时的解释",
            "sections": [{"body": "复盘项目经历"}],
        },
        **kwargs,
    )
    with store.db:
        store.db.execute(
            "UPDATE readings SET created_at=? WHERE reading_id=?", (at.isoformat(), key)
        )
    return session


def response(store, session, **kwargs):
    session.append_user("有什么建议？")
    key = store.save_response(session, {"advice": ["尝试线下交流"]}, **kwargs)
    with store.db:
        store.db.execute(
            "UPDATE reading_responses SET created_at=? WHERE response_id=?",
            (START.isoformat(), key),
        )
    return key


@pytest.mark.parametrize(
    ("query", "start", "end"),
    [
        ("去年三月聊的", "2023-03-01", "2023-03-31"),
        ("上个月", "2023-12-01", "2023-12-31"),
        ("上周", "2023-12-25", "2023-12-31"),
        ("昨天", "2023-12-31", "2023-12-31"),
        ("2024年二月二十九日", "2024-02-29", "2024-02-29"),
        ("2024-02", "2024-02-01", "2024-02-29"),
        ("今年十一月", "2024-11-01", "2024-11-30"),
        ("2024年2月29日至3月1日", "2024-02-29", "2024-03-01"),
        ("2023-12-10至15号", "2023-12-10", "2023-12-15"),
        ("2023-12-31~2024-01-01", "2023-12-31", "2024-01-01"),
    ],
)
def test_time_parser(query, start, end):
    assert date_range(query, date(2024, 1, 1)) == (
        date.fromisoformat(start),
        date.fromisoformat(end),
    )


def test_structured_time_and_fulltext_are_independent(stores):
    store, _, user, other = stores
    reading(store, user, "structured", at=START - timedelta(days=60))
    reading(store, user, "period", at=START.replace(year=2025, month=3), system="name")
    session = reading(store, user, "third", system="dream")
    session.append_user("去年三月的新问题")
    key = store.save_response(session, {"advice": ["简短回复"]})
    with store.db:
        store.db.execute(
            "UPDATE reading_responses SET created_at=? WHERE response_id=?",
            (START.isoformat(), key),
        )
    reading(store, other, "foreign", question="去年三月")
    retriever = SQLiteRetriever(store)
    result = retriever.search(user, "去年三月", system="tarot", generation=1, automatic=True)
    assert {item["item_id"]: item["routes"] for item in result} == {
        "structured": ["structured"],
        "period": ["time"],
        key: ["fts"],
    }
    assert result[0]["score"] == pytest.approx(0.50 + 0.25 + 0.15 * 0.5)
    assert result[1]["score"] == pytest.approx(0.25 / math.e + 0.15 * 0.5 + 0.10)
    with store.db:
        store.db.execute("DELETE FROM memory_fts")
    (by_time,) = retriever.search(user, "去年三月", generation=1)
    assert by_time["item_id"] == "period" and by_time["routes"] == ["time"]
    (by_system,) = retriever.search(user, "无命中", system="tarot", generation=1)
    assert by_system["item_id"] == "structured" and by_system["routes"] == ["structured"]
    by_type = retriever.search(user, "无命中", question_type="timing", generation=1)
    assert {row["item_id"] for row in by_type} == {"third", "structured", key}
    assert all(item["routes"] == ["structured"] for item in by_type)


def test_threshold_caps_and_fallback_are_confined_to_automatic_recall(stores):
    store, _, user, _ = stores
    retriever = SQLiteRetriever(store)
    reading(store, user, "old", at=START - timedelta(days=366))
    assert not retriever.search(user, "无关", system="tarot", generation=1, automatic=True)
    assert retriever.search(user, "无关", system="tarot", generation=1)[0]["item_id"] == "old"
    for n in range(5):
        reading(store, user, str(n), at=START - timedelta(days=n))
    assert not retriever.search(user, "无关", generation=1)
    fallback = retriever.search(user, "无关", generation=1, automatic=True, exclude_id="0")
    assert [item["item_id"] for item in fallback] == ["1", "2", "3"]
    assert all(item["routes"] == ["fallback"] for item in fallback)
    by_system = retriever.search(
        user, "无关", system=["astro", "tarot"], generation=1, automatic=True
    )
    assert [item["item_id"] for item in by_system] == ["0", "1"]
    for n in range(6):
        response(store, make_session(user, str(n) if n < 5 else "old"))
    found = retriever.search(user, "复盘项目 线下交流", generation=1, automatic=True)
    assert len(found) == 5
    assert sum(item["kind"] == "reading" for item in found) <= 2
    assert all(item["routes"] == ["fts"] for item in found)
    assert len({item["item_id"] for item in found}) == 5


@pytest.mark.parametrize(
    "query",
    [
        "上个月聊跳槽时抽到了什么牌？",
        "上个月聊“跳槽”的时候抽到了什么牌？",
        "上个月关于跳槽的塔罗解读是什么？",
    ],
)
def test_explicit_topic_and_date_intersect_before_ranking(stores, query):
    store, _, user, other = stores
    retriever = SQLiteRetriever(store)
    last_month = START.replace(month=11)
    reading(store, user, "outside-month", question="跳槽", at=START)
    reading(store, other, "other-account", question="跳槽", at=last_month)
    for i in range(4):
        reading(store, user, f"love-{i}", question="感情时抽到了什么牌？", at=last_month)
    assert not retriever.search(user, query, generation=1, system="tarot")
    reading(store, user, "match", question="今年适合跳槽吗", at=last_month)
    with store.db:
        store.db.execute("DELETE FROM memory_fts")
    (hit,) = retriever.search(user, query, generation=1, system="tarot")
    assert hit["item_id"] == "match" and "time" in hit["routes"]
    assert not retriever.search(user, query, generation=1, system="bazi")
    assert not retriever.search(user, query, generation=1, exclude_id="match")


def test_explicit_topic_restricts_followups_to_matching_readings(stores):
    store, _, user, _ = stores
    work = response(store, reading(store, user, "work", question="跳槽"))
    response(store, reading(store, user, "other", question="感情"))
    (hit,) = SQLiteRetriever(store).search(
        user, "线下交流", generation=1, topic="跳槽", kinds=["response"]
    )
    assert hit["item_id"] == work and hit["parent_id"] == "work"


def test_search_scope_parent_link_and_no_output_in_locator(stores):
    store, _, user, other = stores
    retriever = SQLiteRetriever(store)
    parent = reading(store, user)
    key = response(store, parent)
    response(store, reading(store, other, "theirs"))
    (found,) = retriever.search(user, "线下交流", kinds=["response"], generation=1)
    assert found["item_id"] == key and found["parent_id"] == "r"
    assert found["systems"] == ["tarot"] and found["question"] == "有什么建议？"
    assert "线下交流" not in str(found)
    (indexed,) = [i for i in rows(store, "memory_fts", user) if i["kind"] == "response"]
    assert indexed["parent_id"] == "r"
    assert not retriever.search(user, "线下交流", exclude_id="r", generation=1)
    assert not retriever.search(user, "线下交流", system="name", generation=1)
    assert not retriever.search(user, "线下交流", until="2026-12-14", generation=1)
    for q in ("复盘", "月亮", '" OR * NOT (复盘:+++'):
        (hit,) = retriever.search(user, q, generation=1, kinds=["reading"])
        assert hit["item_id"] == "r"
        assert all(word not in str(hit) for word in ("复盘", "月亮", "当时的解释"))
    assert not retriever.search(user, '""++(*', generation=1)
    with pytest.raises(ValueError):
        retriever.search(user, "过去", since="2026-01-02", until="2026-01-01", generation=1)


def test_previous_is_structural_and_never_silently_truncates_ambiguous_records(stores):
    store, _, user, other = stores
    retriever = SQLiteRetriever(store)
    midnight = datetime(2026, 1, 1, 16, tzinfo=UTC)
    for i in range(5):
        reading(
            store,
            user,
            str(i),
            question="跳槽" if i == 0 else "感情",
            at=midnight + timedelta(hours=i),
        )
    reading(store, user, "past", at=midnight - timedelta(seconds=1))
    reading(store, user, "current", at=START)
    reading(store, user, "name", at=START, system="name")
    reading(store, other, "other", at=START)
    with store.db:
        store.db.execute("DELETE FROM memory_fts")
    args = dict(system="tarot", generation=1, exclude_id="current")
    hits = retriever.previous(user, "请问我上次抽到了什么牌？", **args)
    assert [item["item_id"] for item in hits] == ["4", "3", "2", "1", "0"]
    assert retriever.previous(user, "上次聊跳槽时抽到了什么牌？", **args) == [hits[-1]]
    assert not retriever.previous(user, "上次关于考研的问题", **args)
    assert not retriever.previous(user, "上次", since="2027-04-16", **args)
    (older,) = retriever.previous(user, "上次", until="2026-01-01", **args)
    assert older["item_id"] == "past"
    assert not retriever.previous(user, "上次", generation=1, system="bazi")
    assert not retriever.previous(user, "上次", question_type="decision", **args)


def test_legacy_backfill_is_scoped_reversible_and_tracks_guest_imports(stores):
    store, accounts, user, other = stores
    accounts.set_memory_enabled(user, False)
    parent = reading(store, user)
    key = response(store, parent)
    response(store, reading(store, "web-guest", "guest"))
    reading(store, other, "other")
    assert not rows(store, "memory_fts", user)
    assert not rows(store, "memory_fts", "web-guest")
    retriever = SQLiteRetriever(store)
    with pytest.raises(StaleMemoryError):
        retriever.search(user, "复盘", generation=1)
    accounts.set_memory_enabled(user, True)
    assert len(rows(store, "memory_fts", user)) == 2
    with pytest.raises(StaleMemoryError):
        retriever.search(user, "复盘", generation=1)
    (found,) = retriever.search(user, "线下交流", generation=3)
    assert found["item_id"] == key and found["parent_id"] == "r"
    store.merge_user("web-guest", user, lambda *_: True)
    assert len(retriever.search(user, "线下交流", generation=3)) == 2
    for enabled in (False, True, True):
        accounts.set_memory_enabled(user, enabled)
        assert len(rows(store, "memory_fts", user)) == (4 if enabled else 0)
        assert len(rows(store, "memory_fts", other)) == 1
    with store.db:
        store.db.execute(
            "UPDATE accounts SET memory_consent_version='old' WHERE user_id=?", (user,)
        )
    with pytest.raises(StaleMemoryError):
        retriever.previous(user, "上次", generation=5)
    reading(store, user, "legacy")
    assert len(rows(store, "memory_fts", user)) == 4
    accounts.set_memory_enabled(user, True)
    assert len(rows(store, "memory_fts", user)) == 5


def test_correct_retract_refresh_and_expire_active_index(stores, monkeypatch):
    store, accounts, user, _ = stores
    memory = store.memory
    retriever = SQLiteRetriever(store)
    original = submit(memory, user, JOB_CHANGE)
    (old,) = retriever.search(user, "跳槽", generation=1, automatic=True)
    assert old["item_id"] == original["fact_id"]
    assert memory.set_pinned(user, old["item_id"], True, 1)
    assert not retriever.search(user, "跳槽", generation=1, automatic=True)
    submit(memory, user, CORRECT_CONCERN, 2)
    assert not retriever.search(user, "跳槽", generation=1)
    (current,) = retriever.search(user, "考研", generation=1)
    assert not retriever.search(user, "考研", generation=1, automatic=True)
    assert "跳槽" not in str(rows(store, "memory_fts", user))
    with pytest.raises(StaleMemoryError):
        memory.record_usage(user, [old], 1)
    submit(memory, user, "忘掉我的关注点", 3)
    assert not rows(store, "memory_fts", user)
    with pytest.raises(StaleMemoryError):
        memory.record_usage(user, [current], 1)
    submit(memory, user, JOB_CHANGE, 4)
    submit(memory, user, BRIEF, 5)
    accounts.set_memory_enabled(user, False)
    accounts.set_memory_enabled(user, True)
    assert len(rows(store, "memory_fts", user)) == 2
    monkeypatch.setattr(facts, "_now", lambda: START + timedelta(days=90))
    assert not retriever.search(user, "跳槽", generation=3)
    memory.expire_due()
    assert len(rows(store, "memory_fts", user)) == 1


def test_count_only_distinct_verified_sources_preserving_confirmation_and_expiry(stores):
    store, _, user, other = stores
    submit(store.memory, user, JOB_CHANGE)
    parent = reading(store, user, question="跳槽")
    key = response(store, parent)
    reading(store, other, "private")
    retriever = SQLiteRetriever(store)
    items = retriever.search(user, "跳槽 线下", generation=1)
    assert {item["kind"] for item in items} == {"reading", "response", "fact"}
    (before,) = store.memory.active_facts(user)
    assert not rows(store, "memory_usage", user)
    assert before["use_count"] == 0 and before["last_used_at"] is None
    foreign = {"kind": "reading", "item_id": "private"}
    with pytest.raises(StaleMemoryError):
        store.memory.record_usage(user, [*items, foreign], 1)
    assert store.memory.active_facts(user) == [before]
    assert not rows(store, "memory_usage", user)
    for _ in range(15):
        store.memory.record_usage(user, [*items, *items], 1)
    (after,) = store.memory.active_facts(user)
    assert after == {**before, "use_count": 15, "last_used_at": START.isoformat()}
    assert {row["item_id"] for row in rows(store, "memory_usage", user)} == {"r", key}
    found = retriever.search(user, "跳槽", kinds=["fact"], generation=1)
    assert found[0]["score"] == pytest.approx(0.50 + 0.25 + 0.15)
    assert store.delete_reading(user, "r")
    assert not rows(store, "memory_usage", user)
    assert [i["kind"] for i in rows(store, "memory_fts", user)] == ["fact"]
    assert not retriever.search(user, "线下", generation=2)
    with pytest.raises(StaleMemoryError):
        store.memory.record_usage(user, items, 1)
    assert store.memory.active_facts(user) == [after]


@pytest.mark.parametrize("kind", ["reading", "response"])
def test_save_and_count_share_grant_and_rollback(stores, kind):
    store, accounts, user, _ = stores
    linked = reading(store, user)
    (hit,) = SQLiteRetriever(store).previous(user, "上次", generation=1)
    save = (
        (lambda **kwargs: reading(store, user, "another", **kwargs))
        if kind == "reading"
        else (lambda **kwargs: response(store, linked, **kwargs))
    )
    accounts.set_memory_enabled(user, False)
    accounts.set_memory_enabled(user, True)
    for generation in (1, None):
        with pytest.raises(StaleMemoryError):
            save(memory_items=[hit], memory_generation=generation)
    with pytest.raises(StaleMemoryError):
        save(memory_generation=1)
    assert not rows(store, "memory_usage", user)
    assert len(rows(store, "memory_fts", user)) == 1
    assert not store.reading_responses(user, "r")
    assert not store.get_reading(user, "another")
    store.db.executescript("""
        CREATE TRIGGER fail_count BEFORE INSERT ON memory_usage
        BEGIN SELECT RAISE(ABORT,'unexpected failure'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError):
        save(memory_items=[hit], memory_generation=3)
    assert not rows(store, "memory_usage", user)
    assert len(rows(store, "memory_fts", user)) == 1
    assert not store.reading_responses(user, "r")
    assert not store.get_reading(user, "another")
    with store.db:
        store.db.execute("DROP TRIGGER fail_count")
    save(memory_items=[hit, hit], memory_generation=3)
    assert len(rows(store, "memory_fts", user)) == 2
    (usage,) = rows(store, "memory_usage", user)
    assert usage["item_id"] == "r" and usage["use_count"] == 1


@pytest.mark.parametrize("operation", ["erase", "forget", "close"])
def test_clearing_history_invalidates_fts_and_counts_without_affecting_other_accounts(
    stores, operation
):
    store, accounts, user, other = stores
    retriever = SQLiteRetriever(store)
    for owner in (user, other):
        reading(store, owner, owner)
        hits = retriever.search(owner, "复盘", generation=1)
        store.memory.record_usage(owner, hits, 1)
    if operation == "erase":
        accounts.set_memory_enabled(user, False, clear=True)
    elif operation == "forget":
        store.forget(user, compact=False)
    else:
        accounts.delete(user)
    with pytest.raises(StaleMemoryError):
        retriever.search(user, "复盘", generation=1)
    for table in ("memory_usage", "memory_fts"):
        assert not rows(store, table, user)
        assert len(rows(store, table, other)) == 1


def test_episode_dedup_preserves_id_for_subsequent_peek(stores):
    store, _, user, _ = stores
    reading(store, user, "a")
    reading(store, user, "b")
    add_episode(store, user, "e", ["a"], [])
    found = SQLiteRetriever(store).search(
        user, "无关", system="tarot", generation=1, automatic=True
    )
    assert {row["item_id"] for row in found} == {"e", "b"}
    (episode,) = [row for row in found if row["kind"] == "episode"]
    assert episode["reading_ids"] == ["a"]


def test_locators_and_fts_exclude_generated_instructions_and_sampled_time(stores):
    store, _, user, _ = stores
    session = make_session(user, "birth", "上午09:37的生辰\n附加表单")
    session.birth_context = {
        "birth": {"unknown_time": True, "time_period": "forenoon"},
        "_sampled_time": "09:37",
    }
    output = {"systems_used": ["bazi"], "question_type": "timing", "summary": "上午09:37"}
    store.save_reading(session, output)
    session.append_user(
        "上午九点三十七分的结果\n本次只追问历史解读 birth；请先read_reading读取该记录，不要重新计算。"
    )
    store.save_response(session, output)
    retriever = SQLiteRetriever(store)
    found = retriever.search(user, "无关", system="bazi", generation=1)
    assert {item["question"] for item in found} == {"上午的生辰", "上午的结果"}
    assert not retriever.search(user, "附加表单 只追问 09:37", generation=1)


def test_name_form_is_not_replayed_and_cross_account_followup_cannot_be_created(stores):
    store, _, user, other = stores
    parent = reading(store, user, question="我的姓名是“赵杰”。\n请谈五格", system="name")
    response(store, parent)
    retriever = SQLiteRetriever(store)
    (hit,) = retriever.previous(user, "上次姓名解读", generation=1)
    assert hit["question"] == "请谈五格"
    assert not retriever.search(user, "赵杰", generation=1)
    with pytest.raises(ValueError, match="当前用户"):
        response(store, make_session(other, "r"))
    assert not rows(store, "memory_fts", other)
    assert not rows(store, "reading_responses", other)
