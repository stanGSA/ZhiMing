"""Query-time aliases and structured topics against actual SQLite/FTS5."""

from datetime import timedelta

import pytest

from memory.accounts import StaleMemoryError
from memory.retrieval import SQLiteRetriever, explicit_topic
from memory.topics import TopicQuery, labels
from tests.test_memory_consolidate import enqueue
from tests.test_memory_reconcile import CORRECT_CONCERN, JOB_CHANGE, START, submit
from tests.test_memory_retrieval import clock as clock
from tests.test_memory_retrieval import make_session, reading, response
from tests.test_memory_storage import add_episode, rows
from tests.test_memory_storage import stores as stores


@pytest.mark.parametrize(
    ("phrase", "alias", "other"),
    [
        ("换工作", "跳槽", "找工作"),
        ("跳槽", "换工作", "换岗"),
        ("考研", "研究生考试", "公务员考试"),
        ("涨薪", "加薪", "升职"),
        ("搬迁", "搬家", "买房"),
        ("结婚", "成婚", "离婚"),
        ("攒钱", "存钱", "理财"),
    ],
)
def test_aliases_are_bidirectional_without_sibling_expansion(phrase, alias, other):
    for word, equivalent in [(phrase, alias), (alias, phrase)]:
        focus = TopicQuery(word)
        assert focus.matches(equivalent) and equivalent in focus.phrases
        assert not focus.matches(other) and other not in focus.phrases
        assert labels(word) == labels(other)
        assert not focus.broad


@pytest.mark.parametrize(
    ("topic", "examples"),
    [
        ("学业", ["考研", "留学"]),
        ("事业", ["晋升", "准备面试"]),
        ("感情", ["已婚", "复合"]),
        ("财务", ["投资", "收入"]),
        ("住房", ["定居", "租房"]),
    ],
)
def test_broad_topics_work_with_empty_fts_and_no_system(stores, topic, examples):
    store, _, user, other = stores
    for example in examples:
        reading(store, user, example, question=example)
    reading(store, user, "unrelated", question="无关")
    reading(store, other, "other", question=examples[0])
    with store.db:
        store.db.execute("DELETE FROM memory_fts")
    r = SQLiteRetriever(store)
    results = r.search(user, f"想看看{topic}", generation=1, automatic=True)
    assert {i["item_id"] for i in results} == set(examples)
    assert all(i["routes"] == ["structured"] for i in results)
    assert {i["item_id"] for i in r.previous(user, f"上次聊{topic}时", generation=1)} == set(
        examples
    )


def test_no_answer_or_form_derived_structured_topics_and_legacy_types(stores):
    store, _, user, _ = stores
    for key, kind in (("general", "timing"), ("typed", "career")):
        s = make_session(user, key, "发展方向\n姓名：跳槽")
        store.save_reading(s, dict(question_type=kind, systems_used=["tarot"], summary="考虑跳槽"))
    r = SQLiteRetriever(store)
    with store.db:
        store.db.execute("DELETE FROM memory_fts")
    assert not r.previous(user, "上次聊换工作时", generation=1)
    assert not r.search(user, "换工作", generation=1)
    (hit,) = r.search(user, "事业", generation=1)
    assert hit["item_id"] == "typed" and hit["routes"] == ["structured"]
    assert labels("一般问题", "decision") == set()


def test_answer_synonym_fts_only_and_no_partial_bigram_leak(stores):
    store, _, user, _ = stores
    s = reading(store, user, "yes", question="未来")
    s.append_user("还有什么建议？")
    answer = store.save_response(s, {"advice": ["可以跳槽"]})
    response(store, reading(store, user, "no", question="找工作"))
    assert "换工" not in str(rows(store, "memory_fts", user))
    r = SQLiteRetriever(store)
    for q in ("换工作", "换工作 " * 200, '") OR NOT * ("换工作'):
        hits = r.search(user, q, generation=1, kinds=["response"])
        assert [(i["item_id"], i["routes"]) for i in hits] == [(answer, ["fts"])]
        assert hits[0]["parent_id"] == "yes" and "跳槽" not in str(hits[0])
    assert not r.previous(user, "上次聊换工作时", generation=1)
    assert not r.search(user, "换工作", generation=1, exclude_id="yes")
    assert not rows(store, "memory_usage", user)


@pytest.mark.parametrize("topic", ["上海换工作", "上海跳槽"])
def test_explicit_qualifiers_system_and_period_survive_rewrite(stores, topic):
    store, _, user, other = stores
    prior = START - timedelta(days=21)
    for rid, question, system, at in [
        ("correct", "上海跳槽", "tarot", prior),
        ("city", "北京换工作", "tarot", prior),
        ("different", "上海晋升", "tarot", prior),
        ("now", "上海换工作", "tarot", START),
        ("name", "上海换工作", "name", prior),
    ]:
        reading(store, user, rid, question=question, system=system, at=at)
    reading(store, other, "foreign", question=topic, at=prior)
    r = SQLiteRetriever(store)
    args = dict(generation=1, system="tarot")
    for fn in (r.search, r.previous):
        (item,) = fn(user, f"上个月聊{topic}时抽到了什么牌？", **args)
        assert item["item_id"] == "correct"
        assert not fn(user, "上个月", topic=topic, exclude_id="correct", **args)
    (item,) = r.search(user, "上个月 上海晋升", topic=topic, **args)
    assert item["item_id"] == "correct" and "time" in item["routes"]


def test_auto_prefers_matching_system_without_losing_cross_system_recall(stores):
    store, _, user, _ = stores
    reading(store, user, "old", question="跳槽", at=START - timedelta(days=10))
    reading(store, user, "fresh", question="换工作", system="bazi")
    reading(store, user, "newer", question="找工作")
    r = SQLiteRetriever(store)
    args = dict(generation=1, automatic=True, system="tarot")
    (hit,) = r.search(user, "最近想换工作", **args)
    assert hit["item_id"] == "old" and hit["routes"] == ["structured", "fts"]
    (other,) = r.search(user, "换工作", exclude_id="old", **args)
    assert other["item_id"] == "fresh"
    assert not r.search(user, "准备升职", **args)


def test_no_stale_topics_after_regrant_account_change_or_delete(stores):
    store, accounts, user, other = stores
    accounts.set_memory_enabled(user, False)
    reading(store, user, "prior", question="跳槽")
    reading(store, other, "foreign", question="跳槽")
    r = SQLiteRetriever(store)
    with pytest.raises(StaleMemoryError):
        r.search(user, "换工作", generation=2)
    accounts.set_memory_enabled(user, True)
    with pytest.raises(StaleMemoryError):
        r.previous(user, "上次聊换工作时", generation=1)
    (item,) = r.search(user, "换工作", generation=3)
    assert item["item_id"] == "prior" and item["routes"] == ["structured", "fts"]
    assert store.delete_reading(user, "prior")
    with pytest.raises(StaleMemoryError):
        r.search(user, "换工作", generation=3)
    assert not r.search(user, "事业", generation=4)
    assert not r.search(user, "换工作", generation=4)
    assert r.search(other, "换工作", generation=1)[0]["item_id"] == "foreign"


def test_fact_key_and_pinned_concern_correction_stay_independent(stores):
    store, _, user, _ = stores
    r = SQLiteRetriever(store)
    saved = submit(store.memory, user, "记住我计划搬到上海")
    focus = submit(store.memory, user, JOB_CHANGE, 2)
    assert store.memory.set_pinned(user, focus["fact_id"], True, 1)
    (hit,) = r.search(user, "想了解住房", generation=1, automatic=True)
    assert hit["item_id"] == saved["fact_id"] and hit["routes"] == ["structured"]
    assert not r.search(user, "换工作", generation=1, automatic=True)
    (hit,) = r.search(user, "换工作", generation=1)
    assert hit["value"] == "跳槽"
    submit(store.memory, user, CORRECT_CONCERN, 3)
    assert not r.search(user, "换工作", generation=1)
    (current,) = r.search(user, "研究生考试", generation=1)
    assert current["value"] == "考研"
    assert not r.search(user, "学业", generation=1, automatic=True)


def test_episode_labels_and_old_locators_follow_only_visible_sources(stores):
    store, _, user, _ = stores
    s = make_session(user, "career", "跳槽\n姓名：考研")
    store.save_reading(
        s, dict(question_type="timing", systems_used=["tarot"], summary="买房"), memory_generation=1
    )
    assert not enqueue(store, s)
    (ep,) = store.memory_data(user)["episodes"]
    assert set(ep["topics"]) == {"timing", "tarot", "career"}
    reading(store, user, "other", question="考研")
    add_episode(store, user, "mixed", ["career", "other"], [])
    with store.db:
        store.db.execute("DELETE FROM memory_fts")
        store.db.execute("UPDATE episodes SET topics='[]'")
    r = SQLiteRetriever(store)
    (only,) = r.search(user, "关于换工作的解读", generation=1)
    assert only["kind"] == "episode" and only["reading_ids"] == ["career"]
    assert not r.search(user, "事业", exclude_id="career", generation=1)
    assert not r.search(user, "住房", generation=1)


@pytest.mark.parametrize(
    "query",
    ["上个月的上海换工作记录", "上个月上海换工作时抽的牌", "上个月关于上海换工作的塔罗解读"],
)
def test_short_dated_query_keeps_qualifiers_on_both_paths(stores, query):
    store, _, uid, _ = stores
    then = START - timedelta(days=20)
    reading(store, uid, "target", question="上海跳槽", at=then)
    reading(store, uid, "decoy", question="北京换工作", at=then)
    r = SQLiteRetriever(store)
    for lookup in (r.previous, r.search):
        (item,) = lookup(uid, query, generation=1)
        assert item["item_id"] == "target"


def test_same_day_alias_tie_excludes_current(stores):
    store, _, uid, _ = stores
    for i, text in enumerate(["换工作", "跳槽", "换份工作", "换岗"]):
        reading(store, uid, str(i), question=text)
    found = SQLiteRetriever(store).previous(uid, "上次聊跳槽时", generation=1, exclude_id="0")
    assert {r["item_id"] for r in found} == {"1", "2"}


def test_subject_switch_in_followup_uses_own_question(stores):
    store, _, uid, _ = stores
    parent = reading(store, uid, "old", question="跳槽")
    general = response(store, parent)
    parent.append_user("准备考研")
    changed = store.save_response(parent, {"advice": ["先复习"]})
    r = SQLiteRetriever(store)
    args = dict(generation=1, kinds=["response"])
    (inherited,) = r.search(uid, "关于换工作的记录", **args)
    assert inherited["item_id"] == general
    (own,) = r.search(uid, "学业", **args)
    assert own["item_id"] == changed and own["parent_id"] == "old"


def test_extra_words_do_not_let_partial_terms_or_system_dominate(stores):
    store, _, uid, _ = stores
    reading(store, uid, "target", question="跳槽")
    reading(store, uid, "sibling", question="最近找工作")
    reading(store, uid, "other", question="最近想升职")
    r = SQLiteRetriever(store)
    for query in ("最近想换工作", "塔罗 换工作", "换工作 跳槽"):
        (found,) = r.search(uid, query, system="tarot", generation=1)
        assert found["item_id"] == "target"


@pytest.mark.parametrize(
    "query",
    [
        "上次聊北京换工作时抽到了什么牌？",
        "上次聊北京换工作，抽到了什么牌？",
        "上次聊北京换工作, 抽到了什么牌？",
        "上次聊北京换工作的牌面是什么？",
        "上次北京换工作的塔罗牌面是什么？",
        "上次关于北京换工作的结果呢？",
        "上次聊北京换工作抽到了什么牌？",
        "上个月北京换工作，抽到了什么牌？",
        "上次聊北京换工作那次抽到了什么牌？",
        "北京换工作",
    ],
)
def test_city_scope_survives_different_question_endings(stores, query):
    store, _, uid, _ = stores
    prior = START - timedelta(days=20)
    reading(store, uid, "other", question="上海跳槽合适吗", at=prior)
    reading(store, uid, "sibling", question="北京升职机会", at=prior)
    r = SQLiteRetriever(store)
    for find in (r.previous, r.search):
        assert not find(uid, query, system="tarot", generation=1)
        (item,) = find(uid, query.replace("北京", "上海"), system="tarot", generation=1)
        assert item["item_id"] == "other"


def test_city_scope_resists_auto_fts_and_inherited_followup(stores):
    store, _, uid, _ = stores
    wrong = reading(store, uid, "other", question="上海跳槽合适吗")
    response(store, wrong)
    add_episode(store, uid, "episode", ["other"], [])
    r = SQLiteRetriever(store)
    assert not r.search(uid, "我想在北京换工作", system="tarot", generation=1, automatic=True)
    assert not r.search(uid, "上次聊北京换工作，给了什么建议？", generation=1)
    reading(store, uid, "target", question="北京跳槽")
    (item,) = r.search(uid, "我想在北京换工作", system="tarot", generation=1, automatic=True)
    assert item["item_id"] == "target"


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("我准备考研", "考研"),
        ("我准备考公", "考公"),
        ("我准备考博", "考博"),
        ("我准备考公务员", "考公"),
        ("备考研究生考试", "考研"),
        ("备考公务员考试", "考公"),
        ("备考高考", "高考"),
        ("正在备考", "备考"),
        ("我打算考研", "考研"),
        ("准备考试", "考试"),
        ("考研考试", "考研"),
        ("正在备考公务员考试", "考公"),
    ],
)
def test_exam_terms_prefer_concrete_subject(text, term):
    assert {t.words[0] for t in TopicQuery(text).terms} == {term}


@pytest.mark.parametrize("clear_fts", [False, True])
def test_exam_terms_search_and_previous_with_overlaps(stores, clear_fts):
    store, _, uid, _ = stores
    for rid in ("考研", "考公", "考博"):
        reading(store, uid, rid, question="我准备" + rid)
    if clear_fts:
        with store.db:
            store.db.execute("DELETE FROM memory_fts")
    r = SQLiteRetriever(store)
    for term, rid in [
        ("考研", "考研"),
        ("考公", "考公"),
        ("研究生考试", "考研"),
        ("考博", "考博"),
        ("公务员考试", "考公"),
    ]:
        for find in (r.previous, r.search):
            (hit,) = find(uid, f"上次聊{term}时抽到了什么牌？", generation=1)
            assert hit["item_id"] == rid
    assert {row["item_id"] for row in r.previous(uid, "上次聊学业时", generation=1)} == {
        "考研",
        "考公",
        "考博",
    }
    assert TopicQuery("上次聊准备考研时", "准备考研").matches("我准备考研究生")
    assert not TopicQuery("上次聊准备考研时", "准备考研").matches("我准备考公")


@pytest.mark.parametrize("clear_fts", [False, True])
def test_exam_terms_auto_never_cross_inject(stores, clear_fts):
    store, _, uid, _ = stores
    reading(store, uid, "yes", question="考研如何复习")
    reading(store, uid, "no", question="我准备考公")
    submit(store.memory, uid, "请记住我准备考公")
    if clear_fts:
        with store.db:
            store.db.execute("DELETE FROM memory_fts")
    r = SQLiteRetriever(store)
    for query in ("我准备考研", "我打算考研", "我在备考研究生考试"):
        (hit,) = r.search(uid, query, system="tarot", generation=1, automatic=True)
        assert hit["item_id"] == "yes"
    assert not r.search(uid, "我准备考博", system="tarot", generation=1, automatic=True)


@pytest.mark.parametrize(
    "query",
    ["查找我的追问记录，第一张牌具体什么意思？", "请问上次抽到了什么牌？", "上次聊的塔罗记录"],
)
def test_generic_query_endings_are_not_subjects(query):
    assert explicit_topic(query) is None
