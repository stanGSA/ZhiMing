"""Local reading examples, driven by the cast and the question, without network calls."""

import re

from common.validation import HIGH_RISK

SCENARIOS = (
    (
        r"面试|跳槽|工作|应聘|求职|录用|岗位|offer|入职|转岗",
        "先核实岗位要求和自己的匹配程度",
        "职位描述和实际工作可能有差别，尤其要确认对方最看重的成果。",
        "选出一项最关键的职责，准备一个能说明你做过什么、取得什么结果的例子。",
        "问对方入职后第一件需要解决的事，比较它与你的期待。",
    ),
    (
        r"感情|喜欢|恋|爱|联系|复合|对象|相处|婚|关系|表白|沟通",
        "试着表达一个具体需要，给对方回应的空间",
        "对方有没有持续回应，比猜测一句话的含义更值得关注。",
        "找一个彼此方便的时间，用“我希望……”说出一个可以商量的请求。",
        "留意对方是否愿意一起约定下一步，也尊重明确的拒绝。",
    ),
    (
        r"考试|学习|复习|考研|备考|上岸|成绩",
        "先用一次小测找到最值得补的地方",
        "投入的时长不一定能说明掌握程度，隔天能否独立完成更有参考价值。",
        "限时做一组题，把错因分成理解、记忆和时间分配三类。",
        "隔两天再独立做一次同类题，用正确率决定是否换方法。",
    ),
    (
        r"项目|合作|合同|客户|创业|产品|上线|进度|推进",
        "先把双方对完成标准的理解对齐",
        "口头同意和真正能投入的时间之间，可能还差一次明确的确认。",
        "把最小的一次交付、负责人和时间写在同一条消息里，邀请对方确认。",
        "先做一次小范围交付，再根据真实反馈调整投入。",
    ),
    (
        r"搬家|租房|出行|旅行|出差|换城市",
        "先走一遍实际路线，看看计划能否落地",
        "交通、时间余量和临时变动的成本容易被低估。",
        "按打算出发的时段试走一次，记下等待和转乘时间。",
        "提前确认取消条件，留一份备选安排。",
    ),
)
DEFAULT = (
    "先把这件事里能由你决定的部分单独列出来",
    "最容易影响判断的，是把期待误当成已经确认的条件。",
    "写下一个关键假设，找一条能支持或推翻它的现实信息。",
    "约一个回看时间，比较实际进展和原先预期，再决定是否继续。",
)
STEPS = (
    "准备是否充分",
    "手里的资源能否用上",
    "从准备转向执行时的阻力",
    "外部是否愿意配合",
    "关键决定由谁做",
    "如何收尾或及时停下",
)


def submission(result, original, question, followup):
    focus, factor, action, check = next(
        (items for pattern, *items in SCENARIOS if re.search(pattern, original, re.I)), DEFAULT
    )
    moving = result["moving"]
    base = result["base"]["hint"]
    if moving:
        points = "、".join(STEPS[i - 1] for i in moving)
        change = (
            f"可以逐项观察{points}。如果条件发生变化，再考虑如何做到“{result['changed']['hint']}”。"
        )
    else:
        change = (
            "这次没有标出变化的位置。可以先保持现有节奏，等出现新的事实再调整，事情仍可能变化。"
        )
    summary = f"可以{focus}。"
    if followup:
        if re.search(r"何时|多久|时间|什么时候", question):
            summary = "无法据此推定哪一天会有结果。可以把下一次得到实际反馈的时点定为复盘节点。"
        elif re.search(r"动爻|静卦|变卦|哪一爻|变化", question):
            summary = (
                f"先看{STEPS[moving[0] - 1]}，这是从下往上第一个变化位置给出的观察角度。"
                if moving
                else "这次六次记录都保持原状，适合留意真正出现的新信息，不必急着改变做法。"
            )
        elif re.search(r"阻碍|影响|风险|注意", question):
            summary = factor
        else:
            summary = action
    risk = bool(HIGH_RISK.search(original + question))
    if risk:
        summary = "这件事需要现实证据和专业判断，先整理情况并咨询相应专业人士。"
        factor = "象征性的提示无法评估具体风险，不能作为决定依据。"
        action, check = "记录已知事实和仍需确认的问题。", "向有资质的专业人士核实可行方案。"
    refs = [ev["ref_id"] for ev in result["evidence"]]
    if followup:
        return dict(
            question_type="liuyao",
            summary=summary,
            evidence=[dict(ref_id=ref) for ref in refs],
            advice=[check],
            confidence=dict(level="low", reason="沿用原记录的离线规则提示。"),
            safety=dict(flag=risk, note="请咨询专业人士，不据此作高风险决定。" if risk else ""),
        )
    return dict(
        question_type="liuyao",
        systems_used=["liuyao"],
        summary=summary,
        sections=[
            dict(title="眼下的着力点", body=f"这次的提示是“{base}”。{factor}", ref_ids=[refs[0]]),
            dict(title="哪些条件值得观察", body=change, ref_ids=[refs[1]]),
        ],
        advice=[action, check],
        closing="离线演示按问题关键词和排盘结果生成，无法判断事情会怎样发生。",
        confidence=dict(level="low", reason="离线规则只提供反思角度。"),
        safety=dict(flag=risk, note="请咨询专业人士，不据此作高风险决定。" if risk else ""),
        followups=[
            "这些变化对我有什么提醒？" if moving else "没有变化时，我要注意什么？",
            "什么时候适合回看进展？",
        ],
    )
