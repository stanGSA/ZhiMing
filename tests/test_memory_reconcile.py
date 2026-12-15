"""Reconcile explicit, synthetic user statements against temporary account databases."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from memory import facts
from memory.accounts import StaleMemoryError
from memory.claims import parse_claim
from memory.render import core_note
from memory.store import Store
from tests.test_memory_storage import add_job, rows
from tests.test_memory_storage import stores as stores

BRIEF = "请记住我喜欢简短回答"
DETAILED = "记住，以后我喜欢详细回答"
CORRECTION = "你记错了，我喜欢详细回答"
FORGET = "忘掉我的回答长度偏好"
WORK = "记住，我在找工作"
JOB_CHANGE = "记住我最近关注跳槽"
CORRECT_CONCERN = "你记错了，请记住我最近关注考研"
START = datetime(2026, 12, 15, 10, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(facts, "_now", lambda: START)


def submit(memory, user, text, n=1, *, at=None, session="s", generation=1, **kwargs):
    source = {
        "message_id": f"{session}-{n}",
        "sequence": n,
        "generation": generation,
        "text": text,
        "created_at": (at or START).isoformat(),
    }
    claim = kwargs.pop("claim", None) or parse_claim(text)
    assert claim is not None
    return memory.apply_claim(
        user, generation=generation, session_id=session, source=source, claim=claim, **kwargs
    )


def test_explicit_updates_keep_evidence_and_distinguish_a_correction(stores):
    store, accounts, user, _ = stores
    mem = store.memory
    then = START - timedelta(days=1)
    first = submit(mem, user, BRIEF, at=then)
    assert first["op"] == "ADD"
    assert "brief" not in str(first) and BRIEF not in str(first)
    (saved,) = mem.active_facts(user)
    assert saved["evidence"] == BRIEF[saved["evidence_start"] : saved["evidence_end"]]
    assert saved["source_message_id"] == "s-1" and saved["source_session"] == "s"
    assert saved["valid_from"] == then.isoformat()
    assert saved["known_at"] == START.isoformat()
    assert saved["expires_at"] is None
    assert submit(mem, user, BRIEF, at=then)["reason"] == "duplicate"
    assert submit(mem, user, DETAILED, 2)["op"] == "SUPERSEDE"
    assert submit(mem, user, BRIEF, 3)["op"] == "SUPERSEDE"
    fixed = submit(mem, user, CORRECTION, 4)
    assert fixed["op"] == "CORRECT"
    history = {r["fact_id"]: r for r in store.memory_data(user)["facts"]}
    assert history[first["fact_id"]]["valid_to"] == START.isoformat()
    (corrected,) = [r for r in history.values() if r["status"] == "corrected"]
    assert corrected["valid_to"] == corrected["valid_from"]
    assert corrected["superseded_by"] == fixed["fact_id"]
    assert [r["value"] for r in mem.active_facts(user)] == ["detailed"]
    assert accounts.memory_settings(user)["generation"] == 1
    assert [r["op"] for r in rows(store, "memory_events", user)] == [
        "ADD",
        "SUPERSEDE",
        "SUPERSEDE",
        "CORRECT",
    ]


def test_late_or_replayed_sources_cannot_override_a_newer_preference(stores):
    store, _, user, _ = stores
    mem = store.memory
    assert submit(mem, user, BRIEF, 2)["op"] == "ADD"
    assert submit(mem, user, DETAILED, 1)["reason"] == "stale_source"
    assert submit(mem, user, DETAILED, 3, session="equal")["reason"] == "stale_source"
    assert submit(mem, user, DETAILED, 4)["op"] == "SUPERSEDE"
    assert submit(mem, user, BRIEF, 2)["reason"] == "duplicate"
    assert (
        submit(mem, user, FORGET, session="old", at=START - timedelta(hours=1))["reason"]
        == "stale_source"
    )
    assert [r["value"] for r in mem.active_facts(user)] == ["detailed"]
    assert submit(mem, user, FORGET, 6)["op"] == "RETRACT"
    assert not mem.active_facts(user)
    assert submit(mem, user, BRIEF, 5)["reason"] == "stale_source"
    assert submit(mem, user, DETAILED, 7)["op"] == "ADD"
    assert submit(mem, user, FORGET, 6)["reason"] == "duplicate"
    assert [r["value"] for r in mem.active_facts(user)] == ["detailed"]
    assert rows(store, "memory_tombstones", user)[0]["value_hash"] == ""


def test_repeated_confirmation_extends_ttl_once_without_overwriting_first_evidence(
    stores, monkeypatch
):
    store, _, user, _ = stores
    mem = store.memory
    earlier = START - timedelta(days=90)
    original = submit(mem, user, WORK, at=earlier)
    assert mem.set_pinned(user, original["fact_id"], True, 1)
    assert submit(mem, user, WORK, 2)["reason"] == "confirmed"
    monkeypatch.setattr(facts, "_now", lambda: START + timedelta(days=10))
    assert submit(mem, user, WORK, 2)["reason"] == "duplicate"
    (record,) = mem.active_facts(user)
    assert record["valid_from"] == earlier.isoformat()
    assert record["confirmed_at"] == START.isoformat()
    assert record["expires_at"] == (START + timedelta(days=180)).isoformat()
    assert record["pinned"] and record["source_message_id"] == "s-1"
    monkeypatch.setattr(facts, "_now", lambda: START + timedelta(days=180))
    assert not mem.active_facts(user)
    assert not mem.set_pinned(user, original["fact_id"], True, 1)
    mem.expire_due()
    assert store.memory_data(user)["facts"][0]["status"] == "expired"
    assert [r["op"] for r in rows(store, "memory_events", user)].count("EXPIRE") == 1
    monkeypatch.setattr(facts, "_now", lambda: START + timedelta(days=210))
    mem.expire_due()
    assert not store.memory_data(user)["facts"]


def test_dated_withdrawal_cannot_remove_a_preference_from_another_day(stores):
    store, _, user, _ = stores
    mem = store.memory
    # Shanghai midnight falls between these instants on the same UTC date.
    before = START.replace(hour=15, minute=59)
    after = START.replace(hour=16, minute=1)
    submit(mem, user, BRIEF, at=before)
    today = "请忘掉我今天设置的回答长度偏好"
    yesterday = "请忘掉我昨天设置的回答长度偏好"
    assert submit(mem, user, today, 2, at=after)["reason"] == "not_found"
    assert mem.active_facts(user)[0]["value"] == "brief"
    assert submit(mem, user, yesterday, 3, at=after)["op"] == "RETRACT"
    submit(mem, user, DETAILED, 4, at=after)
    assert submit(mem, user, yesterday, 5, at=after)["op"] == "REJECT"
    assert submit(mem, user, today, 6, at=after)["op"] == "RETRACT"


def test_specific_withdrawal_blocks_an_older_different_value(stores):
    store, _, user, _ = stores
    mem = store.memory
    submit(mem, user, BRIEF, at=START - timedelta(days=1))
    assert submit(mem, user, "不要记住我喜欢简短回答", 3)["op"] == "RETRACT"
    delayed = submit(mem, user, DETAILED, 2, at=START - timedelta(hours=1))
    assert delayed["reason"] == "stale_source"
    assert not mem.active_facts(user)
    assert submit(mem, user, DETAILED, 4)["op"] == "ADD"


def test_retention_purges_only_retracted_and_corrected_versions(stores, monkeypatch):
    store, _, user, _ = stores
    mem = store.memory
    submit(mem, user, BRIEF)
    submit(mem, user, CORRECTION, 2)
    submit(mem, user, BRIEF, 3)
    submit(mem, user, FORGET, 4)
    assert {r["status"] for r in store.memory_data(user)["facts"]} == {
        "corrected",
        "superseded",
        "retracted",
    }
    monkeypatch.setattr(facts, "_now", lambda: START + timedelta(days=31))
    mem.expire_due()
    (remaining,) = store.memory_data(user)["facts"]
    assert remaining["status"] == "superseded"
    assert remaining["superseded_by"] is None
    assert submit(mem, user, BRIEF, 5, at=START - timedelta(minutes=1))["reason"] == "stale_source"


@pytest.mark.parametrize("pinned", [True, False])
def test_correct_only_concern_preserves_visibility_and_blocks_old_evidence(stores, pinned):
    store, accounts, user, _ = stores
    mem = store.memory
    old = submit(mem, user, JOB_CHANGE, at=START - timedelta(days=1))
    if pinned:
        assert mem.set_pinned(user, old["fact_id"], True, 1)
    fixed = submit(mem, user, CORRECT_CONCERN, 3)
    assert fixed["op"] == "CORRECT"
    assert submit(mem, user, CORRECT_CONCERN, 3)["reason"] == "duplicate"
    assert submit(mem, user, JOB_CHANGE, 2)["reason"] == "stale_source"
    assert submit(mem, user, JOB_CHANGE, session="other")["reason"] == "stale_source"
    history = {r["fact_id"]: r for r in store.memory_data(user)["facts"]}
    previous = history[old["fact_id"]]
    assert previous["status"] == "corrected" and not previous["pinned"]
    assert previous["valid_from"] == previous["valid_to"]
    assert previous["superseded_by"] == fixed["fact_id"]
    # A separate connection sees the committed replacement, including the pin.
    active = accounts.memory.active_facts(user)
    (current,) = active
    assert current["value"] == "考研" and current["pinned"] is pinned
    assert current["evidence"] == CORRECT_CONCERN
    assert current["expires_at"] == (START + timedelta(days=90)).isoformat()
    _, core = core_note({}, [], active)
    assert core == ((("concern.current", "考研"),) if pinned else ())
    (marker,) = rows(store, "memory_tombstones", user)
    assert marker["value_hash"] and "跳槽" not in str(marker)
    assert submit(mem, user, JOB_CHANGE, 4)["op"] == "ADD"


@pytest.mark.parametrize("second", ["记住我最近关注升职", "记住我最近关注考研"])
def test_multi_value_correction_never_guesses_among_several_targets(stores, second):
    store, _, user, _ = stores
    mem = store.memory
    old = submit(mem, user, JOB_CHANGE)
    assert mem.set_pinned(user, old["fact_id"], True, 1)
    assert submit(mem, user, second, 2)["op"] == "ADD"
    before = mem.active_facts(user)
    result = submit(mem, user, CORRECT_CONCERN, 3)
    assert result["op"] == "REJECT" and result["reason"] == "ambiguous_correction"
    assert result["fact_id"] is None and not result["count"]
    assert mem.active_facts(user) == before
    assert not rows(store, "memory_tombstones", user)
    assert rows(store, "memory_events", user)[-1]["reason"] == "ambiguous_correction"


def test_multi_value_correction_respects_confirmations_and_later_withdrawal(stores):
    store, _, user, _ = stores
    mem = store.memory
    assert submit(mem, user, CORRECT_CONCERN)["op"] == "ADD"
    assert submit(mem, user, CORRECT_CONCERN, 3)["reason"] == "confirmed"
    different = "你记错了，请记住我最近关注升职"
    assert submit(mem, user, different, 2)["reason"] == "stale_source"
    assert submit(mem, user, JOB_CHANGE, 4)["op"] == "ADD"
    assert submit(mem, user, "忘掉我关注跳槽", 6)["op"] == "RETRACT"
    # The older correction had two possible targets. Do not reinterpret it
    # against the single remaining item after a more recent withdrawal.
    assert submit(mem, user, different, 5)["reason"] == "stale_source"
    assert [r["value"] for r in mem.active_facts(user)] == ["考研"]
    assert submit(mem, user, different, 7)["op"] == "CORRECT"


def test_selected_concern_correction_replaces_only_that_version(stores):
    store, accounts, user, _ = stores
    mem = store.memory
    untouched = submit(mem, user, "记住我最近关注升职")["fact_id"]
    original = mem.active_facts(user)[0]
    target = submit(mem, user, JOB_CHANGE, 3)["fact_id"]
    assert mem.set_pinned(user, target, True, 1)
    assert submit(mem, user, CORRECT_CONCERN, 2, fact_id=target)["reason"] == "stale_source"
    corrected = submit(mem, user, CORRECT_CONCERN, 5, fact_id=target)
    assert corrected["op"] == "CORRECT" and corrected["count"] == 1
    assert submit(mem, user, CORRECT_CONCERN, 5, fact_id=target)["reason"] == "duplicate"
    assert submit(mem, user, JOB_CHANGE, 4)["reason"] == "stale_source"
    assert submit(mem, user, CORRECT_CONCERN, 6, fact_id=target)["reason"] == "not_found"
    history = {f["fact_id"]: f for f in store.memory_data(user)["facts"]}
    assert history[untouched] == original
    assert history[target]["status"] == "corrected" and not history[target]["pinned"]
    assert history[target]["superseded_by"] == corrected["fact_id"]
    active = accounts.memory.active_facts(user)
    assert {(f["value"], f["pinned"]) for f in active} == {("升职", False), ("考研", True)}
    assert core_note({}, [], active)[1] == (("concern.current", "考研"),)


def test_selected_concern_rejects_collisions_other_users_and_invalid_targets(stores):
    store, _, user, other = stores
    mem = store.memory
    target = submit(mem, user, JOB_CHANGE)["fact_id"]
    occupied = submit(mem, user, "记住我最近关注考研", 2)["fact_id"]
    style = submit(mem, user, BRIEF, 3)["fact_id"]
    foreign = submit(mem, other, JOB_CHANGE)["fact_id"]
    assert mem.set_pinned(user, target, True, 1)
    before = store.memory_data(user), store.memory_data(other)
    for n, (text, fact_id, reason) in enumerate(
        [
            (CORRECT_CONCERN, target, "value_exists"),
            (CORRECT_CONCERN, foreign, "not_found"),
            (CORRECT_CONCERN, style, "not_found"),
            (CORRECT_CONCERN, "missing", "not_found"),
            (CORRECTION, style, "not_found"),
            ("记住我最近关注升职", target, "not_found"),
        ],
        start=4,
    ):
        result = submit(mem, user, text, n, fact_id=fact_id)
        assert result["op"] == "REJECT" and result["reason"] == reason
        assert result["fact_id"] is None and not result["count"]
        assert (store.memory_data(user), store.memory_data(other)) == before
    assert not rows(store, "memory_tombstones", user)
    confirmation = submit(mem, user, CORRECT_CONCERN, 10, fact_id=occupied)
    assert confirmation["op"] == "NOOP" and confirmation["reason"] == "confirmed"
    assert submit(mem, user, "忘掉我关注考研", 12)["op"] == "RETRACT"
    assert submit(mem, user, CORRECT_CONCERN, 11, fact_id=target)["reason"] == "stale_source"
    assert submit(mem, user, CORRECT_CONCERN, 13, fact_id=occupied)["reason"] == "not_found"
    assert [f["value"] for f in mem.active_facts(user) if f["key"] == "concern.current"] == ["跳槽"]


def test_expired_selection_is_not_redirected_to_the_last_active_concern(stores, monkeypatch):
    store, _, user, _ = stores
    mem = store.memory
    old = submit(mem, user, JOB_CHANGE, at=START - timedelta(days=89))
    other = submit(mem, user, "记住我最近关注升职", 2)
    later = START + timedelta(days=1)
    monkeypatch.setattr(facts, "_now", lambda: later)
    result = submit(mem, user, CORRECT_CONCERN, 3, at=later, fact_id=old["fact_id"])
    assert result["op"] == "REJECT" and result["reason"] == "not_found"
    assert [r["fact_id"] for r in mem.active_facts(user)] == [other["fact_id"]]


def test_multi_value_forget_is_exact_scoped_and_can_retract_all(stores):
    store, _, user, other = stores
    mem = store.memory
    one = submit(mem, user, "记住我最近关注跳槽")
    two = submit(mem, user, "记住我最近关注考研", 2)
    assert one["op"] == two["op"] == "ADD"
    assert submit(mem, user, "记住我最近关注跳槽", 3)["op"] == "NOOP"
    assert submit(mem, other, "忘掉我的关注点", fact_id=one["fact_id"])["op"] == "REJECT"
    assert submit(mem, user, "忘掉我关注跳槽", 4, fact_id=two["fact_id"])["op"] == "REJECT"
    assert {r["value"] for r in mem.active_facts(user)} == {"跳槽", "考研"}
    assert submit(mem, user, "忘掉我关注跳槽", 6)["count"] == 1
    assert [r["value"] for r in mem.active_facts(user)] == ["考研"]
    assert submit(mem, user, "记住我最近关注跳槽", 5)["reason"] == "stale_source"
    assert submit(mem, user, "记住我最近关注跳槽", 7)["op"] == "ADD"
    assert submit(mem, user, "忘掉我的关注点", 8)["count"] == 2
    assert not mem.active_facts(user)
    assert "跳槽" not in str(rows(store, "memory_tombstones", user))


def test_nested_multi_value_phrases_need_an_unambiguous_exact_target(stores):
    store, _, user, _ = stores
    mem = store.memory
    submit(mem, user, "记住我最近关注工作")
    assert submit(mem, user, "忘掉我关注换工作", 2)["reason"] == "not_found"
    submit(mem, user, "记住我最近关注换工作", 3)
    assert submit(mem, user, "忘掉我关注换工作", 4)["reason"] == "ambiguous"
    assert {r["value"] for r in mem.active_facts(user)} == {"工作", "换工作"}


def test_disabled_stale_unowned_and_guest_operations_do_not_mutate_memory(stores, tmp_path):
    store, accounts, user, other = stores
    mem = store.memory
    fact_id = submit(mem, user, BRIEF)["fact_id"]
    assert not mem.set_pinned(other, fact_id, True, 1)
    assert mem.set_pinned(user, fact_id, True, 1)
    assert mem.active_facts(user)[0]["pinned"]
    assert mem.set_pinned(user, fact_id, False, 1)
    assert not mem.active_facts(user)[0]["pinned"]
    assert not mem.active_facts(other)
    accounts.set_memory_enabled(user, False)
    assert not mem.active_facts(user)
    with pytest.raises(StaleMemoryError):
        submit(mem, user, DETAILED, 2)
    accounts.set_memory_enabled(user, True)
    with pytest.raises(StaleMemoryError):
        mem.set_pinned(user, fact_id, True, 1)
    with pytest.raises(StaleMemoryError):
        submit(mem, user, DETAILED, 3)
    assert [f["value"] for f in mem.active_facts(user)] == ["brief"]
    with accounts.db:
        accounts.db.execute(
            "UPDATE accounts SET memory_consent_version='outdated' WHERE user_id=?", (user,)
        )
    assert not mem.active_facts(user)
    with pytest.raises(StaleMemoryError):
        submit(mem, user, DETAILED, 4, generation=3)
    with closing(Store(tmp_path / "guest.db")) as guest:
        assert not guest.memory.active_facts("web-guest")
        with pytest.raises(StaleMemoryError):
            submit(guest.memory, "web-guest", BRIEF)


def test_invalid_evidence_never_leaks_values_or_consumes_a_valid_retry(stores):
    store, _, user, _ = stores
    mem = store.memory
    wrong = replace(parse_claim(BRIEF), value="private-value")
    rejected = submit(mem, user, BRIEF, claim=wrong)
    assert rejected["op"] == "REJECT"
    assert not mem.active_facts(user)
    assert submit(mem, user, BRIEF)["op"] == "ADD"
    private = "记住，我的密码是12345678"
    assert submit(mem, user, private, 2)["reason"] == "sensitive"
    audit = str(rows(store, "memory_events", user))
    for secret in (BRIEF, "private-value", "brief", "12345678"):
        assert secret not in str(rejected) and secret not in audit


def test_audit_error_rolls_back_replacement_and_nested_job_transaction(stores):
    store, accounts, user, _ = stores
    add_job(store, user)
    with pytest.raises(RuntimeError), accounts.memory_job_write(user, user, 1):
        submit(accounts.memory, user, BRIEF)
        raise RuntimeError("simulate failed job completion")
    assert rows(store, "memory_jobs", user)
    assert not store.memory.active_facts(user)
    submit(store.memory, user, BRIEF)
    old = submit(store.memory, user, JOB_CHANGE, 2)
    assert store.memory.set_pinned(user, old["fact_id"], True, 1)
    before = store.memory.active_facts(user)
    store.db.executescript("""
        CREATE TRIGGER fail_event BEFORE INSERT ON memory_events
        BEGIN SELECT RAISE(ABORT,'audit failed'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="audit failed"):
        submit(store.memory, user, DETAILED, 3)
    with pytest.raises(sqlite3.IntegrityError, match="audit failed"):
        submit(store.memory, user, CORRECT_CONCERN, 4)
    assert store.memory.active_facts(user) == before
    assert not rows(store, "memory_tombstones", user)
