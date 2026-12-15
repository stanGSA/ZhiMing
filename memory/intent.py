"""Conservative history routing shared by the web preflight and the runtime."""

import re

# The browser only uses this expression as a prefilter. The server decides.
HISTORY_HINT = (
    r"上(?:一)?[次回局轮]|那[次回]|之前|以前|曾经|历史|[查找看翻搜].{0,12}记录|说过|提过|聊过|问过|抽过|算过|"
    r"最近一次|当时|上个月|上月|上周|上星期|去年|昨天|前天|前一[次回]|[0-9]{4}[-年]|还记得"
)
PREVIOUS = re.compile(r"上(?:一)?[次回局轮]|最近一次|前一[次回]")
# Strip only a declarative first-use clause from the routing copy. Keep
# questions like "我之前没抽过牌吗？" and independent requests after a comma.
_NO_EXPERIENCE = re.compile(
    r"(?<!有)(?:之前|以前|此前|曾经)?(?:从来|一直|从|还|都|也)?(?:没(?:有)?|未)"
    r"(?:抽过(?:塔罗)?牌?|算过(?:命|八字)?)"
    r"(?=$|[，,。！!；;\s]|想|今天|现在|这次|打算)"
)
_DOMAINS = {
    "daily": r"每日|日运|今日运势|明日运势",
    "tarot": r"塔罗|抽.{0,8}(?:牌|哪张)|牌阵|牌[面位]|哪[张些]牌|什么牌|正逆位",
    "bazi": r"八字|四柱|[年月日时]柱|日主|大运|流年",
    "astro": r"星盘|本命盘|占星|行运|星座|落座|上升星",
    "name": r"姓名|名字|取名|起名|五格",
    "dream": r"解梦|梦境|梦见|做的梦",
}


def history_system(text: str) -> str | None:
    text = _NO_EXPERIENCE.sub("", text)
    return next((k for k, pattern in _DOMAINS.items() if re.search(pattern, text)), None)


def history_intent(text: str) -> str:
    text = _NO_EXPERIENCE.sub("", text)
    if not re.search(HISTORY_HINT, text):
        return ""
    previous = PREVIOUS.search(text) or re.search(r"那次|那回|之前|以前|当时", text)
    lookup = re.search(
        r"解读|牌面|抽(?:的|到|了|过|牌|中)|排的|排过|算的|算过|记录|追问|"
        r"你(?:当时)?(?:给|说|提|建议|回答)|历史|怎么说|说过|聊过|问过",
        text,
    )
    if (previous or lookup) and re.search(
        r"对比|相比|比一比|比较一下|有何不同|有什么不同|"
        r"(?:这次|本次|这回|今天|现在).{0,18}(?:比(?!较)|不同|一样)|"
        r"(?:和|跟|与|比).{0,12}(?:上次|上一次|上回|之前).{0,8}(?:比|怎样|怎么样|如何|变化|不同)|"
        r"(?:上次|上回|之前).{0,14}比(?:起来|怎么样|如何|呢)",
        text,
    ):
        return "compare"
    if re.search(
        r"(?<!不要)(?<!不用)(?<!无需)(?<!别)(?:再抽|重抽|重新(?:抽|算|排)|重新解读|新开|再来一)",
        text,
    ):
        return ""
    # A personal anecdote ("上次面试失利…") is evidence for a new question.
    if re.fullmatch(
        r"(?:我(?:的)?)?(?:上(?:一)?[次回局轮]|最近一次|前一[次回])(?:的?结果)?(?:呢|是什么|怎么样|如何)?[？?。！! ]*",
        text.strip(),
    ):
        return "query"
    if re.search(
        r"历史(?:记录|解读|结果)|[查找看翻搜].{0,12}记录|"
        r"(?:你|我)(?:之前|以前|曾经)?(?:说过|问过|聊过|提过|抽过|算过)|"
        r"(?:上(?:一)?[次回局轮]|那[次回]|之前|以前|最近一次|当时)[^，。！？,!?]{0,25}"
        r"(?:解读|牌|记录|抽|算的|排的|分析|说的|说了|怎么说|聊|回答|追问|建议|解释|问了)|"
        r"还记得.{0,20}(?:吗|么|什么)|(?:查|找|回顾).{0,12}(?:上次|上回|以前|去年|上个?月)",
        text,
    ):
        return "query"
    dated_lookup = re.search(
        r"(?:上个?月|上周|上星期|昨天|前天|去年|[0-9]{4}[-年]).{0,22}"
        r"(?:抽[的到了过中]|抽牌结果|解读结果|的(?:塔罗|八字|占星|姓名|梦境)?解读|记录|排的|算的|哪张牌|什么牌|追问回答)",
        text,
    )
    if dated_lookup or (
        previous
        and history_system(text)
        and re.search(
            r"是什么|是什么来着|是哪|是啥|是多少|落在|哪一|查[看询]|回顾|找[出回]|看[一看]下?上次|上(?:一)?次的",
            text,
        )
    ):
        return "query"
    return ""
