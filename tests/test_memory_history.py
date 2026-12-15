"""Synthetic snapshots. No generated summary is trusted as calculation data."""

import copy

import pytest

from memory.history import render_snapshot, validate_text
from plugins.tarot.catalogue import DECK, SPREADS


@pytest.fixture
def old():
    return {
        "reading_id": "r-old",
        "tarot_json": {
            "spread": "three_card",
            "cards": [
                {"name": "月亮", "reversed": True, "pos": 1, "label": "过去"},
                {"name": "宝剑三", "reversed": False, "pos": 2, "label": "现在"},
                {"name": "星币十", "reversed": False, "pos": 3, "label": "未来"},
            ],
        },
        "calculations_json": {
            "bazi_result": {
                "time_known": False,
                "pillars": {"year": "甲子", "month": None, "day": "乙丑", "time": "丙寅"},
                "day_master": "乙木",
            },
        },
        "output_json": {"summary": "错误的解释，月亮正位，时柱是丙寅"},
        "question": "上次是太阳正位吗？",
    }


@pytest.fixture
def current():
    return {
        "active_reading_id": "r-new",
        "tarot_result": {"spread": "single", "cards": [{"name": "月亮", "reversed": False}]},
        "bazi_result": {"pillars": {"year": "乙丑", "day": "甲子"}},
        "facts": ["月亮"],
    }


def test_render_only_snapshots(old, current):
    before = copy.deepcopy(old)
    assert render_snapshot(old) == {
        "tarot:pos1": "过去：月亮 逆位",
        "tarot:pos2": "现在：宝剑三 正位",
        "tarot:pos3": "未来：星币十 正位",
        "bazi:year_pillar": "年柱：甲子",
        "bazi:day_pillar": "日柱：乙丑",
        "bazi:day_master": "日主：乙木",
    }
    assert render_snapshot(current)["tarot:pos1"] == "当下提示：月亮 正位"
    assert old == before
    assert not render_snapshot({"output_json": old["output_json"]})


def test_unknown_period_not_promoted_to_known_hour(old):
    old["birth_context_json"] = {"birth": {"unknown_time": True}}
    old["calculations_json"]["bazi_result"]["time_known"] = True
    old["calculations_json"]["natal_result"] = {
        "time_known": True,
        "planets": [{"body": "Sun", "sign_zh": "白羊", "house": 10}],
    }
    facts = render_snapshot(old)
    assert "bazi:time_pillar" not in facts and "宫" not in facts["astro:sun"]


def test_every_card_roundtrips_in_every_position_and_orientation():
    for _, name in DECK:
        for spread, labels in SPREADS.items():
            for pos, label in enumerate(labels, 1):
                for reversed_ in (False, True):
                    card = {"pos": pos, "name": name, "label": label, "reversed": reversed_}
                    row = {"tarot_json": {"spread": spread, "cards": [card]}}
                    key = f"tarot:pos{pos}"
                    answer = f"上次{render_snapshot(row)[key]} [M1.{key}]"
                    check = validate_text(answer, {}, {"M1": row}, plain=True)
                    assert not check.error and check.refs == (f"M1.{key}",), answer
                    card["reversed"] = not reversed_
                    assert validate_text(answer, {}, {"M1": row}, plain=True).error, answer


@pytest.mark.parametrize(
    "answer",
    (
        "这次是月亮正位，上次是月亮逆位[M1.tarot:pos1]。",
        "上次是月亮逆位[M1.tarot:pos1]，这次为月亮正位",
        "上次第一张【月亮】（逆位）[M1.tarot:pos1]。本次是月亮正位。",
        "月亮逆位[M1.tarot:pos1]，这次是月亮正位。",
        "上回过去位为月亮逆位[M1.tarot:pos1]，这次抽到月亮正位。",
    ),
)
def test_same_card_opposite_orientations_separated(answer, current, old):
    result = validate_text(answer, current, {"M1": old})
    assert result.error is None
    assert result.refs == ("M1.tarot:pos1",)
    assert "月亮正位" in result.current_text and "逆位" not in result.current_text


def test_many_claims_require_individual_bindings(old):
    result = validate_text(
        "上次第一张月亮逆位[M1.tarot:pos1]，第二张宝剑三正位[M1.tarot:pos2]，"
        "第三张星币十正位[M1.tarot:pos3]。\n日柱乙丑[M1.bazi:day_pillar]",
        {},
        {"M1": old},
        plain=True,
    )
    assert result.error is None
    assert result.refs == ("M1.tarot:pos1", "M1.tarot:pos2", "M1.tarot:pos3", "M1.bazi:day_pillar")
    assert not result.current_text.strip("。，\n")


def test_card_heading_and_following_citation_are_one_claim(old):
    intro = "你上次抽到的牌是：\n\n"
    correct = "过去：月亮 逆位 [M1.tarot:pos1]"
    checked = validate_text(intro + correct, {}, {"M1": old}, plain=True)
    assert not checked.error and checked.refs == ("M1.tarot:pos1",)
    for wrong in (
        correct.replace("逆位", "正位"),
        correct.replace("月亮", "太阳"),
        correct.replace("pos1", "pos2"),
        correct.replace("M1", "M2"),
        "过去：月亮 逆位",
        "这次是月亮逆位[M1.tarot:pos1]",
    ):
        assert validate_text(intro + wrong, {}, {"M1": old}, plain=True).error
    assert validate_text(intro + correct, {}, {}, plain=True).error


@pytest.mark.parametrize(
    "answer",
    (
        "上次月亮正位[M1.tarot:pos1]，这次月亮逆位。",
        "这次月亮逆位，上次月亮逆位[M1.tarot:pos1]。",
        "上次月亮正位[M1.tarot:pos1]，这次月亮正位。",
        "上次第二张是月亮逆位[M1.tarot:pos1]。",
        "上次第2个位置是月亮逆位[M1.tarot:pos1]。",
        "上次月亮逆位落在3号位[M1.tarot:pos1]。",
        "上次未来：月亮 逆位[M1.tarot:pos1]。",
        "上次是现在位的月亮逆位[M1.tarot:pos1]。",
        "上次月亮【正位】[M1.tarot:pos1]。",
        "上次月亮 **正 位** [M1.tarot:pos1]。",
        "上次正位的月亮[M1.tarot:pos1]。",
        "上次月亮（正）[M1.tarot:pos1]。",
        "上次不是月亮逆位[M1.tarot:pos1]。",
        "上次抽到了太阳正位[M1.tarot:pos1]。",
        "上次是月亮逆位和宝剑三正位[M1.tarot:pos1]。",
        "上次日柱甲子[M1.bazi:day_pillar]。",
        "上次年柱乙丑[M1.bazi:day_pillar]。",
        "上次时柱丙寅[M1.bazi:time_pillar]。",
        "上次流日乙丑[M1.bazi:day_pillar]。",
        "上次年柱甲子和日柱乙丑[M1.bazi:day_pillar]。",
        "上次是月亮逆位，日柱乙丑[M1.tarot:pos1]。",
        "上次日柱乙丑[M1.bazi:day_pillar]，这次日柱乙丑。",
        "上次日柱乙丑[M1.bazi:day_pillar]，这次日柱=【乙丑】。",
        "上次是月亮逆位[M1.tarot:pos2]。",
        "上次是月亮逆位[M1.tarot:pos77]。",
        "上次是月亮逆位[M1.bazi:day_pillar]。",
        "上次是月亮逆位[M2.tarot:pos1]。",
        "上次是月亮逆位[M1]。",
        "上次是月亮逆位。",
        "上次是月亮正位。",
        "之前，月亮正位。",
        "上次抽到龙骑士[M1]。",
        "上次抽到了月亮。",
        "上次记录 r-other 的月亮逆位[M1.tarot:pos1]。",
        "上次记录（r-other）月亮逆位[M1.tarot:pos1]。",
        "记录 ID：r-other。上次是月亮逆位[M1.tarot:pos1]。",
        "上次是月亮逆位[M1.tarot:pos1]。解读编号是假的。记录 r-other。",
        "上次月亮逆位[M1.tarot:pos1] [M2.bad:ref]。",
        "上次月亮逆位[M1.tarot:pos1] [M1..tarot:pos1]。",
        "上次月亮逆位[M1.tarot:pos1] M0。",
        "上次月亮逆位[M1.tarot:pos1]，这次月亮逆位[M1.tarot:pos1]。",
    ),
)
def test_reject_conflicting_or_unbound_history(answer, current, old):
    assert validate_text(answer, current, {"M1": old}).error


def test_two_opened_records_do_not_share_facts(old, current):
    sources = {"M1": old, "M2": {**current, "reading_id": "r-new"}}
    assert validate_text("月亮正位[M1.tarot:pos1]。月亮逆位[M2.tarot:pos1]", {}, sources).error
    assert not validate_text("月亮逆位[M1.tarot:pos1]。月亮正位[M2.tarot:pos1]", {}, sources).error
    assert not validate_text(
        "上次日柱乙丑[M1.bazi:day_pillar]，这次日柱甲子。", current, sources
    ).error


@pytest.mark.parametrize(
    "text",
    (
        "你上次想要换工作。",
        "你之前说要换工作。",
        "那次建议你放松。",
        "你说过你正在求职。",
        "上次抽中了月亮。",
        "月亮逆位。",
        "抽到了月亮。",
        "【星星】",
        "权杖王后。",
        "日柱是甲子。",
        "你的太阳在白羊座。",
        "你的人格为28。",
    ),
)
def test_plain_text_must_open_snapshot_first(text, current):
    assert validate_text(text, current, {}, plain=True).error


@pytest.mark.parametrize(
    "text",
    ("想问年底之前的趋势吗？", "之前的努力值得肯定。", "你有自己的力量。", "请你告诉我出生地点。"),
)
def test_ordinary_prose_survives_plain_exit(text):
    result = validate_text(text, {}, {}, plain=True)
    assert not result.error and result.current_text == text


def test_opened_reading_stays_the_active_source(current):
    current["response_mode"] = "followup"
    assert not validate_text("上次抽到了月亮正位。", current, {}, plain=True).error
    assert validate_text("上次抽到了月亮逆位。", current, {}, plain=True).error


def test_no_result_disclosure_is_not_a_history_claim():
    assert not validate_text("没有找到匹配的历史记录。", {}, {}, plain=True).error
    assert not validate_text("未找到相关记录。", {}, {}, plain=True).error
    assert validate_text("未找到相关记录。上次是月亮逆位。", {}, {}, plain=True).error


@pytest.mark.parametrize(
    "answer",
    [
        "上次和这次都是月亮逆位[M1.tarot:pos1]。",
        "这次和上次分别为月亮逆位[M1.tarot:pos1]。",
        "这次日柱乙丑，上次日柱乙丑[M1.bazi:day_pillar]。",
        "上次日柱乙丑[M1.bazi:day_pillar]，这次太阳在白羊座。",
    ],
)
def test_ambiguous_or_invented_current_claims_fail(answer, current, old):
    assert validate_text(answer, current, {"M1": old}).error


@pytest.mark.parametrize(
    "extra",
    ["太阳在白羊座。", "本命太阳白羊。", "人格28。", "三才火木金。", "月亮逆位。", "日柱乙丑。"],
)
def test_peek_is_not_blanket_permission_to_emit_unbound_facts(extra, old):
    assert validate_text("上次月亮逆位[M1.tarot:pos1]。" + extra, {}, {"M1": old}, plain=True).error


def test_user_attribution_requires_a_supported_explicit_fact(old):
    locators = {
        "M1": {"kind": "reading"},
        "M2": {"kind": "fact", "key": "style.length", "value": "brief"},
        "M3": {"kind": "fact", "key": "career.status", "value": "在找工作"},
    }
    for claim in (
        "你说过你已经入职了[M1]",
        "你提过你已经入职了",
        "你之前告诉我喜欢详细的解释[M2]",
        "你上次说过你已经入职了[M3]",
        "你之前说过你不喜欢简短的解释[M2]",
        "你上次说过你不在找工作[M3]",
    ):
        assert validate_text(claim, {}, {"M1": old}, locators=locators, plain=True).error
    for claim in ("你说过你喜欢简洁的解释[M2]", "你之前提过你在找工作[M3]"):
        assert not validate_text(claim, {}, {}, locators=locators, plain=True).error


def test_locator_cannot_replace_snapshot_or_become_evidence(old):
    locators = {
        "M1": {"kind": "reading"},
        "M2": {"kind": "episode"},
        "M3": {"kind": "fact", "key": "career.status", "value": "在找工作"},
    }
    for alias in locators:
        bad = f"上次抽到月亮逆位[{alias}.tarot:pos1]"
        assert validate_text(bad, {}, {}, locators=locators, plain=True).error
    assert validate_text("用户正在找工作[M2]", {}, {}, locators=locators).error
    assert not validate_text("你提过在找工作[M3]", {}, {}, locators=locators).error
    warning = validate_text("建议审慎决策[M1]", {}, {"M1": old})
    assert warning.warnings and not warning.error
    assert not validate_text("当时建议审慎决策[M1]", {}, {"M1": old}).warnings


def test_other_systems_canonical_facts_roundtrip():
    state = {
        "calculations_json": {
            "daily_result": {
                "card": {"name": "高塔", "reversed": False},
                "day": {"pillar": "甲子"},
            },
            "natal_result": {
                "time_known": True,
                "planets": [{"body": "Sun", "sign_zh": "白羊", "house": 10}],
                "aspects": [{"a": "Sun", "b": "Moon", "type": "trine"}],
            },
            "transit_result": {
                "events": [
                    {
                        "transit_body": "Mars",
                        "natal_body": "Sun",
                        "aspect": "square",
                        "exact_utc": "2026-10-15T09:42:00Z",
                    }
                ],
            },
            "dream_result:dr1": {"dream_id": "dr1", "hits": [{"key": "掉牙"}]},
            "name_result:nm1": {
                "name_id": "nm1",
                "full_name": "张三",
                "grids": {"天格": 12, "人格": 14, "地格": 4, "外格": 2, "总格": 14},
                "sancai": {"key": "木火火"},
                "chars": [{"form": "三", "strokes": 3}],
            },
        }
    }
    facts = render_snapshot(state)
    assert len(facts) == 13
    for key, text in facts.items():
        answer = f"上次{text}[M1.{key}]。"
        assert not validate_text(answer, {}, {"M1": state}, plain=True).error, answer
    for answer in (
        "上次每日一牌是高塔逆位[M1.daily:card]",
        "上次流日乙丑[M1.daily:day_pillar]",
        "太阳在白羊座第11宫[M1.astro:sun]",
        "上次命中意象：飞行[M1.dream:dr1_symbol1]",
        "张三的天格为14[M1.name:nm1_grid1]",
    ):
        assert validate_text(answer, {}, {"M1": state}, plain=True).error
