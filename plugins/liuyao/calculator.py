"""三钱法。六个值及各爻均从下往上，初爻为最低位，阳为 1。"""

from datetime import datetime
from typing import Annotated, Literal

from lunar_python import Solar
from pydantic import BaseModel, ConfigDict, Field, field_validator

TRIGRAMS = "坤震坎兑艮离巽乾"
IMAGES = "地雷水泽山火风天"
ELEMENTS = "土木水金土火木金"
POSITIONS = ("初爻", "二爻", "三爻", "四爻", "五爻", "上爻")
KINDS = ("老阴", "少阳", "少阴", "老阳")

# 文王卦序。前两字为上、下卦之象。提示是自写的反思线索，非经文或吉凶断语。
HEXAGRAMS = [
    ("乾为天", "主动开局，也给自己留出余力"),
    ("坤为地", "先接住眼前的需要，再安排下一步"),
    ("水雷屯", "开头的困难可能来自准备不足"),
    ("山水蒙", "把还不懂的地方问清楚"),
    ("水天需", "等待条件成熟时仍有准备可做"),
    ("天水讼", "先明确分歧，避免把讨论变成争胜"),
    ("地水师", "让分工和纪律帮助大家协作"),
    ("水地比", "看彼此的目标是否相近"),
    ("风天小畜", "用小的积累换取主动"),
    ("天泽履", "试探边界时注意分寸"),
    ("地天泰", "趁沟通顺畅把共识落实下来"),
    ("天地否", "先找出信息卡在哪里"),
    ("天火同人", "从共同目标出发寻找伙伴"),
    ("火天大有", "把已有资源用在最需要的地方"),
    ("地山谦", "给不同意见留出位置"),
    ("雷地豫", "把一时的热情变成具体安排"),
    ("泽雷随", "观察变化再调整节奏"),
    ("山风蛊", "找到反复出问题的旧习惯"),
    ("地泽临", "走近现场，听直接相关的人怎么说"),
    ("风地观", "换个位置观察事情的全貌"),
    ("火雷噬嗑", "先处理挡在中间的具体障碍"),
    ("山火贲", "表达要清楚，内容也要经得起追问"),
    ("山地剥", "减少消耗，保护赖以继续的基础"),
    ("地雷复", "从最初的目标重新找方向"),
    ("天雷无妄", "按已知事实行动，少猜别人的动机"),
    ("山天大畜", "先积累能力，再承担更大的任务"),
    ("山雷颐", "看看哪些投入在持续滋养你"),
    ("泽风大过", "检查负担是否集中在一个人身上"),
    ("坎为水", "面对反复的难处，先安排退路"),
    ("离为火", "辨清自己依赖的条件"),
    ("泽山咸", "留意双方真实的回应"),
    ("雷风恒", "找一个能长期维持的节奏"),
    ("天山遁", "暂退一步，保留选择余地"),
    ("雷天大壮", "有力量时更要确认行动边界"),
    ("火地晋", "把已有进展展示给相关的人"),
    ("地火明夷", "条件不利时先保存实力"),
    ("风火家人", "把亲近关系里的责任说清楚"),
    ("火泽睽", "容许差异，先谈能够合作的部分"),
    ("水山蹇", "遇阻时试试绕行或求助"),
    ("雷水解", "先松开最紧的一处约束"),
    ("山泽损", "放下一项次要目标"),
    ("风雷益", "寻找双方都能受益的投入"),
    ("泽天夬", "把需要决定的部分说清楚"),
    ("天风姤", "面对突然出现的机会先辨别条件"),
    ("泽地萃", "把分散的人和资源聚到一起"),
    ("地风升", "把下一步放在已有积累之上"),
    ("泽水困", "资源受限时优先照顾基本需要"),
    ("水风井", "找到稳定且可重复使用的支持"),
    ("泽火革", "改变做法前先取得必要共识"),
    ("火风鼎", "重新组合现有资源，试出新的做法"),
    ("震为雷", "突发变化后先稳住节奏"),
    ("艮为山", "知道在哪里停下来"),
    ("风山渐", "按次序推进，给适应留时间"),
    ("雷泽归妹", "先确认关系和承诺是否对等"),
    ("雷火丰", "趁条件充足时考虑后续安排"),
    ("火山旅", "处在陌生环境里先熟悉规则"),
    ("巽为风", "用持续而温和的沟通推动变化"),
    ("兑为泽", "通过坦诚交流理解彼此期待"),
    ("风水涣", "先疏通隔阂，重新聚拢注意力"),
    ("水泽节", "明确时间和精力的限度"),
    ("风泽中孚", "用可以兑现的小承诺建立信任"),
    ("雷山小过", "从容易忽略的细节着手"),
    ("水火既济", "事情初步落实后仍要检查收尾"),
    ("火水未济", "离完成还有一步，先核对衔接处"),
]


def _code(name):
    if name[1] == "为":
        return TRIGRAMS.index(name[0]) * 9
    return IMAGES.index(name[0]) * 8 + IMAGES.index(name[1])


BY_CODE = {
    _code(name): dict(number=i, name=name, hint=hint) for i, (name, hint) in enumerate(HEXAGRAMS, 1)
}
# 八宫依次为本宫、一至五世、游魂、归魂。游魂退四，归魂内卦复原。
PALACES = {
    (trigram * 9) ^ mask: (trigram, seat)
    for trigram in range(8)
    for mask, seat in zip((0, 1, 3, 7, 15, 31, 23, 16), (6, 1, 2, 3, 4, 5, 4, 3), strict=True)
}
BRANCHES = "子丑寅卯辰巳午未申酉戌亥"
BRANCH_ELEMENTS = "水土木木土火火土金金土水"
CYCLE = "木火土金水"
SPIRITS = ("青龙", "朱雀", "勾陈", "螣蛇", "白虎", "玄武")


class Cast(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["coins", "manual"]
    values: list[Annotated[int, Field(strict=True, ge=6, le=9)]] = Field(min_length=6, max_length=6)
    # Local civil time in Asia/Shanghai. An undated paper cast stays undated.
    cast_at: str | None = Field(default=None, pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d$")

    @field_validator("cast_at")
    @classmethod
    def valid_time(cls, value):
        if value is not None and not 1901 <= datetime.fromisoformat(value).year <= 2099:
            raise ValueError("起卦时间限 1901 至 2099 年")
        return value


def hexagram(code):
    return {**BY_CODE[code], "upper": TRIGRAMS[code >> 3], "lower": TRIGRAMS[code & 7]}


def najia(code, i, palace):
    """变爻仍以本卦宫五行定六亲。"""
    trigram = code >> 3 if i >= 3 else code & 7
    stem = ("癸庚戊丁丙己辛壬" if i >= 3 else "乙庚戊丁丙己辛甲")[trigram]
    start = BRANCHES.index("未子寅巳辰卯丑子"[trigram])
    step = 2 if TRIGRAMS[trigram] in "乾震坎艮" else -2
    branch = (start + step * i) % 12
    element = BRANCH_ELEMENTS[branch]
    distance = (CYCLE.index(element) - CYCLE.index(ELEMENTS[palace])) % 5
    relation = ("兄弟", "子孙", "妻财", "官鬼", "父母")[distance]
    return relation + stem + BRANCHES[branch] + element


def calculate(cast: Cast) -> dict:
    code = sum((value % 2) << i for i, value in enumerate(cast.values))
    moving = [i for i, value in enumerate(cast.values) if value in (6, 9)]
    changed = code ^ sum(1 << i for i in moving)
    palace, seat = PALACES[code]
    calendar = None
    if cast.cast_at:
        t = datetime.fromisoformat(cast.cast_at)
        lunar = Solar.fromYmdHms(t.year, t.month, t.day, t.hour, t.minute, 0).getLunar()
        day = lunar.getDayInGanZhi()
        calendar = dict(month=lunar.getMonthZhiExact(), day=day, void=lunar.getDayXunKong())
        first = "0011234455"["甲乙丙丁戊己庚辛壬癸".index(day[0])]
    lines = []
    for i, value in enumerate(cast.values):
        lines.append(
            dict(
                label=POSITIONS[i],
                value=value,
                kind=KINDS[value - 6],
                yang=bool(value % 2),
                moving=i in moving,
                after_yang=bool(changed & (1 << i)),
                role="世" if i + 1 == seat else "应" if abs(i + 1 - seat) == 3 else "",
                najia=najia(code, i, palace),
                transformed=najia(changed, i, palace) if i in moving else "",
                spirit=SPIRITS[(int(first) + i) % 6] if calendar else "",
            )
        )
    base = hexagram(code)
    after = hexagram(changed) if moving else None
    names = "、".join(POSITIONS[i] for i in moving)
    fact = f"本卦为{base['name']}（第{base['number']}卦），"
    fact += (
        f"{names}动，变卦为{after['name']}（第{after['number']}卦）。"
        if moving
        else "六爻皆静，无变卦。"
    )
    palace_name = TRIGRAMS[palace] + "宫" + ELEMENTS[palace]
    detail = "自下而上：" + "，".join(f"{r['label']}{r['value']}{r['kind']}" for r in lines)
    detail += f"。{palace_name}，世在{POSITIONS[seat - 1]}，应在{POSITIONS[(seat + 2) % 6]}。"
    key = "liuyao:" + "".join(map(str, cast.values))
    return dict(
        **cast.model_dump(),
        base=base,
        changed=after,
        moving=[i + 1 for i in moving],
        palace=palace_name,
        calendar=calendar,
        lines=lines,
        evidence=[dict(ref_id=key + ":hex", fact=fact), dict(ref_id=key + ":lines", fact=detail)],
    )
