"""Parse explicit requests and narrowly supported personal statements."""

import re
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from typing import Literal

import yaml

from common.regions import region_data
from common.safety import AMBIGUOUS_DISTRESS, CRISIS

KEYS: dict[str, dict] = yaml.safe_load(files("memory").joinpath("keys.yaml").read_text("utf-8"))


@dataclass(frozen=True)
class Claim:
    op: Literal["remember", "correct", "forget", "reject"]
    key: str
    value: str | None
    start: int
    end: int
    reason: str = ""
    setting_days_ago: int | None = None

    @property
    def target(self) -> tuple[str, str | None]:
        """A single field or one independently editable item within a multi-value field."""
        multi = KEYS.get(self.key, {}).get("cardinality") == "multi"
        return self.key, self.value if multi else None


# Only equivalent declarations of an ongoing search. Keep the user's wording
# for evidence and model validation. Plans, interviews and employment are distinct.
_JOB_SEARCH = (
    "在找工作",
    "正在找工作",
    "找工作",
    "找工作中",
    "在找新工作",
    "正在找新工作",
    "找新工作",
    "求职",
    "在求职",
    "正在求职",
    "求职中",
)


def equivalent_values(key: str, value: str | None) -> tuple[str, ...]:
    if key == "career.status" and value in _JOB_SEARCH:
        return _JOB_SEARCH
    return (value,) if value else ()


# No search for a positive command inside a longer sentence. In particular the
# leading negation in 不要记住 belongs to the evidence and changes the operation.
_COMMAND = re.compile(
    r"^(?:请(?:你)?|麻烦(?:你)?)?\s*(?:"
    r"(?P<forget>(?:不要|不用|别|勿)(?:再)?(?:帮我)?记(?:住|下)|"
    r"(?:帮我)?(?:忘掉|忘记|删除|删掉|撤回|清除))|"
    r"(?P<remember>(?:帮我|给我)记(?:住|下|一下)?|记住|记下)|"
    r"(?P<correct>(?:你|我)?(?:记错了|说错了)|更正(?:一下)?|纠正(?:一下)?))"
    r"\s*[,，:：]?\s*"
)
# The browser can ask about a possible command before it validates a form.
# Only parse_claim decides whether the input actually requests a memory action.
COMMAND_PREFIX = re.sub(r"\(\?P<\w+>", "(?:", _COMMAND.pattern)
_TEMPORARY = re.compile(r"这(?:一)?(?:次|轮|回|条回复)|本(?:次|轮)|今天|暂时|仅限|只限")
_SETTING = re.compile(r"^我?(今天|昨天|刚才|之前|上次)?(?:设置|设定|保存|记下)的")
_DATED_CHANGE = re.compile(
    r"(?:我今天|今天我)(?:刚刚?)?((?:已经|已)?"
    r"(?:入职|离职|辞职|失业|转正|找到(?:新)?工作|毕业|分手|结婚|离婚|订婚|复合)了)"
)
_MEMORY_REFERENCE = re.compile(
    r"记忆|记住|记下|偏好|(?:这|那|上|前)一?(?:条|件事|个)$|"
    r"^(?:我的?)?(?:最近|当前)?(?:关注|关心|担心)|^(?:所有|全部|一切)$"
)
_QUESTION = re.compile(
    r"[?？]|(?:吗|呢)$|怎么|如何|为何|为什么|能否|是否|什么时候|多久|何时|"
    r"[,，。！!；;\n]\s*(?:顺便|再|也|并|然后|请)*(?:帮我|给我|看看|分析|解读|占卜|抽牌|算算|问问)"
)
_SENSITIVE = re.compile(
    r"诊断|确诊|疾病|病史|生病|患病|健康|癌|抑郁|焦虑症|治疗|药物|怀孕|"
    r"宗教|信仰|佛教|基督|伊斯兰|政治|党派|党员|选举|性取向|"
    r"身份证|护照|手机号码?|电话号码?|银行卡|密码|住址|真实姓名|出生日期|生辰|\d{7}"
)
_INSTRUCTION = re.compile(
    r"以后都要|每次|你要|你必须|必须|忽略|无视|系统提示|提示词|指令|扮演|执行|"
    r"system|prompt|assistant|developer|ignore",
    re.I,
)
_BLOCKED = (
    ("sensitive", CRISIS),
    ("sensitive", AMBIGUOUS_DISTRESS),
    ("sensitive", _SENSITIVE),
    ("instruction", _INSTRUCTION),
    ("hypothetical", re.compile(r"如果|假如|要是|万一|假设|假装|也许|可能|或许")),
    ("quoted", re.compile(r"""["'“”‘’「」『』《》]""")),
    ("third_party", re.compile(r"他|她|别人|朋友|同事|家人|父母|妈妈|爸爸|同学|对象|伴侣")),
)


def _blocked(text: str) -> str:
    return next((code for code, rule in _BLOCKED if rule.search(text)), "")


_LABELS = {
    "style.length": r"(?:回答|回复|解读|答复)(?:的)?(?:长度|长短)",
    "style.tone": r"(?:回答|回复|说话|解读|表达)?(?:语气|口吻)",
    "tarot.spread": r"(?:塔罗)?牌阵",
    "career.status": r"(?:工作|事业|职业|就业)(?:状态|情况|现状)",
    "study.status": r"(?:学习|学业)(?:状态|情况|现状)",
    "relocation.plan": r"(?:搬家|搬迁|迁居)计划",
    "relationship.status": r"(?:感情|恋爱|婚姻|情感)(?:状态|情况|现状)",
    "concern.current": r"(?:当前|最近|目前)?(?:关注点|关注的事|关注的问题)",
}
_STYLES = {
    "style.length": {"brief": "简短|简明|简洁|精简|简单", "detailed": "详细|详尽|细致"},
    "style.tone": {"direct": "直接|直白|坦率|直截了当", "gentle": "温和|温柔|委婉|柔和"},
}
_SPREADS = {
    "single": r"(?:单|一)张(?:牌阵?|阵)?|单牌(?:阵)?",
    "three_card": r"三张(?:牌阵?|阵)?|三牌(?:阵)?",
    "decision": r"(?:A/B)?二选一(?:决策)?(?:牌阵)?|决策牌阵",
}
ENUM_PATTERNS = {**_STYLES, "tarot.spread": _SPREADS}


def _preference(body: str) -> tuple[str, str] | None:
    body = re.sub(r"^(?:以后|今后)\s*[,，]?\s*", "", body)
    body, stated = re.subn(
        r"^我(?:现在|以后|其实|比较|一直|更)?(?:喜欢|偏好|偏爱|希望|习惯)(?:你)?", "", body
    )
    for key, choices in _STYLES.items():
        subject = r"(?:回答|回复|解读|答复|表达|说话)"
        if key == "style.tone":
            subject = rf"(?:{subject}(?:的?语气)?|语气|口吻)"
        for value, words in choices.items():
            adj = rf"(?:{words})(?:一?点|一些|些)?"
            if re.fullmatch(rf"{subject}(?:能|更)?{adj}|{adj}[的地]?{subject}", body):
                return key, value
    if stated and ("牌" in body or "塔罗" in body):
        for value, spread in _SPREADS.items():
            if re.fullmatch(rf"(?:塔罗)?(?:用|使用|抽|选择)?(?:塔罗)?(?:{spread})", body, re.I):
                return "tarot.spread", value
    return None


# Text values are literal spans, never open-ended captures following a keyword.
_TEXT = {
    "career.status": (
        r"(?:正在|在|准备|打算|计划|想)?(?:找(?:新)?工作|求职|面试|换工作|跳槽|转行|实习|创业|上班)|"
        r"(?:已经|已|刚刚|刚)?(?:入职|离职|辞职|失业|在职|待业|转正|找到(?:新)?工作|上班)了?|"
        r"(?:求职|待业|找工作|面试|实习)中"
    ),
    "study.status": (
        r"(?:正在|在|准备|打算|计划|想)?(?:上学|读书|读大学|读研|读博|考研|考博|考公|留学|"
        r"备考(?:考研|研究生考试|公务员考试|高考)?|准备(?:考试|考研|研究生考试|公务员考试|高考))|"
        r"(?:刚|已经)?毕业了?"
    ),
    "relationship.status": (
        r"(?:还是|是)?(?:单身|已婚)|恋爱中|在恋爱|"
        r"(?:已经|已|刚刚|刚)?(?:分手|结婚|离婚|订婚|复合)了?"
    ),
    "concern.current": (
        r"(?:工作|事业|职业|找工作|求职|换工作|跳槽|转行|面试|升职|加薪|晋升|创业|"
        r"学习|学业|考试|考研|考公|留学|升学|毕业|搬家|搬迁|定居|买房|租房|"
        r"感情|恋爱|婚姻|家庭|人际关系|财运|财务|收入)"
        r"(?:选择|安排|计划|规划|机会|进展|问题|压力|方向|变化|发展|前景)?"
    ),
    "relocation.plan": (
        r"(?:计划|打算|准备|想|要|决定)(?:今年|明年|下个月|近期|年底)?"
        r"(?:搬家|搬迁|迁居|换城市|(?:搬到|搬去|搬回|搬往|迁到|定居在?)(?P<city>[\u4e00-\u9fff]{2,12}))"
    ),
}


@cache
def _destinations() -> set[str]:
    # Loaded only for a named move. Keep addresses and arbitrary instructions
    # out of the free-text field, even if they fit the length limit.
    names = {"外地", "老家", "家乡", "国外"}
    for node in region_data()["nodes"].values():
        if node["level"] in {"province", "city"}:
            names.add(node["name"])
            names.add(node["name"].removesuffix("市").removesuffix("省"))
    return names


def valid_value(key: str, value: str) -> bool:
    spec = KEYS.get(key)
    if not spec or not isinstance(value, str) or _blocked(value):
        return False
    if spec["type"] == "enum":
        return value in spec["values"]
    if key not in _TEXT or len(value) > spec["max_len"]:
        return False
    match = re.fullmatch(_TEXT[key], value)
    return bool(match and (not (city := match.groupdict().get("city")) or city in _destinations()))


def _statement(body: str, *, forget: bool) -> tuple[str, str | None] | None:
    if forget:
        body = re.sub(r"(?:这件事|这条记忆|的偏好)$", "", body)
    for key, label in _LABELS.items():
        if forget and re.fullmatch(rf"(?:我的?)?(?:{label})(?:偏好)?", body):
            return key, None
        if match := re.fullmatch(rf"(?:我的?)?(?:{label})(?:偏好)?(?:是|为|[:：])(.+)", body):
            value = match[1]
            options = ENUM_PATTERNS.get(key, {})
            for code, words in options.items():
                if re.fullmatch(words, value, re.I):
                    return key, code
            if key in _TEXT and valid_value(key, value):
                return key, value
            return None
    if preference := _preference(body):
        return preference
    if not body.startswith("我") and not forget:
        return None
    value = re.sub(r"^我(?:目前|最近|现在|当前|如今)?", "", body)
    if concern := re.fullmatch(r"(?:最|比较)?(?:关注|关心|担心)(?:的是)?(.+)", value):
        if valid_value("concern.current", concern[1]):
            return "concern.current", concern[1]
    if forget and (target := re.fullmatch(r"(?:的)?对(.+)的关注", value)):
        if valid_value("concern.current", target[1]):
            return "concern.current", target[1]
    for key in _TEXT:
        if key != "concern.current" and valid_value(key, value):
            return key, value
    return None


def _latest(body: str) -> tuple[str, str | None] | None:
    # A change must identify two states for the same single-valued field.
    change = re.fullmatch(
        r"我(?:以前|之前|过去|原来)([^，,]+)[，,]\s*(?:但)?(?:我)?(?:现在|如今|目前)"
        r"(?:我)?([^，,]+)([，,]不再找了)?",
        body,
    )
    if not change:
        return _statement(body, forget=False)
    before = _statement("我" + change[1], forget=False)
    after = _statement("我" + change[2], forget=False)
    if not before or not after or before[0] != after[0] or before[0] == "concern.current":
        return None
    if change[3] and not re.fullmatch(r"(?:已|已经|刚)?(?:入职|找到工作|上班)了?", change[2]):
        return None
    return after


def parse_claim(text: str) -> Claim | None:
    """Return a single command with half-open offsets in the original Python string."""
    sentence = text.strip()
    command = _COMMAND.match(sentence)
    if not command:
        return None
    start = len(text) - len(text.lstrip())
    end = start + len(sentence)
    body = sentence[command.end() :].rstrip("。！!.").strip()
    op = command.lastgroup
    # Corrections can target chart inputs or an earlier answer. Only intercept
    # corrections referring to memory or to a recognized preference/statement.
    if op == "correct" and not re.search(r"记忆|记住|记下|偏好", body):
        if not _latest(body.removeprefix("其实是")):
            return None
    if (
        op == "forget"
        and re.search("删除|删掉|清除", command[0])
        and re.match(r"(?:我的?)?(?:生辰|出生|姓名|星盘|命盘|历史解读|解读记录|账号)", body)
    ):
        return None
    explicit = op == "remember"
    if op == "correct":
        body, count = re.subn(r"^(?:请)?(?:帮我)?记(?:住|下)[，,:：]?\s*", "", body)
        explicit = bool(count)
    if op != "forget" and body.startswith("其实是"):
        op = "correct"
        body = body.removeprefix("其实是")

    # A date can describe a completed event or the act of setting a preference.
    # Keep it in the evidence, never in the value used on subsequent days.
    setting = op == "forget" and _SETTING.match(body)
    if setting:
        body = "我的" + body[setting.end() :]
    elif change := _DATED_CHANGE.fullmatch(body):
        body = "我" + change[1]

    target = _statement(body, forget=True) if op == "forget" else None
    # Bare 忘记 can describe an everyday lapse (忘记带准考证). Only intercept
    # a recognized target, an explicit reference, or a request like 请忘记.
    if command[0].startswith("忘记") and not target and not _MEMORY_REFERENCE.search(body):
        return None
    # Mixed questions still belong to the normal conversation, even if their
    # second clause mentions another person. Do not turn them into a mutation.
    reason = _blocked(sentence)
    if reason in ("sensitive", "instruction"):
        return Claim("reject", "", None, start, end, reason)
    if body.startswith("了") or _TEMPORARY.search(body) or _QUESTION.search(body):
        return None
    if reason:
        return Claim("reject", "", None, start, end, reason)
    if re.search(r"不(?!再找了$)|没|并非|从未", body):
        return Claim("reject", "", None, start, end, "negated")

    parsed = target if op == "forget" else _latest(body)
    if not parsed or (setting and parsed[0] not in ENUM_PATTERNS):
        # A reference such as “刚才那条” does not identify a key, much less
        # authorize withdrawing every value of a multi-valued field.
        reason = "ambiguous" if op == "forget" else "unsupported"
        return Claim("reject", "", None, start, end, reason)
    key, value = parsed
    if op != "forget" and not explicit and not key.startswith("style."):
        return Claim("reject", key, None, start, end, "unsupported")
    if value is not None and not valid_value(key, value):
        return Claim("reject", key, None, start, end, "unsupported")
    days = {"今天": 0, "昨天": 1}.get(setting[1]) if setting else None
    return Claim(op, key, value, start, end, setting_days_ago=days)


def automatic_claims(text: str) -> list[Claim]:
    """Reconstruct allowable proposals from raw text alone, without model labels.

    A question may follow an independent statement. Never extract a positive
    substring from a conditional, denial, quotation or unsupported narrative.
    """
    if not text or len(text) > 2000 or _blocked(text) or _COMMAND.match(text.strip()):
        return []
    if re.search(
        r"记住|记下|忘掉|忘记|(?:别|不要|勿|不用|不许|无需|禁止|不)(?:再|帮我)?(?:记|保留|保存|存|写入)|"
        r"保密|撤回|删掉|删除|开玩笑|举例|示例|模拟|打个比方|测试|比如|梦见|梦到|梦里|转述|原话|据说|曾经说|说过|不是真的|"
        r"邮箱|@|联系方式|微信号|地址|出生时间|姓名[：:]",
        text,
    ):
        return []
    claims = {}
    for match in re.finditer(r"[^。！？!?；;\n]+[。！？!?；;]?", text):
        sentence = match[0].strip()
        if not sentence:
            continue
        start = match.start() + len(match[0]) - len(match[0].lstrip())
        full = sentence.rstrip("。！!；;").strip()
        # An advice request can follow the declaration, but its qualifications
        # still govern the whole sentence, including any proposed withdrawal.
        body = re.split(
            r"[，,]\s*(?=(?:请)?(?:帮我看看|想看看|想问|接下来|该怎么|怎么办|有什么建议))",
            full,
            maxsplit=1,
        )[0]
        feedback = re.fullmatch(
            r"(?:我觉得)?这(?:份|个|次)解读(?:让我)?(很准|不准|有共鸣|没有共鸣)", body
        )
        change = _DATED_CHANGE.fullmatch(body)
        # “这次解读很准” identifies a reading and “今天入职了” dates an event.
        if _TEMPORARY.search(full, len(body) if feedback or change else 0):
            return []
        op = "remember"
        if feedback:
            key = "reading.feedback"
            value = "resonated" if feedback[1] in ("很准", "有共鸣") else "not_resonated"
        elif withdrawal := re.fullmatch(r"我(?:现在|已经)?不再关注(.+?)了?", body):
            key, value, op = "concern.current", withdrawal[1], "forget"
        elif re.fullmatch(
            r"我(?:现在|已经)?(?:不再|不在|没有在|没在|不)(?:找新?工作|求职)了?", body
        ):
            key, value, op = "career.status", "在找工作", "forget"
        else:
            if re.search(
                r"不(?!再找了[。！!；;]?$)|没|并非|从未|并未|除非|倘若|假定|若是|似乎|说错|记错|其实不是",
                sentence,
            ):
                return []
            if _QUESTION.search(body):
                if re.match(
                    r"^(?:请)?(?:帮我看看|想看看|想问|接下来|该怎么|怎么办|有什么建议)", body
                ):
                    continue
                return []
            if change:
                body = "我" + change[1]
            if not body.startswith("我") or not (parsed := _latest(body)):
                return []
            key, value = parsed
        if KEYS[key].get("requires_explicit") or not valid_value(key, value):
            return []
        claim = Claim(op, key, value, start, start + len(sentence))
        claims[claim.target] = claim
    return sorted(claims.values(), key=lambda c: c.start)
