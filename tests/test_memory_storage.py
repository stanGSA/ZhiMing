"""Phase 1 manages previously saved data. All memory rows here are synthetic."""

import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from harness.session import Session
from memory.accounts import PRIVACY_VERSION, AccountStore, StaleMemoryError
from memory.store import Store

TABLES = (
    "memory_facts",
    "memory_jobs",
    "episodes",
    "memory_fts",
    "memory_events",
    "memory_tombstones",
)
DATE = "2026-12-15T00:00:00+00:00"


@pytest.fixture
def stores(tmp_path):
    path = tmp_path / "memory.db"
    with closing(Store(path)) as store, closing(AccountStore(path)) as accounts:
        users = [accounts.create(f"{name}@example.org", "dummy")["user_id"] for name in ("a", "b")]
        for user in users:
            accounts.set_memory_enabled(user, True)
        yield store, accounts, *users


def rows(store, table, user):
    return [dict(r) for r in store.db.execute(f"SELECT * FROM {table} WHERE user_id=?", (user,))]


def add_fact(store, user, identity, *, status="active", scope="user"):
    key = "style.length" if scope == "user" else "reading.feedback"
    with store.db:
        store.db.execute(
            "INSERT INTO memory_facts(fact_id,user_id,key,scope,value,evidence,source_message_id,"
            "evidence_start,evidence_end,actor,valid_from,known_at,confirmed_at,status,importance) "
            "VALUES(?,?,?,?,?,'synthetic evidence',?,0,9,'user_explicit',?,?,?,?,0.8)",
            (
                identity,
                user,
                key,
                scope,
                f"value-{identity}",
                f"msg-{identity}",
                DATE,
                DATE,
                DATE,
                status,
            ),
        )
        store.db.execute(
            "INSERT INTO memory_fts VALUES(?,'fact',NULL,?,?)",
            (identity, user, f"value-{identity}"),
        )


def add_job(store, user):
    with store.db:
        store.db.execute(
            "INSERT INTO memory_jobs(job_id,user_id,session_id,consent_version,memory_generation,"
            "payload,created_at) SELECT user_id,user_id,'session',memory_consent_version,"
            "memory_generation,'private payload',? FROM accounts WHERE user_id=?",
            (DATE, user),
        )


def add_episode(store, user, identity, readings, responses):
    with store.db:
        store.db.execute(
            "INSERT INTO episodes VALUES(?,?,'session',?,?,?,?,?,?)",
            (
                identity,
                user,
                DATE,
                DATE,
                json.dumps(readings),
                json.dumps(responses),
                '["private topic"]',
                "private digest",
            ),
        )
        store.db.execute(
            "INSERT INTO memory_fts VALUES(?,'episode',NULL,?,'private digest')", (identity, user)
        )


def add_reading(store, user, identity):
    session = Session(user)
    session.state.update(
        active_reading_id=identity, question=f"question-{identity}", signals=[], kb_version="v1"
    )
    output = {"question_type": "work", "systems_used": ["tarot"], "summary": "synthetic"}
    store.save_reading(session, output)
    session.append_user(f"follow-up-{identity}")
    response = store.save_response(session, output)
    with store.db:
        store.db.executemany(
            "INSERT INTO memory_fts VALUES(?,?,?,?,?)",
            [
                (identity, "reading", None, user, session.state["question"]),
                (response, "response", identity, user, session.user_messages[-1]),
            ],
        )
    return response


def test_account_upgrade_keeps_old_login_and_consent_separate(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE accounts(user_id TEXT PRIMARY KEY, username TEXT NOT NULL,
          username_key TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
          privacy_version TEXT NOT NULL, privacy_accepted_at TEXT NOT NULL,
          created_at TEXT NOT NULL, password_changed_at TEXT NOT NULL);
        INSERT INTO accounts VALUES('old','a@example.org','a@example.org','original',
          'old-policy','then','then','then');
        """)
    defaults = {"enabled": False, "consent_version": None, "generation": 0}
    with closing(AccountStore(path)) as accounts:
        assert accounts.memory_settings("old") == defaults
        assert accounts.credentials("a@example.org")[1] == "original"
        fresh = accounts.create("new@example.org", "password-hash")
        assert accounts.memory_settings(fresh["user_id"]) == defaults
        assert accounts.set_memory_enabled("old", True) == {
            "enabled": True,
            "consent_version": PRIVACY_VERSION,
            "generation": 1,
        }
        assert accounts.get("old")["privacy_version"] == "old-policy"
    with closing(AccountStore(path)) as accounts:
        assert accounts.set_memory_enabled("old", True)["generation"] == 1
        with accounts.db:
            accounts.db.execute(
                "UPDATE accounts SET memory_consent_version='stale' WHERE user_id='old'"
            )
        assert not accounts.memory_settings("old")["enabled"]
        assert accounts.set_memory_enabled("old", True)["generation"] == 2
        with pytest.raises(KeyError):
            accounts.set_memory_enabled("web-guest", True)
        with pytest.raises(ValueError):
            accounts.set_memory_enabled("old", True, clear=True)


def test_suspend_retain_and_export_history_without_internal_rows(stores):
    store, accounts, user, other = stores
    add_fact(store, user, "current")
    add_fact(store, user, "past", status="superseded")
    with pytest.raises(sqlite3.IntegrityError):
        add_fact(store, user, "second-current")
    add_fact(store, other, "foreign")
    add_job(store, user)
    add_job(store, other)
    add_episode(store, user, "episode", ["a"], ["b"])
    memory = store.export_user(user)["memory"]
    assert {f["status"] for f in memory["facts"]} == {"active", "superseded"}
    assert memory["episodes"][0]["response_ids"] == ["b"]
    assert memory["episodes"][0]["topics"] == ["private topic"]
    for forbidden in ("user_id", "foreign", "private payload", "value_hash"):
        assert forbidden not in str(memory)
    assert accounts.set_memory_enabled(user, False) == {
        "enabled": False,
        "consent_version": None,
        "generation": 2,
    }
    assert not rows(store, "memory_jobs", user)
    assert rows(store, "memory_jobs", other)
    assert store.memory_data(user) == memory
    assert accounts.set_memory_enabled(user, True)["generation"] == 3
    assert store.memory_data(user) == memory


def test_delete_one_fact_is_scoped_and_invalidates_only_its_owners_tasks(stores):
    store, accounts, user, other = stores
    add_fact(store, user, "f")
    add_fact(store, user, "retained", status="corrected")
    add_job(store, user)
    assert not store.delete_memory_fact(other, "f")
    assert accounts.memory_settings(other)["generation"] == 1
    assert rows(store, "memory_jobs", user)
    assert store.delete_memory_fact(user, "f")
    assert not store.delete_memory_fact(user, "f")
    assert accounts.memory_settings(user)["generation"] == 2
    assert [r["item_id"] for r in rows(store, "memory_fts", user)] == ["retained"]
    assert not rows(store, "memory_jobs", user)
    (tombstone,) = rows(store, "memory_tombstones", user)
    assert tombstone["value_hash"] == hashlib.sha256(b"value-f").hexdigest()
    (event,) = rows(store, "memory_events", user)
    assert event["op"] == "RETRACT"
    assert "value-f" not in str([event, tombstone, store.export_user(user)])
    assert tombstone["value_hash"] not in str(store.export_user(user))


@pytest.mark.parametrize("action", ["disable_clear", "forget", "delete_account"])
def test_clear_covers_all_memory_tables_and_preserves_other_owner(stores, action):
    store, accounts, user, other = stores
    for owner in (user, other):
        add_fact(store, owner, f"removed-{owner}")
        assert store.delete_memory_fact(owner, f"removed-{owner}")
        add_fact(store, owner, f"kept-{owner}")
        add_episode(store, owner, owner, [], [])
        add_job(store, owner)
        assert all(rows(store, table, owner) for table in TABLES)
    if action == "disable_clear":
        add_reading(store, user, "keep-history")
        store.update_profile(user, "custom", True, "evidence")
        result = accounts.set_memory_enabled(user, False, clear=True)
        assert not result["enabled"] and result["generation"] == 3
        assert store.get_reading(user, "keep-history")
        assert store.get_profile(user)["custom"]
    elif action == "forget":
        store.forget(user, compact=False)
        result = accounts.memory_settings(user)
        assert not result["enabled"] and result["generation"] == 3
    else:
        accounts.delete(user)
        with pytest.raises(KeyError):
            accounts.memory_settings(user)
    for table in TABLES:
        assert not rows(store, table, user)
        assert rows(store, table, other)
    assert accounts.memory_settings(other)["enabled"]


def test_delete_reading_prunes_mixed_and_followup_only_episodes(stores):
    store, accounts, user, other = stores
    a = add_reading(store, user, "a")
    b = add_reading(store, user, "b")
    add_episode(store, user, "mixed", ["a", "b"], [a, b])
    add_episode(store, user, "only-response", [], [a])
    add_fact(store, user, "feedback-a", scope="reading:a")
    add_fact(store, user, "feedback-b", scope="reading:b")
    add_fact(store, user, "global")
    add_job(store, user)
    before = store.memory_data(user)
    assert not store.delete_reading(other, "a")
    assert before == store.memory_data(user)
    assert store.delete_reading(user, "a")
    assert not rows(store, "memory_jobs", user)
    assert accounts.memory_settings(user)["generation"] == 2
    memory = store.memory_data(user)
    (episode,) = memory["episodes"]
    assert episode["reading_ids"] == ["b"] and episode["response_ids"] == [b]
    assert "question-b" in episode["digest"] and "follow-up-b" in episode["digest"]
    assert "private" not in str(episode)
    (indexed,) = [r for r in rows(store, "memory_fts", user) if r["kind"] == "episode"]
    assert "private" not in indexed["tokens"]
    assert {r["item_id"] for r in rows(store, "memory_fts", user)} == {
        "mixed",
        "global",
        "feedback-b",
        "b",
        b,
    }
    assert store.delete_readings(user) == ["b"]
    assert not store.memory_data(user)["episodes"]
    assert [f["fact_id"] for f in store.memory_data(user)["facts"]] == ["global"]
    assert [r["item_id"] for r in rows(store, "memory_fts", user)] == ["global"]


def test_failed_clear_rolls_back_consent_generation_and_jobs(stores):
    store, accounts, user, _ = stores
    add_fact(store, user, "f")
    add_job(store, user)
    before = accounts.memory_settings(user)
    store.db.executescript("""
        CREATE TRIGGER simulate_failure BEFORE DELETE ON memory_facts
        BEGIN SELECT RAISE(ABORT,'cannot delete'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="cannot delete"):
        accounts.set_memory_enabled(user, False, clear=True)
    assert accounts.memory_settings(user) == before
    assert rows(store, "memory_jobs", user)
    assert rows(store, "memory_facts", user)


def test_stale_clear_and_reenable_rejected_across_connections(stores, tmp_path):
    store, accounts, user, _ = stores
    old = accounts.memory_settings(user)["generation"]
    with closing(AccountStore(tmp_path / "memory.db")) as second:
        off = second.set_memory_enabled(user, False, expected_generation=old)
        with pytest.raises(StaleMemoryError):
            accounts.set_memory_enabled(user, True, expected_generation=old)
        assert accounts.memory_settings(user) == off
        new = second.set_memory_enabled(user, True, expected_generation=off["generation"])
    add_fact(store, user, "new")
    add_job(store, user)
    with pytest.raises(StaleMemoryError):
        accounts.set_memory_enabled(user, False, clear=True, expected_generation=old)
    assert accounts.memory_settings(user) == new
    assert rows(store, "memory_jobs", user)
    assert rows(store, "memory_facts", user)


def test_guest_cleanup_never_creates_or_changes_accounts(tmp_path):
    path = tmp_path / "guest.db"
    guest = "web-anonymous"
    with closing(Store(path)) as store:
        store.forget(guest, compact=False)
        assert not store.db.execute("PRAGMA table_info(accounts)").fetchall()
        with closing(AccountStore(path)) as accounts:
            user = accounts.create("alice@example.org", "dummy")["user_id"]
            settings = accounts.set_memory_enabled(user, True)
            add_job(store, user)
            add_reading(store, guest, "guest-reading")
            assert store.delete_readings(guest) == ["guest-reading"]
            store.forget(guest, compact=False)
            assert accounts.memory_settings(user) == settings
            assert rows(store, "memory_jobs", user)


def test_job_write_checks_grant_owner_and_claims_once(stores):
    store, accounts, user, other = stores
    add_job(store, user)
    with pytest.raises(StaleMemoryError), accounts.memory_job_write(other, user, 1):
        pytest.fail("cross-account write")
    with pytest.raises(RuntimeError), accounts.memory_job_write(user, user, 1):
        raise RuntimeError("synthetic failed write")
    assert rows(store, "memory_jobs", user)
    with accounts.memory_job_write(user, user, 1) as db:
        db.execute(
            "INSERT INTO memory_events VALUES('test',?,NULL,'NOOP','style.length','same','ui',?)",
            (user, DATE),
        )
    assert rows(store, "memory_events", user)
    assert not rows(store, "memory_jobs", user)
    with pytest.raises(StaleMemoryError), accounts.memory_job_write(user, user, 1):
        pytest.fail("duplicate write")


@pytest.mark.parametrize("action", ["suspend", "clear", "delete_fact", "forget", "delete_account"])
def test_late_job_cannot_write_after_deletion_or_reenable(stores, action):
    store, accounts, user, _ = stores
    add_fact(store, user, "f")
    add_job(store, user)
    old = accounts.memory_settings(user)["generation"]
    if action == "delete_account":
        accounts.delete(user)
    elif action == "forget":
        store.forget(user, compact=False)
    elif action == "delete_fact":
        store.delete_memory_fact(user, "f")
    else:
        accounts.set_memory_enabled(user, False, clear=action == "clear")
    if action != "delete_account":
        accounts.set_memory_enabled(user, True)
        # Even if a new queue entry reuses the job id, an old worker cannot consume it.
        add_job(store, user)
    with pytest.raises(StaleMemoryError), accounts.memory_job_write(user, user, old):
        pytest.fail("late result accepted")
    if action != "delete_account":
        assert rows(store, "memory_jobs", user)
