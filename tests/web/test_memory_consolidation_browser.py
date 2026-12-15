"""Chromium, the actual feature pages, local grant flows and an isolated database."""

import json
import sqlite3
from contextlib import closing

from harness.models import ModelResponse
from tests.conftest import ScriptedModel
from tests.web.test_memory_history import ask, draw_one, expect, open_memory, restart
from tests.web.test_memory_history import chromium as chromium
from tests.web.test_memory_history import signed_in as signed_in
from tests.web.test_memory_history import site as site
from tests.web.test_memory_ui import command


def seed_memory(page, text):
    open_memory(page)
    command(page, text)
    page.keyboard.press("Escape")


def test_late_tarot_conversation_cannot_restore_denied_job_search(signed_in, project):
    page, base, runtimes = signed_in
    seed_memory(page, "请记住我已入职")
    draw_one(page, "我在找工作", 0)
    other = page.context.new_page()
    other.goto(base + "/dream")
    expect(other.locator("#send")).to_be_enabled()
    runtimes[-1].model = ScriptedModel([ModelResponse(text="收到。")])
    other.locator("label.mood").filter(has_text="平静").click()
    answer = ask(other, "我不在找工作")
    assert answer.request.post_data_json["raw_input"] == "我不在找工作"
    with other.expect_response(lambda r: r.url.endswith("/api/new")) as new:
        other.click("#new-chat")
    assert new.value.ok
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        expect(other.locator("#send")).to_be_enabled()
        assert db.execute("SELECT value FROM memory_facts").fetchall() == [("已入职",)]
        restart(page)
        panel = open_memory(page)
        expect(panel).to_contain_text("已入职")
        expect(panel).not_to_contain_text("在找工作")
        assert db.execute("SELECT value,status FROM memory_facts").fetchall() == [
            ("已入职", "active")
        ]
        assert db.execute("SELECT key FROM memory_tombstones").fetchall() == [("career.status",)]
        assert not db.execute("SELECT 1 FROM memory_jobs").fetchone()


def test_combined_concern_update_in_one_draw(signed_in, project):
    page, _, _ = signed_in
    seed_memory(page, "请记住我最近关注跳槽")
    draw_one(page, "我不再关注跳槽了。我最近关注考研。", 0)
    restart(page)
    panel = open_memory(page)
    expect(panel.locator(".memory-entry")).to_have_count(1)
    expect(panel).to_contain_text("考研")
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        assert dict(db.execute("SELECT value,status FROM memory_facts")) == {
            "跳槽": "retracted",
            "考研": "active",
        }
        assert db.execute("SELECT op FROM memory_events ORDER BY rowid").fetchall() == [
            ("ADD",),
            ("RETRACT",),
            ("ADD",),
        ]


def test_trailing_temporary_request_does_not_change_new_chat(signed_in, project):
    page, _, runtimes = signed_in
    draw_one(page, "我希望你回答简短，帮我看看工作，要求仅限这次。", 0)
    restart(page)
    panel = open_memory(page)
    expect(panel.locator(".memory-entry")).to_have_count(0)
    assert ("style.length", "brief") not in runtimes[-1].session.core_facts
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        assert not db.execute("SELECT 1 FROM memory_jobs").fetchone()
        assert not db.execute("SELECT 1 FROM memory_facts").fetchone()
        assert db.execute("SELECT count(*) FROM episodes").fetchone()[0] == 1


def test_automatic_fact_and_digest_appear_only_after_new_chat(signed_in, project):
    page, base, runtimes = signed_in
    question = "我在找工作。 我喜欢简短回答。"
    result = draw_one(page, question, 0)
    source = result["reading"]["reading_id"]
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        assert not db.execute("SELECT 1 FROM memory_facts").fetchone()
        assert not db.execute("SELECT 1 FROM episodes").fetchone()
        restart(page)
        panel = open_memory(page)
        expect(panel.locator(".memory-entry")).to_have_count(2)
        expect(panel).to_contain_text("自动保存")
        assert ("style.length", "brief") in runtimes[0].session.core_facts
        assert ("style.length", "brief") in runtimes[-1].session.core_facts
        assert not db.execute("SELECT 1 FROM memory_jobs").fetchone()
        facts = db.execute(
            "SELECT key,value,actor,evidence FROM memory_facts ORDER BY key"
        ).fetchall()
        assert facts == [
            ("career.status", "在找工作", "consolidator", "我在找工作。"),
            ("style.length", "brief", "consolidator", "我喜欢简短回答。"),
        ]
        assert "牌阵" not in str(facts)
        panel.get_by_role("button", name="历史 · 0 / 摘要 · 1").click()
        expect(panel).not_to_contain_text("暂无历史版本")
        panel.locator(".memory-episode summary").click()
        expect(panel.locator(".memory-episode")).to_contain_text("塔罗")
        expect(panel.locator(".memory-episode")).to_contain_text("月亮 逆位")
        expect(panel.locator(".memory-episode")).to_contain_text("当时的解释")
        page.keyboard.press("Escape")
        answer = ask(page, "我上次抽到了什么牌？", top=True).json()
        assert "月亮 逆位" in answer["messages"][-1]["text"]
        assert answer["history_total"] == 1 and not answer["reading"]
        assert json.loads(db.execute("SELECT reading_ids FROM episodes").fetchone()[0]) == [source]
        assert db.execute("SELECT count(*) FROM memory_fts WHERE kind='episode'").fetchone()[0] == 1
        headers = {
            "Origin": base,
            "X-Zhiming-Client": "web",
            "X-Zhiming-Session-Epoch": answer["session_epoch"],
        }
        archive = page.request.get(base + "/api/export", headers=headers).json()["memory"]
        assert len(archive["episodes"]) == 1 and "payload" not in str(archive)
        assert page.request.delete(base + "/api/readings/" + source, headers=headers).ok
        assert not db.execute("SELECT 1 FROM episodes").fetchone()
        assert not db.execute("SELECT 1 FROM memory_fts WHERE kind='episode'").fetchone()
        assert db.execute("SELECT count(*) FROM memory_facts").fetchone()[0] == 2


def test_no_false_implicit_memory_and_no_replay_after_disable(signed_in, project):
    page, _, _ = signed_in
    with closing(sqlite3.connect(project / "data/app.db")) as db:
        for q in [
            "我朋友说“我在找工作”",
            "如果我在找工作，该怎么安排？",
            "这次说简单点",
            "我不在找工作",
            "我喜欢三张牌",
        ]:
            draw_one(page, q, 0)
            restart(page)
        assert db.execute("SELECT count(*) FROM episodes").fetchone()[0] == 5
        assert not db.execute("SELECT 1 FROM memory_facts").fetchone()
        draw_one(page, "我正在读研", 0)
        panel = open_memory(page)
        panel.get_by_role("button", name="停用并保留").click()
        expect(panel).to_contain_text("长期记忆已关闭")
        panel.get_by_role("button", name="同意并开启").click()
        expect(panel).to_contain_text("长期记忆已开启")
        page.keyboard.press("Escape")
        restart(page)
        assert db.execute("SELECT count(*) FROM episodes").fetchone()[0] == 5
        assert not db.execute("SELECT 1 FROM memory_facts").fetchone()
        assert not db.execute("SELECT 1 FROM memory_jobs").fetchone()
