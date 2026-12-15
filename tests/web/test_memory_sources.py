"""Only text entered by the user may cross from a composed browser prompt into memory."""

import pytest
from pydantic import ValidationError

pytest.importorskip("fastapi")

from harness.models import ModelResponse
from memory.accounts import PRIVACY_VERSION
from tests.conftest import ScriptedModel
from tests.web.test_accounts import BIRTH
from tests.web.test_web_browser import answered, expect, pick, register_from_entrance
from tests.web.test_web_browser import chromium as chromium
from tests.web.test_web_browser import site as site
from web import ChatInput


def test_chat_input_distinguishes_omitted_empty_and_unrelated_evidence():
    assert ChatInput(message="原始问题").raw_input == "原始问题"
    assert ChatInput(message="预填问题", raw_input=None).raw_input is None
    assert ChatInput(message="预填问题", raw_input=" ").raw_input is None
    for system in ("name", "dream", "daily"):
        assert ChatInput(system=system, message="旧页面拼接的问题").raw_input is None
    for system, message, raw in (
        ("auto", "不要记住我在求职", "记住我在求职"),
        ("name", "我的姓名是“赵杰”。\n请谈五格", "我的姓名是“赵杰”。"),
        ("dream", "我梦见猫\n醒来时的感受：平静", "完全无关的输入"),
        ("daily", "不想出游\n咨询日期：2026年10月20日", "想出游"),
    ):
        with pytest.raises(ValidationError, match="原始输入"):
            ChatInput(system=system, message=message, raw_input=raw)


@pytest.fixture
def account(site, chromium):
    base, runtimes = site
    page = chromium.new_page(reduced_motion="reduce")
    try:
        register_from_entrance(page, base, "source@example.com")
        headers = {"X-Zhiming-Client": "web", "Origin": base}
        response = page.request.put(
            f"{base}/api/memory/settings",
            data={"enabled": True, "expected_generation": 0, "consent_version": PRIVACY_VERSION},
            headers=headers,
        )
        assert response.ok, response.text()
        yield page, base, runtimes, headers
    finally:
        page.close()


def open_feature(account, system):
    page, base, runtimes, _ = account
    page.goto(f"{base}/{system}")
    expect(page.locator("#send")).to_be_enabled()
    runtime = runtimes[-1]
    assert runtime.session.allow_history_recall
    runtime.model = ScriptedModel([ModelResponse(text="收到") for _ in range(2)])
    return page, runtime


def test_name_default_and_typed_questions_have_separate_sources(account):
    page, runtime = open_feature(account, "name")
    page.fill("#name-surname", "赵")
    page.fill("#name-given", "杰")
    page.get_by_role("button", name="推演五格").click()
    expect(page.locator("#name-board")).to_be_visible()
    answered(page, lambda: page.click("#send"))
    assert "我的姓名是“赵杰”" in runtime.session.user_messages[-1]
    assert "请解读这个名字的五格数理与三才。" in runtime.session.user_messages[-1]
    assert not runtime.session.raw_inputs
    question = "人格数说明了什么？"
    page.fill("#message", question)
    answered(page, lambda: page.click("#send"))
    assert runtime.session.user_messages[-1].endswith("\n" + question)
    assert [r["text"] for r in runtime.session.raw_inputs] == [question]


def test_dream_mood_is_context_only(account):
    page, runtime = open_feature(account, "dream")
    dream = "我梦见一条河。\n河边有一只猫。"
    page.fill("#message", dream)
    page.locator("label.mood").filter(has_text="平静").click()
    answered(page, lambda: page.click("#send"))
    assert runtime.session.user_messages == [dream + "\n醒来时的感受：平静"]
    assert [r["text"] for r in runtime.session.raw_inputs] == [dream]


def test_daily_button_and_selected_date_are_context_only(account):
    page, base, _, headers = account
    response = page.request.put(f"{base}/api/birth", data=BIRTH, headers=headers)
    assert response.ok, response.text()
    page, runtime = open_feature(account, "daily")
    expect(page.locator("#birth-district")).to_have_value(BIRTH["location_id"])
    date = page.locator("#day-pick")
    expect(date).not_to_have_value("")
    answered(page, lambda: page.click("#daily-ask"))
    assert runtime.session.user_messages[-1].startswith("请看看我")
    assert not runtime.session.raw_inputs
    initial = date.input_value()
    page.click("#day-next")
    expect(date).not_to_have_value(initial)
    year, month, day = map(int, date.input_value().split("-"))
    question = "适合安排面试吗？"
    page.fill("#message", question)
    answered(page, lambda: page.click("#send"))
    assert runtime.session.user_messages[-1].startswith(
        f"{question}\n咨询日期：{year}年{month}月{day}日"
    )
    assert "我在出生信息表中填写的资料" in runtime.session.user_messages[-1]
    assert [r["text"] for r in runtime.session.raw_inputs] == [question]


def test_unedited_starter_question_is_not_evidence(account):
    page, runtime = open_feature(account, "tarot")
    suggestion = page.locator("#messages [data-question]").first
    question = suggestion.get_attribute("data-question")
    suggestion.click()
    expect(page.locator("#tarot-question")).to_have_value(question)
    page.click("#tarot-begin")
    answered(page, lambda: pick(page, 1, 2, 3))
    assert runtime.session.user_messages[-1].startswith(question)
    assert not runtime.session.raw_inputs
