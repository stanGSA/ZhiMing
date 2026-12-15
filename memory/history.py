"""Read-only snapshot rendering and per-source binding of authored text.

The only admissible computation sources are a current calculation and the
specific snapshots opened in this turn. Search hits, output_json, quoted user
questions and model interpretations never contribute calculation facts.
"""

import re
from dataclasses import dataclass

from common.input_evidence import chinese_number
from common.schemas import Reading
from memory.claims import ENUM_PATTERNS
from plugins.astro.calculator import BODY_ZH, SIGN_ZH
from plugins.astro.validation import BODY_PATTERN, aspect_assertions
from plugins.astro.validation import validate_output as check_astro
from plugins.bazi.validation import PILLAR_KEYS
from plugins.bazi.validation import validate_output as check_pillars
from plugins.name.validation import GRID, SANCAI, STROKE
from plugins.name.wuge import GRIDS
from plugins.tarot.catalogue import DECK, SPREADS
from plugins.tarot.validation import orientation_error


@dataclass(frozen=True)
class TextCheck:
    error: str | None = None
    current_text: str = ""
    refs: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def _calculations(state):
    return state.get("calculations_json") or state.get("calculations") or {}


def _daily(state):
    return _calculations(state).get("daily_result") or state.get("daily_result") or {}


def _cards(state):
    spread = state.get("tarot_json") or state.get("tarot_result") or {}
    labels = SPREADS.get(spread.get("spread"), ())
    for i, card in enumerate(spread.get("cards") or (), 1):
        pos = card.get("pos", i)
        label = card.get("label") or (labels[i - 1] if i <= len(labels) else f"第{pos}张")
        yield f"tarot:pos{pos}", pos, label, card
    if card := _daily(state).get("card"):
        yield "daily:card", 1, "每日一牌", card


_ASPECT = {
    "conjunction": "合相",
    "opposition": "对分相",
    "trine": "三分相",
    "square": "四分相",
    "sextile": "六分相",
}


def render_snapshot(state: dict) -> dict[str, str]:
    """Project a stored reading or live state to stable, record-local fact IDs."""
    result = {}
    for key, _, label, card in _cards(state):
        if card.get("name") and isinstance(card.get("reversed"), bool):
            result[key] = f"{label}：{card['name']} {'逆位' if card['reversed'] else '正位'}"
    calculations = _calculations(state)
    daily = _daily(state)
    birth = (state.get("birth_context_json") or {}).get("birth") or {}
    unknown = bool(birth.get("unknown_time"))
    bazi = calculations.get("bazi_result") or state.get("bazi_result") or daily.get("bazi") or {}
    for label, part in PILLAR_KEYS.items():
        value = (bazi.get("pillars") or {}).get(part)
        if value and not (part == "time" and (unknown or bazi.get("time_known") is False)):
            result[f"bazi:{part}_pillar"] = f"{label}柱：{value}"
    if master := bazi.get("day_master"):
        result["bazi:day_master"] = f"日主：{master}"
    if day := daily.get("day"):
        if value := day.get("pillar"):
            result["daily:day_pillar"] = f"流日：{value}"
    natal = (
        calculations.get("natal_result") or state.get("natal_result") or daily.get("natal") or {}
    )
    for planet in natal.get("planets", ()):
        body = planet["body"]
        house = planet.get("house")
        suffix = f"第{house}宫" if house and natal.get("time_known") and not unknown else ""
        result[f"astro:{body.lower()}"] = f"{BODY_ZH[body]}在{planet['sign_zh']}座{suffix}"
    for i, aspect in enumerate(natal.get("aspects", ()), 1):
        a, b = BODY_ZH[aspect["a"]], BODY_ZH[aspect["b"]]
        result[f"astro:aspect{i}"] = f"本命{a}与{b}{_ASPECT[aspect['type']]}"
    transits = calculations.get("transit_result") or state.get("transit_result") or daily
    for i, event in enumerate(transits.get("events", ()), 1):
        a, b = BODY_ZH[event["transit_body"]], BODY_ZH[event["natal_body"]]
        result[f"astro:transit{i}"] = (
            f"{event['exact_utc']} 行运{a}与本命{b}{_ASPECT[event['aspect']]}"
        )
    # A single reading can contain multiple names and sets of dream symbols.
    for key, calc in sorted(calculations.items()):
        if key.startswith("name_result:"):
            prefix = f"name:{calc['name_id']}_"
            name = calc["full_name"]
            for i, grid in enumerate(GRIDS, 1):
                result[f"{prefix}grid{i}"] = f"{name}的{grid}为{calc['grids'][grid]}"
            result[prefix + "sancai"] = f"{name}的三才为{calc['sancai']['key']}"
            for i, char in enumerate(calc["chars"], 1):
                result[f"{prefix}char{i}"] = f"{name}的{char['form']}为{char['strokes']}画"
        if key.startswith("dream_result:"):
            for i, hit in enumerate(calc["hits"], 1):
                result[f"dream:{calc['dream_id']}_symbol{i}"] = f"命中意象：{hit['key']}"
    return result


_CITATION = re.compile(r"\[(M[1-9][0-9]*(?:\.[a-z]+:[a-zA-Z0-9_]+)?)\]")
_STRAY = re.compile(r"(?<![a-zA-Z0-9])[Mm]\d|[【\[]\s*[Mm]")
_RECORD_ID = re.compile(r"(?:解读|记录)(?:\s*ID|编号)?\s*[：:#为是（(]?\s*([A-Za-z0-9_-]+)", re.I)
_USER_QUOTE = re.compile(
    r"你(?:说过|提过|告诉过我)|"
    r"你(?:上(?:一)?[次回轮]|之前|以前|曾经?|当时)(?:说|提过|提到|告诉过?我)"
)
_OLD = re.compile(
    rf"{_USER_QUOTE.pattern}|上(?:一)?[次回局轮]|那(?:一)?[次回]|最近一次|前一次|"
    r"曾经?(?:抽到|提到|说过)|历史(?:的)?(?:记录|牌面|解读|排盘)|"
    r"(?:之前|以前|先前|当时)(?=.{0,14}(?:正位|逆位|牌面|[年月日时]柱|星盘))|"
    r"(?:之前|以前|先前|当时)(?=[，,：:\s]*的?(?:你|我们?|您|曾|有|是|在|问|说|聊|提|抽|算|建议|解读|记录|牌|结果|排盘|塔罗|[年月日时]柱))"
)
_NO_RESULT = re.compile(
    r"(?:抱歉[，,])?(?:没有|未能|没能|未|没)(?:查|找|搜|检索)到(?:匹配|相关|对应)?的?"
    r"(?:历史|上次的?)?(?:记录|解读|牌面)[。！!.]?"
)
_NOW = re.compile(r"本次|这一次|这次|本轮|这一轮|此次|这回|当前(?:的)?(?:牌|解读|结果|记录)")
_SENTENCE = re.compile(r"([。！？!?\n;；]+)")
_CARD_INTRO = re.compile(
    r"^([ \t]*(?:你|您)?(?:上(?:一)?次|上回|那次)抽到的牌(?:是|为)?[：:])[ \t]*"
    r"(?:\r?\n[ \t]*)+(?=[^\r\n。！？!?；;]*\[M[1-9]\d*\.(?:tarot:pos\d+|daily:card)\])",
    re.MULTILINE,
)
_GZ = re.compile(r"(?<!自)[甲乙丙丁戊己庚辛壬癸][子丑寅卯辰巳午未申酉戌亥]")
_PILLAR = re.compile(r"[年月日时]柱")
_FLOW = re.compile(r"流[年月日时期]|候选|大运|今年|明年|去年|今天|今日|明天|昨天|\d{4}年")
_CARD = re.compile("|".join(re.escape(name) for _, name in DECK))
_ORIENTATION = re.compile(r"([正逆])位|[（(【\[]([正逆])[）)】\]]")
_POSITION = re.compile(
    r"(?:第\s*([一二两三四五六七八九十\d]{1,3})\s*(?:张|个?牌?位|个位置)|"
    r"(?:牌位|位置|pos)\s*[：:]?\s*([一二两三四五六七八九十\d]{1,3})|"
    r"([一二两三四五六七八九十\d]{1,3})号(?:位|牌))",
    re.I,
)
_LABEL = re.compile(
    rf"(过去|现在|未来|现状|当下提示|选[择项]?[AB]|每日一牌)"
    rf"(?=牌|位|[：:（(]|(?:的?是|为|抽到|的)?[「【《]?(?:{_CARD.pattern}))",
    re.I,
)
_ASTRO = re.compile(
    rf"(?:{'|'.join(SIGN_ZH)})座|第?[零一二三四五六七八九十\d]+宫|"
    rf"(?:{BODY_PATTERN}).{{0,8}}(?:{'|'.join(SIGN_ZH)})"
)
_CARD_CUE = re.compile(r"牌|塔罗|抽到|抽中|抽出|翻到|翻出|[正逆]位")
_BAZI_CUE = re.compile(r"日主(?![题要持])|流[年月日时][：:]")
_FORMAT = re.compile(r"[\s*~\x60\u200b-\u200f\ufeff]")

_NEED_SOURCE = "涉及历史或计算事实，请先 recall 定位、peek_reading 查看原记录，事实后紧跟 [M1.tarot:pos1] 这样的实际引用。"
_SPLIT = "无法区分新旧事实。请按“上次”和“这次”分句，每条历史事实后紧跟对应的事实级引用。"
_WRONG_CARD = "牌名、正逆位或牌位与该来源的牌面不符，请核对引用的具体位置。"
_WRONG_PILLAR = "八字柱位或干支与引用的事实不符，请核对柱名和取值。"
_USER_ONLY = "用户原话不能从历史解读或模型建议推断。请引用有对应证据的记忆，或删去该归因。"


def _card_claim(text: str) -> bool:
    # 力量、世界、节制 etc. have ordinary uses. A name on its own, a full
    # minor-arcana name, or a draw/position/orientation indicator disambiguates.
    text = _FORMAT.sub("", text)
    if _ORIENTATION.search(text) or re.search(r"抽[到中出]了?[的为是]?[：:]?[^，,。？！]", text):
        return True
    for match in _CARD.finditer(text):
        name = match[0]
        if (
            name.startswith(("权杖", "星币", "宝剑", "圣杯"))
            or _CARD_CUE.search(text)
            or _LABEL.search(text)
            or _POSITION.search(text)
            or re.search(r"[「【《]\s*$", text[: match.start()])
            or text.strip(" 。！") == name
            or re.search(r"(?:上次|之前|那次|这次|本次|是|为|有)[：:]?$", text[: match.start()])
        ):
            return True
    return False


def _other_claim(text):
    return (
        any(pattern.search(text) for pattern in (_ASTRO, GRID, SANCAI, STROKE))
        or any(aspect_assertions(text))
        or "命中意象" in text
    )


def _calculation(text):
    return (
        _card_claim(text)
        or _GZ.search(text)
        or _PILLAR.search(text)
        or _BAZI_CUE.search(text)
        or _other_claim(text)
    )


def card_positions(text: str) -> set[int]:
    """Read the same numbered positions in the user's question and the answer."""
    return {chinese_number(next(filter(bool, m.groups()))) for m in _POSITION.finditer(text)}


def _card_error(text, entry):
    _, pos, label, card = entry
    text = _FORMAT.sub("", text)
    name = card["name"]
    wanted = "逆位" if card["reversed"] else "正位"
    if name not in text or set(_CARD.findall(text)) != {name}:
        return _WRONG_CARD
    if orientation_error(text, name, {wanted}) or any(
        (a or b) != wanted[0] for a, b in _ORIENTATION.findall(text)
    ):
        return _WRONG_CARD
    if card_positions(text) - {pos}:
        return _WRONG_CARD
    for actual in _LABEL.findall(text):
        actual = actual.upper().replace("选择", "选").replace("选项", "选")
        if actual != label.replace(" ", ""):
            return _WRONG_CARD
    return None


def _fact_error(text: str, state: dict, fact_id: str) -> str | None:
    fact = render_snapshot(state).get(fact_id)
    if not fact:
        return "该事实编号不属于指定记录，请照抄 peek_reading 返回的引用。"
    if re.search(r"不是|并非|没有抽到|没抽到|不为", text):
        return _SPLIT
    if fact_id.startswith("tarot:") or fact_id == "daily:card":
        if _GZ.search(text) or _PILLAR.search(text) or _BAZI_CUE.search(text) or _other_claim(text):
            return _SPLIT
        return _card_error(text, next(c for c in _cards(state) if c[0] == fact_id))
    if fact_id.startswith("bazi:") and fact_id.endswith("_pillar"):
        text = _FORMAT.sub("", text)
        label, value = fact.split("：")
        if (
            set(_GZ.findall(text)) != {value}
            or set(_PILLAR.findall(text)) - {label}
            or _FLOW.search(text)
            or _BAZI_CUE.search(text)
            or _card_claim(text)
            or _other_claim(text)
        ):
            return _WRONG_PILLAR
        return None
    # For other systems require the exact code-produced assertion; a match on
    # the same planet/name/symbol elsewhere in the snapshot is insufficient.
    if not re.search(re.escape(fact) + r"(?!\d)", text) or _calculation(text.replace(fact, "")):
        return "该引用与陈述不符，请逐字引用 peek_reading 中对应的单条计算事实。"
    return None


def _current_error(text: str, current: dict, *, plain: bool, opened: bool):
    if plain and (not opened or not current) and _calculation(text):
        return _NEED_SOURCE
    astro = _ASTRO.search(text) or any(aspect_assertions(text))
    if astro:
        reading = Reading.model_construct(question_type="trait", summary=text)
        if check_astro(reading, {**current, **_calculations(current)}):
            return "该星盘事实与当前记录不符，请核对来源。"
    if plain and any(p.search(text) for p in (GRID, SANCAI, STROKE, _BAZI_CUE)):
        # A text answer has no structured evidence binding to a specific name.
        if not any(fact in text for fact in render_snapshot(current).values()):
            return _NEED_SOURCE
    if _card_claim(text) and (not astro or _CARD_CUE.search(text)):
        names = _CARD.findall(text)
        if not names:
            return _SPLIT
        cards = list(_cards(current))
        if len(set(names)) == 1:
            if not any(not _card_error(text, card) for card in cards):
                return _WRONG_CARD
        else:
            for piece in re.split(r"[，,、]", text):
                if _card_claim(piece) and not any(not _card_error(piece, card) for card in cards):
                    return _SPLIT
    if _GZ.search(text):
        text = re.sub(r"[「」【】《》“”]", "", _FORMAT.sub("", text)).replace("=", "为")
        reading = Reading.model_construct(question_type="trait", summary=text)
        state = {**current, **_calculations(current), "output_warnings": []}
        if check_pillars(reading, state):
            return _WRONG_PILLAR
    return None


def _parts(sentence: str):
    """Split at explicit source transitions, then bind postfix citations individually."""
    markers = sorted(
        [(m.start(), "old") for m in _OLD.finditer(sentence)]
        + [(m.start(), "now") for m in _NOW.finditer(sentence)]
    )
    start, source = 0, None
    for pos, new in markers:
        if (
            source != new
            and pos
            and (source or _CITATION.search(sentence[:pos]) or _calculation(sentence[:pos]))
        ):
            yield sentence[start:pos], source
            start = pos
        source = new
    yield sentence[start:], source


def _claims(part):
    start = 0
    refs = list(_CITATION.finditer(part))
    if not refs:
        yield part, None
    for i, match in enumerate(refs):
        end = match.end() if i + 1 < len(refs) else len(part)
        yield part[start : match.start()] + part[match.end() : end], match[1]
        start = end


def validate_text(
    text: str, current: dict, sources: dict[str, dict], *, plain=False, locators=None
) -> TextCheck:
    """Check one public field. Only current_text goes to current calculation validators.

    Keep safety, style and policy checks on the original field. Caller owns
    authorization, turn-local M mapping and accounting after successful output.
    """
    followup = current.get("response_mode") == "followup"
    opened = bool(sources) or followup
    if _NO_RESULT.fullmatch(text.strip()):
        return TextCheck(current_text=text)
    if _STRAY.search(_CITATION.sub("", text)):
        return TextCheck("记忆引用格式无效，请照抄 [M编号.事实ID]，勿自行编写编号。")
    if not (
        plain or _OLD.search(text) or _CITATION.search(text) or sources or _RECORD_ID.search(text)
    ):
        return TextCheck(current_text=text)
    kept, refs, warnings = [], [], []
    # A heading like “你上次抽到的牌是：” introduces the next cited line.
    # Keep its historical source marker and validate the entire claim together.
    text = _CARD_INTRO.sub(r"\1", text)
    for sentence in _SENTENCE.split(text):
        if not sentence:
            continue
        if (
            _NOW.search(sentence)
            and _OLD.search(sentence)
            and re.search(r"都(?:是|抽|为)|同样是|均为|分别", sentence)
            and _calculation(sentence)
        ):
            return TextCheck(_SPLIT)
        for part, source in _parts(sentence):
            for claim, ref in _claims(part):
                if _USER_QUOTE.search(claim) and not ref:
                    return TextCheck(_USER_ONLY)
                if not ref:
                    if any(
                        m[1] != current.get("active_reading_id")
                        for m in _RECORD_ID.finditer(claim)
                        if not m[1].isdecimal() or re.search("ID|编号", m[0], re.I)
                    ):
                        return TextCheck("记录编号必须和本句所引用的解读一致。")
                    if source == "old" and not followup:
                        if not sources or _calculation(claim) or _RECORD_ID.search(claim):
                            return TextCheck(_NEED_SOURCE)
                        if not re.search("当时|当初|曾建议|原解读", claim):
                            warnings.append("引用历史解释时宜注明是当时的说法")
                    error = _current_error(claim, current, plain=plain, opened=opened)
                    if error:
                        return TextCheck(error)
                    kept.append(claim)
                    continue
                alias, _, fact_id = ref.partition(".")
                state = sources.get(alias)
                locator = (locators or {}).get(alias, {})
                if _USER_QUOTE.search(claim) and locator.get("kind") != "fact":
                    return TextCheck(_USER_ONLY)
                if not state and locator.get("kind") != "fact":
                    return TextCheck(
                        "该 M 编号未查看原记录，摘要和检索结果不能直接引用。请先 peek_reading。"
                    )
                if any(
                    not state or m[1] != state.get("reading_id") for m in _RECORD_ID.finditer(claim)
                ):
                    return TextCheck("记录编号与该 M 引用不一致。")
                if fact_id:
                    if not state:
                        return TextCheck(_NEED_SOURCE)
                    if source == "now":
                        return TextCheck(_SPLIT)
                    error = _fact_error(claim, state, fact_id)
                    if error:
                        return TextCheck(error)
                else:
                    if _calculation(claim):
                        return TextCheck(_NEED_SOURCE)
                    if locator.get("kind") == "fact":
                        key, value = locator.get("key"), locator.get("value")
                        phrase = ENUM_PATTERNS.get(key, {}).get(value)
                        if not value or not (
                            value in claim or (phrase and re.search(phrase, claim, re.I))
                        ):
                            return TextCheck(_USER_ONLY)
                        if re.search(
                            r"(?:没[有在]?|不再?|并非)(?:喜欢|偏好)?\s*(?:"
                            + (phrase or re.escape(value))
                            + r")",
                            claim,
                        ):
                            return TextCheck(_USER_ONLY)
                    if state and not re.search("当时|当初|曾建议|原解读", claim):
                        warnings.append("引用历史解释时宜注明是当时的说法")
                    kept.append(claim)
                refs.append(ref)
    return TextCheck(
        None, "".join(kept), tuple(dict.fromkeys(refs)), tuple(dict.fromkeys(warnings))
    )
