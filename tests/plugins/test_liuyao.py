from itertools import product

import pytest
from pydantic import ValidationError

from plugins.liuyao.calculator import Cast, calculate


def test_all_coin_totals_and_hexagrams():
    # Independent upper/lower table in 乾兑离震巽坎艮坤 order.
    king_wen = [
        [1, 10, 13, 25, 44, 6, 33, 12],
        [43, 58, 49, 17, 28, 47, 31, 45],
        [14, 38, 30, 21, 50, 64, 56, 35],
        [34, 54, 55, 51, 32, 40, 62, 16],
        [9, 61, 37, 42, 57, 59, 53, 20],
        [5, 60, 63, 3, 48, 29, 39, 8],
        [26, 41, 22, 27, 18, 4, 52, 23],
        [11, 19, 36, 24, 46, 7, 15, 2],
    ]
    names = (
        "乾 坤 屯 蒙 需 讼 师 比 小畜 履 泰 否 同人 大有 谦 豫 随 蛊 临 观 噬嗑 贲 剥 复 无妄 大畜 颐 大过 坎 离 "
        "咸 恒 遁 大壮 晋 明夷 家人 睽 蹇 解 损 益 夬 姤 萃 升 困 井 革 鼎 震 艮 渐 归妹 丰 旅 巽 兑 涣 节 中孚 小过 既济 未济"
    ).split()

    def expected(ys):
        lower, upper = (int("".join("0" if x else "1" for x in tri), 2) for tri in (ys[:3], ys[3:]))
        return king_wen[upper][lower]

    for values in product(range(6, 10), repeat=6):
        result = calculate(Cast(method="manual", values=values))
        base = expected([v in (7, 9) for v in values])
        assert result["base"]["number"] == base
        assert names[base - 1] in result["base"]["name"]
        moving = [i for i, v in enumerate(values, 1) if v in (6, 9)]
        assert result["moving"] == moving
        if moving:
            assert result["changed"]["number"] == expected([v in (6, 7) for v in values])
        else:
            assert result["changed"] is None
        roles = [row["role"] for row in result["lines"]]
        assert abs(roles.index("世") - roles.index("应")) == 3
        assert result["calendar"] is None


def test_najia_and_calendar():
    result = calculate(Cast(method="coins", values=[9] * 6, cast_at="2024-02-10T23:40"))
    assert result["base"]["name"] == "乾为天"
    assert result["changed"]["name"] == "坤为地"
    assert result["calendar"] == {"day": "甲辰", "month": "寅", "void": "寅卯"}
    first, last = result["lines"][0], result["lines"][-1]
    assert first["spirit"] == "青龙" and first["najia"] == "子孙甲子水"
    assert first["transformed"] == "父母乙未土"
    assert last["role"] == "世" and last["najia"] == "父母壬戌土"
    assert calculate(Cast(method="manual", values=[6, 7, 7, 7, 7, 7]))["base"]["name"] == "天风姤"


@pytest.mark.parametrize(
    "values", [[7] * 5, [7] * 7, [True] * 6, [5] * 6, [10] * 6, ["6"] * 6, [7.0] * 6]
)
def test_invalid_cast(values):
    with pytest.raises(ValidationError):
        Cast(method="coins", values=values)
