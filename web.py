"""Local browser interface. Run with .venv/Scripts/python.exe web.py."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from datetime import date as CalendarDate
from functools import lru_cache
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import yaml
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from lunar_python import Lunar, LunarYear, Solar
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import MEMORY_NOTE, ROOT, Runtime, create_runtime, memory_note
from common.birth_sampling import (
    TimePeriod,
    is_valid_clock_minute,
    period_label,
    redact_sampled_time_text,
    sample_birth_time,
    sanitize_chart_for_client,
    sanitize_export_for_client,
    sanitize_reading_for_client,
)
from common.regions import region_options, selected_region
from common.schemas import ReadInput
from common.time_utils import NeedsInput
from harness.failures import failure
from harness.metering import ConcurrencyGate, MeteredModel, QuotaExceeded, SiteLimited
from harness.progress import progress_label
from harness.trace import Tracer
from memory.accounts import (
    AccountError,
    AccountStore,
    check_email,
    check_password,
    dummy_verify,
    email_key,
    hash_password,
    token_digest,
    verify_password,
)
from memory.billing import (
    AfdianClient,
    AfdianConfig,
    AfdianService,
    BillingError,
    BillingStore,
)
from memory.quota_requests import QuotaRequests
from memory.store import Store
from ops.admin import SESSION_CAPACITY, AdminContext, SessionSettings, parse_admin_ids
from ops.admin import install as install_admin
from ops.probe import ProbeService
from ops.replies import ReplyFeed
from plugins.astro.calculator import SIGN_ZH, SIGNS, julian, natal_chart, position
from plugins.bazi.calculator import GAN, GAN_WX, WX, compute_bazi, ten_god
from plugins.direct import birth_inputs
from plugins.liuyao import Cast, calculate, prepare
from plugins.name.strokes import UnihanMissing
from plugins.name.tools import HAN
from plugins.name.wuge import analyze, element
from plugins.tarot.draw import valid_picks

STATIC = Path(__file__).with_name("web_static")
EVALUATION_PROGRESS = Path("reports/p1/codego-v4/web-progress.json")
COOKIE = "zhiming_session"
DEVICE_COOKIE = "zhiming_device"
# Cookie and record lifetimes are independent of the much shorter runtime cache.
MAX_IDLE = 12 * 3600
# An account's login lasts this long after its last use; its records stay until deleted.
ACCOUNT_IDLE = 30 * 24 * 3600


@dataclass(frozen=True)
class SessionPool:
    limit: int
    idle_s: int
    pressure_idle_s: int

    @property
    def high_water(self):
        return self.limit - self.limit // 8

    def settings(self):
        return {
            "limit": self.limit,
            "idle_minutes": self.idle_s // 60,
            "pressure_idle_minutes": self.pressure_idle_s // 60,
        }


# Preserve the original 64-root memory budget. Each account (all browsers and
# feature pages combined) occupies one slot, independent of the guest pool.
GUEST_POOL = SessionPool(24, 15 * 60, 5 * 60)
ACCOUNT_POOL = SessionPool(40, 60 * 60, 15 * 60)


@dataclass
class IdleSession:
    """Small resume hints only. Never retain a runtime, transcript or credentials."""

    user_id: str
    views: dict[str, tuple[str, int]]
    safety_pending: bool
    touched: float


# Each consultation has its own page; "/" is the entrance (login) page.
PAGES = {
    "ask": "ask.html",
    "bazi": "bazi.html",
    "astro": "astro.html",
    "tarot": "tarot.html",
    "liuyao": "liuyao.html",
    "name": "name.html",
    "dream": "dream.html",
    "daily": "daily.html",
}
SYSTEM_LABELS = {
    "bazi": "八字",
    "astro": "西方占星",
    "tarot": "塔罗",
    "liuyao": "六爻问事",
    "name": "姓名五格",
    "dream": "解梦",
    "daily": "每日运势",
}
# Only these consultations use the birth form; tarot, liuyao, dreams and names never receive it.
BIRTH_SYSTEMS = ("auto", "bazi", "astro", "daily")
DEMO_UNSUPPORTED = {
    "name": "离线演示不调用模型，姓名解读需切换真实模型。五格笔画与三才可在上方点「推演」直接计算。",
    "dream": "离线演示不调用模型，解梦需切换真实模型后再试。你的梦境描述已保留在对话中。",
    "daily": "离线演示不调用模型，今日运势解读需切换真实模型。上方的流日干支与十神由历法直接计算，可先参考。",
}
WEEKDAYS = "一二三四五六日"
logger = logging.getLogger(__name__)


class BirthInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: CalendarDate | None = None
    time: str = ""
    unknown_time: bool = False
    time_period: TimePeriod = ""
    place: str = Field(default="", max_length=100)
    gender: Literal["", "male", "female"] = ""
    location_id: str = Field(default="", max_length=30)
    clock_tz: Literal["", "Asia/Shanghai", "Asia/Urumqi"] = ""
    true_solar_time: bool = False
    zishi_rule: Literal["next_day", "same_day"] = "next_day"

    @field_validator("date")
    @classmethod
    def valid_date(cls, value):
        if (
            value
            and not CalendarDate(1850, 1, 1)
            <= value
            <= datetime.now(ZoneInfo("Asia/Shanghai")).date()
        ):
            raise ValueError("请输入有效的出生日期")
        return value

    @field_validator("time")
    @classmethod
    def valid_time(cls, value):
        if value:
            value = datetime.strptime(value, "%H:%M").strftime("%H:%M")
        return value

    @model_validator(mode="after")
    def consistent(self):
        self.place = self.place.strip()
        if self.time and not self.date:
            raise ValueError("填写出生时刻前请先填写日期")
        if self.unknown_time:
            self.time = ""
            if not self.time_period:
                self.time_period = "unknown"
        elif self.date and not self.time:
            # No clock time entered and checkbox left off -> treat as "完全不记得".
            self.unknown_time = True
            self.time_period = self.time_period or "unknown"
        else:
            self.time_period = ""
        if self.location_id:
            location = selected_region(self.location_id)
            self.place = location["display_name"]
            if self.clock_tz and location["tz"] != "Asia/Urumqi":
                raise ValueError("此地点无需指定新疆钟表时间制")
        return self

    def canonical(self):
        values = self.model_dump(mode="json")
        if self.date and not self.time:
            values["unknown_time"] = True
            values["time_period"] = self.time_period or "unknown"
        else:
            values["unknown_time"] = False
            values["time_period"] = ""
        return values

    def _evidence_parts(self, *, public: bool = False) -> list[str]:
        parts = []
        if self.date:
            parts.append(f"我的出生日期是公历 {self.date.isoformat()}")
            if self.time:
                # Keep the date and its clock time in the same sentence: the evidence
                # parser deliberately refuses to associate a later sentence's time.
                parts[-1] += f" {self.time}（出生时间确定）"
            elif public:
                parts[-1] += f" {period_label(self.time_period)}"
            else:
                parts.append("出生时间不确定，请不要假定出生时刻")
        if self.place.strip():
            parts.append(f"出生地点是{self.place.strip()}")
        if self.gender:
            parts.append("性别为" + {"male": "男", "female": "女"}[self.gender])
        if self.location_id:
            location = selected_region(self.location_id)
            parts.append(
                f"我选择的地点编号为{location['location_id']}，经度{location['lon']}，纬度{location['lat']}"
            )
            if location["tz"] == "Asia/Urumqi" and not self.clock_tz:
                parts.append("出生钟表采用北京时间还是新疆时间尚未确认，请先问我")
            else:
                parts.append(f"出生钟表时区为{self.clock_tz or location['tz']}")
            parts.append("使用真太阳时" if self.true_solar_time else "不用真太阳时")
            parts.append("23点换日" if self.zishi_rule == "next_day" else "0点换日")
        return parts

    def evidence(self) -> str:
        return "；".join(self._evidence_parts(public=False))

    def public_evidence(self) -> str:
        return "；".join(self._evidence_parts(public=True))

    def chart(self, system):
        if not self.date or not self.location_id:
            raise NeedsInput("missing_birth", "请先填写公历出生日期，并逐级选择出生地点。")
        location = selected_region(self.location_id)
        inputs = birth_inputs(
            self.date.isoformat() + ("T" + self.time if self.time else ""),
            bool(self.time) and not self.unknown_time,
            location,
            self.clock_tz,
        )
        if system == "bazi":
            inputs.pop("lat")
            result = compute_bazi(
                **inputs,
                gender=self.gender or None,
                true_solar_time=self.true_solar_time,
                zishi_rule=self.zishi_rule,
            )
        else:
            result = natal_chart(**inputs)
        return dict(
            system=system, result=result, location=location, birth=self.model_dump(mode="json")
        )


SystemName = Literal["auto", "bazi", "astro", "tarot", "name", "dream", "daily", "liuyao"]


class ReplyReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=r"^[0-9a-f]{12}$")
    receipt: str = Field(pattern=r"^[A-Za-z0-9_-]{32}$")
    result: Literal["shown", "stale", "render_error"]


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=4000)
    system: SystemName = "auto"
    reading_id: str | None = Field(default=None, min_length=1, max_length=80)
    birth: BirthInfo = Field(default_factory=BirthInfo)
    expected_birth_version: int | None = Field(default=None, ge=0)
    spread: Literal["single", "three_card", "decision"] = "three_card"
    cast: Cast | None = None
    # Positions (0-77) chosen from the face-down deck on the tarot page, in spread order.
    picks: list[int] | None = Field(default=None, max_length=3)

    @field_validator("message")
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError("请先写下你的问题")
        return value.strip()

    @model_validator(mode="after")
    def validate_choices(self):
        if self.system == "liuyao":
            if self.cast and self.reading_id:
                raise ValueError("追问只需指定原解读，不能更换六爻")
        elif self.cast is not None:
            raise ValueError("仅六爻问事支持起卦")
        if self.picks is not None and (
            self.system != "tarot" or not valid_picks(self.picks, self.spread)
        ):
            raise ValueError("所选的牌与牌阵不符，请重新选牌")
        return self


class OutcomeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(max_length=2000)
    previous: str = Field(max_length=2000)


class NewInput(BaseModel):
    provider: Literal["configured", "demo"] = "configured"
    system: SystemName = "auto"


class ChartInput(BaseModel):
    system: Literal["bazi", "astro"]
    birth: BirthInfo
    expected_birth_version: int | None = Field(default=None, ge=0)


class NameQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    surname: str = Field(min_length=1, max_length=2)
    given: str = Field(min_length=1, max_length=3)
    forms: dict[str, str] = Field(default_factory=dict, max_length=5)

    @field_validator("surname", "given", mode="before")
    @classmethod
    def trimmed(cls, value):
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def han_only(self):
        full = self.surname + self.given
        if not re.fullmatch(f"{HAN}+", full):
            raise ValueError("姓名只能包含汉字")
        for char, form in self.forms.items():
            if char not in full or not re.fullmatch(HAN, form):
                raise ValueError("写法确认只能针对本名中的字，且为单个汉字")
        return self


class AlmanacInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: CalendarDate | None = None
    birth: BirthInfo = Field(default_factory=BirthInfo)

    @field_validator("date")
    @classmethod
    def supported(cls, value):
        if value and not CalendarDate(1901, 1, 1) <= value <= CalendarDate(2099, 12, 31):
            raise ValueError("请选择 1901 至 2099 年之间的日期")
        return value


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=256)
    # Move this browser's guest records into the account instead of deleting them.
    keep_guest_records: bool = False


class Registration(Credentials):
    accept_privacy: bool = False


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


class PasswordConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=256)


class QuotaRequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source: Literal["github", "feedback"]
    github_login: str = Field(default="", max_length=39)
    fork_url: str = Field(default="", max_length=170)
    message: str = Field(default="", max_length=800)
    revision: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def validate_source(self):
        if self.source == "github":
            if not re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", self.github_login):
                raise ValueError("请填写有效的 GitHub 用户名。")
            if self.fork_url:
                link = re.fullmatch(
                    r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]{1,100})/?",
                    self.fork_url,
                    flags=re.IGNORECASE | re.ASCII,
                )
                if (
                    link is None
                    or link[1].lower() != self.github_login.lower()
                    or link[2] in (".", "..")
                    or (link[1].lower(), link[2].lower()) == ("stangsa", "zhiming")
                ):
                    raise ValueError("请填写你自己的 GitHub Fork 仓库链接。")
                self.fork_url = f"https://github.com/{link[1]}/{link[2]}"
        elif self.github_login or self.fork_url or len(self.message) < 12:
            raise ValueError("请用至少 12 个字描述一次具体的使用体验。")
        return self


class AfdianCheckoutInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_key: Literal["tip", "plus", "pro"]


class AfdianClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    out_trade_no: str = Field(min_length=8, max_length=64)


# Every error the browser receives has the shape {"detail": {"code": ..., "message": ...}}.
STATUS_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    422: "invalid_input",
    429: "rate_limited",
    503: "unavailable",
}
STATUS_MESSAGES = {
    404: "找不到请求的内容。",
    405: "不支持这种请求方式。",
}
FIELD_LABELS = {
    "message": "问题",
    "date": "日期",
    "time": "时间",
    "time_period": "出生时段",
    "place": "出生地点",
    "location_id": "出生地点",
    "gender": "性别",
    "surname": "姓",
    "given": "名",
    "system": "功能",
    "spread": "牌阵",
    "picks": "所选的牌",
    "cast_at": "起卦时间",
    "values": "六爻爻值",
    "note": "事后记录",
    "provider": "体验模式",
    "email": "邮箱",
    "password": "密码",
    "current_password": "当前密码",
    "new_password": "新密码",
    "q": "搜索词",
}


HAN_TEXT = re.compile(r"[\u4e00-\u9fff]")


def problem(status: int, code: str, message: str, headers=None, **extra) -> JSONResponse:
    return JSONResponse(
        {"detail": {"code": code, "message": message, **extra}},
        status_code=status,
        headers={"Cache-Control": "no-store", **(headers or {})},
    )


def readable_error(error: dict) -> str:
    """One validation error in plain Chinese; model validators already speak Chinese."""
    kind, context = error.get("type", ""), error.get("ctx") or {}
    names = [str(part) for part in error.get("loc", ()) if isinstance(part, str)]
    label = next((FIELD_LABELS[name] for name in reversed(names) if name in FIELD_LABELS), "")
    if kind == "value_error":
        text = str(error.get("msg", "")).removeprefix("Value error, ")
        if HAN_TEXT.search(text):
            return text
        return f"{label or '填写的内容'}格式不正确。"
    if kind == "string_too_short":
        minimum = context.get("min_length", 1)
        reason = "不能为空" if minimum <= 1 else f"至少需要 {minimum} 个字符"
    elif kind == "string_too_long":
        reason = f"过长（最多 {context.get('max_length')} 个字符）"
    else:
        reason = {
            "missing": "缺少必填项",
            "too_long": "项目过多",
            "too_short": "项目过少",
            "literal_error": "选项无效",
            "enum": "选项无效",
            "extra_forbidden": "包含不支持的字段",
            "json_invalid": "请求格式无效",
            "date_parsing": "日期格式无效",
            "date_from_datetime_parsing": "日期格式无效",
            "date_type": "日期格式无效",
            "int_parsing": "需要填写整数",
            "bool_parsing": "需要选择是或否",
            "string_type": "需要填写文字",
            "greater_than_equal": "超出允许范围",
            "less_than_equal": "超出允许范围",
        }.get(kind, "格式不正确")
    return f"{label}{reason}。" if label else f"填写的内容{reason}。"


class AttemptLimiter:
    """Attempts per key in a sliding window: failed sign-ins, new accounts."""

    def __init__(self):
        self.attempts: dict[str, list[float]] = {}

    def retry_after(self, key: str, limit: int, window: float) -> int:
        now = time.monotonic()
        recent = [t for t in self.attempts.get(key, []) if t > now - window]
        if recent:
            self.attempts[key] = recent
        else:
            self.attempts.pop(key, None)
        return int(recent[0] + window - now) + 1 if len(recent) >= limit else 0

    def record(self, key: str) -> None:
        if len(self.attempts) > 4096:
            # Bounded memory: drop keys whose attempts are all older than the longest window.
            horizon = time.monotonic() - 3600
            self.attempts = {k: v for k, v in self.attempts.items() if v[-1] > horizon}
        self.attempts.setdefault(key, []).append(time.monotonic())

    def reset(self, key: str) -> None:
        self.attempts.pop(key, None)


# Stated in every export, so nobody mistakes the file for a backup.
EXPORT_SCOPE = {
    "purpose": "个人数据副本，供查阅与留存；不是备份，本服务不提供导入。",
    "included": [
        "邮箱、注册时间、同意的隐私说明版本与同意时间",
        "生辰档案、画像及其修改记录（含当时的原话依据）",
        "账号收到的有效站内通知与已读时间",
        "全部解读：问题、正文、牌面、计算结果、信号、跨体系合并表、专家报告、审校意见与历次追问",
    ],
    "excluded": [
        "排盘与每日运势缓存：可由生辰档案重新计算",
        "运行日志（trace）：诊断用的工具调用记录，可向部署者申请获取；清除记录或注销账号时删除",
        "密码散列与登录凭证",
    ],
}


def checkpoint(path: Path) -> None:
    """Fold the write-ahead log, which still holds pages of deleted rows, into the database
    and truncate it. Run in a worker thread with its own connection."""
    db = sqlite3.connect(path, timeout=30)
    try:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        db.close()


MOON_PHASES = (
    ("new", "新月"),
    ("waxing_crescent", "峨眉月"),
    ("first_quarter", "上弦月"),
    ("waxing_gibbous", "盈凸月"),
    ("full", "满月"),
    ("waning_gibbous", "亏凸月"),
    ("last_quarter", "下弦月"),
    ("waning_crescent", "残月"),
)

LUNAR_MONTH_LABELS = (
    "",
    "正月",
    "二月",
    "三月",
    "四月",
    "五月",
    "六月",
    "七月",
    "八月",
    "九月",
    "十月",
    "冬月",
    "腊月",
)


_SKY_SNAPSHOT_CACHE: OrderedDict[CalendarDate, dict] = OrderedDict()
_SKY_SNAPSHOT_CACHE_MAX = 256


def sky_snapshot(day: CalendarDate) -> dict | None:
    """Western sky facts at local noon (Asia/Shanghai) via Swiss Ephemeris."""
    cached = _SKY_SNAPSHOT_CACHE.get(day)
    if cached is not None:
        _SKY_SNAPSHOT_CACHE.move_to_end(day)
        return dict(cached)
    try:
        noon_utc = datetime(
            day.year, day.month, day.day, 12, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")
        ).astimezone(UTC)
        tt, _ = julian(noon_utc)
        sun = position(tt, "Sun")
        moon = position(tt, "Moon")
        mercury = position(tt, "Mercury")
    except Exception:
        return None
    sign_idx = int(sun[0] // 30) % 12
    angle = (moon[0] - sun[0]) % 360
    phase_idx = int(((angle + 22.5) % 360) // 45)
    phase_key, phase_zh = MOON_PHASES[phase_idx]
    mercury_retro = mercury[3] < 0
    result = dict(
        sun_sign=SIGNS[sign_idx],
        sun_sign_zh=f"{SIGN_ZH[sign_idx]}座",
        moon_phase=phase_key,
        moon_phase_zh=phase_zh,
        moon_phase_angle=round(angle, 1),
        mercury_retrograde=mercury_retro,
        mercury_status="水星逆行" if mercury_retro else "水星顺行",
    )
    _SKY_SNAPSHOT_CACHE[day] = result
    _SKY_SNAPSHOT_CACHE.move_to_end(day)
    if len(_SKY_SNAPSHOT_CACHE) > _SKY_SNAPSHOT_CACHE_MAX:
        _SKY_SNAPSHOT_CACHE.popitem(last=False)
    return dict(result)


@lru_cache(maxsize=256)
def _lunar_year_months_raw(year: int) -> tuple[tuple[int, str, int, bool], ...]:
    ly = LunarYear.fromYear(year)
    months: list[tuple[int, str, int, bool]] = []
    for item in ly.getMonthsInYear():
        m = item.getMonth()
        leap = m < 0
        abs_m = abs(m)
        if not 1 <= abs_m <= 12:
            continue
        label = ("闰" if leap else "") + LUNAR_MONTH_LABELS[abs_m]
        months.append((m, label, item.getDayCount(), leap))
    return tuple(months)


def lunar_year_months(year: int) -> list[dict]:
    if not 1850 <= year <= datetime.now(ZoneInfo("Asia/Shanghai")).year:
        raise ValueError("请输入 1850 年至今年的农历年份。")
    return [
        dict(month=m, label=label, days=days, leap=leap)
        for m, label, days, leap in _lunar_year_months_raw(year)
    ]


def almanac(day: CalendarDate, day_master: str | None, kb) -> dict:
    """Calendar facts for one day and its week; the day pillar is taken at local noon."""

    def lunar_of(value):
        return Solar.fromYmdHms(value.year, value.month, value.day, 12, 0, 0).getLunar()

    def brief(value):
        lunar = lunar_of(value)
        pillar = lunar.getDayInGanZhiExact()
        return dict(
            date=value.isoformat(),
            weekday=WEEKDAYS[value.weekday()],
            day_pillar=pillar,
            term=lunar.getJieQi() or None,
            ten_god=ten_god(day_master[0], pillar[0]) if day_master else None,
        )

    lunar = lunar_of(day)
    today = brief(day)
    stem = today["day_pillar"][0]
    day_element = WX[GAN_WX[GAN.index(stem)]]
    entry = kb.lookup("daily", "day_element", day_element)
    upcoming = lunar.getNextJieQi(True)
    monday = day - timedelta(days=day.weekday())
    return dict(
        **today,
        lunar_date=("闰" if lunar.getMonth() < 0 else "")
        + lunar.getMonthInChinese()
        + "月"
        + lunar.getDayInChinese(),
        year_pillar=lunar.getYearInGanZhiByLiChun(),
        month_pillar=lunar.getMonthInGanZhiExact(),
        current_term=lunar.getPrevJieQi(True).getName(),
        hou=lunar.getHou(),
        wuhou=lunar.getWuHou(),
        next_term=dict(name=upcoming.getName(), date=upcoming.getSolar().toYmd()),
        day_element=day_element,
        day_element_note=entry["text"] if entry else None,
        day_master=day_master,
        sky=sky_snapshot(day),
        week=[brief(monday + timedelta(days=offset)) for offset in range(7)],
        conventions=dict(
            day_pillar="流日取当地正午所在日柱",
            ten_god="十神以出生日主对流日天干推算",
            calendar="立春换年、节气换月",
        ),
    )


@dataclass
class BrowserSession:
    user_id: str
    runtime: Runtime
    provider: str
    messages: list = field(default_factory=list)
    birth: BirthInfo = field(default_factory=BirthInfo)
    last_birth: str = ""
    reading: dict | None = None
    chart: dict | None = None
    name_analysis: dict | None = None
    # A tarot draw sent but not yet answered with cards (e.g. the model asked something back):
    # its question, spread and positions, so a reloaded page can continue the same round.
    tarot_round: dict | None = None
    progress: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=128))
    progress_streams: dict = field(default_factory=dict)
    progress_id: str = ""
    progress_active: bool = False
    progress_readers: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    touched: float = field(default_factory=time.monotonic)
    system: str = "auto"
    owner: BrowserSession | None = field(default=None, repr=False)
    contexts: dict[str, BrowserSession] = field(default_factory=dict, repr=False)
    # Restore per-page model selection and revision lazily after idle eviction.
    idle_views: dict[str, tuple[str, int]] = field(default_factory=dict, repr=False)
    safety_pending: bool = False
    bound_birth: BirthInfo | None = None
    birth_version: int = 0
    birth_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_birth_requests: set[str] = field(default_factory=set)
    birth_stale: bool = False
    session_revision: int = 0
    # The signed-in account ({"email", "created_at"}); None for a guest. Root sessions only.
    account: dict | None = None
    # Server-private sampled HH:MM when the user chose a fuzzy time period. Root sessions only.
    resolved_birth: dict | None = None


def create_web_app(
    root: Path = ROOT,
    runtime_factory=create_runtime,
    *,
    public_origin: str | None = None,
    share_password: str | None = None,
    admin_ids: str | list[str] | None = None,
    monitor_token: str | None = None,
    monitor_status: Path | None = None,
    release_file: Path | None = None,
    afdian_config: AfdianConfig | None = None,
    afdian_client: AfdianClient | None = None,
) -> FastAPI:
    """Keep local access as the default; public HTTPS may use an optional sharing password.

    ``admin_ids`` lists the account ids (``acct-…``, comma-separated or a list) that may open
    /admin. Ids, unlike names, are never reused: a deleted administrator's name registered
    again by someone else gains nothing. ``python -m ops.admin resolve`` looks ids up by name;
    ``monitor_token`` (at least 32 characters) enables /api/ops/metrics for the server monitor.
    """
    if monitor_token is not None and len(monitor_token) < 32:
        raise ValueError("监控令牌至少 32 个字符")
    admins = parse_admin_ids(admin_ids)
    if share_password is not None:
        if public_origin is None:
            raise ValueError("配置访问口令时必须同时配置 HTTPS 地址")
        if len(share_password) < 16:
            raise ValueError("访问口令至少 16 个字符")
    allowed_hosts = ["127.0.0.1", "localhost", "testserver"]
    if public_origin is not None:
        public_origin = public_origin.rstrip("/")
        parsed = urlsplit(public_origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.port not in (None, 443)
            or "*" in parsed.netloc
        ):
            raise ValueError("公开地址必须为 HTTPS 域名")
        allowed_hosts.append(parsed.hostname)
    share_credentials = f"friend:{share_password}".encode() if share_password else None
    # Cookie key -> root session. A guest key lives only in memory; an account key is also a
    # login token in the database, so several browsers (and restarts) reach one account.
    sessions: dict[str, BrowserSession] = {}
    # Account user id -> its root session while loaded in memory.
    accounts_live: dict[str, BrowserSession] = {}
    # A guest has no database login. Keep its cookie binding until the existing
    # guest lease expires. Account resumes always require a valid DB login.
    idle_guests: dict[str, IdleSession] = {}
    idle_accounts: dict[str, IdleSession] = {}
    evictions = {"guest": 0, "account": 0}
    refusals = {"guest": 0, "account": 0}
    last_refused_at = {"guest": None, "account": None}
    cleanup_lock = asyncio.Lock()
    replies = ReplyFeed()
    config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    limiter = AttemptLimiter()
    # Changes on every start: a page that sees a new value knows earlier revisions are gone.
    instance = secrets.token_hex(4)
    extended: dict[str, float] = {}
    account_db: list[AccountStore] = []
    billing_db: list[BillingStore] = []
    quota_request_db: list[QuotaRequests] = []
    checkpoints: dict[str, object] = {"task": None, "again": False}
    started = time.time()
    resolved_afdian = afdian_config if afdian_config is not None else AfdianConfig.from_env()

    def accounts() -> AccountStore:
        if not account_db:
            account_db.append(
                AccountStore(
                    root / config["paths"]["app_db"], cost_defaults=config.get("cost_control")
                )
            )
        return account_db[0]

    def billing() -> BillingStore:
        if not billing_db:
            billing_db.append(BillingStore(accounts(), resolved_afdian))
        return billing_db[0]

    def quota_requests() -> QuotaRequests:
        if not quota_request_db:
            quota_request_db.append(QuotaRequests(accounts()))
        return quota_request_db[0]

    # Site-wide bound on simultaneous model requests; the admin page can change it live.
    gate = ConcurrencyGate(
        lambda: accounts().costs.settings()["max_concurrent_calls"],
        lambda: accounts().costs.settings()["queue_wait_s"],
    )
    probe = ProbeService(accounts, gate, config)
    afdian = AfdianService(billing, resolved_afdian, client=afdian_client)

    def live_roots():
        roots = {id(s): s for s in [*sessions.values(), *accounts_live.values()]}
        return list(roots.values())

    def keys_of(root_session):
        return [key for key, value in sessions.items() if value is root_session]

    def default_pools():
        return {"guest": GUEST_POOL, "account": ACCOUNT_POOL}

    @lru_cache(maxsize=1)
    def session_policy():
        # Local to this app's single worker. Invalidate only after the audit and
        # settings transaction commits. A reset keeps the revision across restarts.
        record = accounts().costs._get("session_pools") or {"revision": 0}
        if "guest" not in record:
            return record["revision"], None
        settings = SessionSettings.model_validate(record)
        return settings.revision, {
            name: SessionPool(p.limit, p.idle_minutes * 60, p.pressure_idle_minutes * 60)
            for name, p in (("guest", settings.guest), ("account", settings.account))
        }

    def effective_pools():
        return session_policy()[1] or default_pools()

    def pool_roots(name):
        if name == "account":
            return list(accounts_live.values())
        return [s for s in sessions.values() if s.account is None]

    def available_slots(name):
        # A reduced pool may temporarily exceed its new limit. Its still-active
        # sessions must not be counted as free capacity in the other pool.
        room = effective_pools()[name].limit - len(pool_roots(name))
        return max(0, min(room, SESSION_CAPACITY - len(live_roots())))

    def require_slot(name):
        # Admission and insertion are synchronous on the event loop. No other
        # request can consume the same last slot while a runtime is built.
        if not available_slots(name):
            refusals[name] += 1
            last_refused_at[name] = time.time()
            raise HTTPException(
                503,
                {"code": "busy", "message": "当前会话过多，请稍后再试。"},
                headers={"Retry-After": "60"},
            )

    def in_use(session):
        return (
            session.birth_lock.locked()
            or bool(session.active_birth_requests)
            or any(c.lock.locked() or c.progress_active for c in family(session))
        )

    async def trim_pool(name, returning=None, *, manual=False):
        pool = effective_pools()[name]
        roots = sorted(pool_roots(name), key=lambda s: s.touched)
        remaining = len(roots)
        for session in roots:
            idle = time.monotonic() - session.touched
            if idle < pool.idle_s and (
                (not manual and remaining < pool.high_water)
                or idle < pool.pressure_idle_s
                or session is returning
            ):
                continue
            # A previous close may have yielded. Recheck ownership and every
            # feature lock immediately before detaching this root.
            keys = keys_of(session)
            if not keys or in_use(session):
                continue
            views = session.idle_views.copy()
            views.update({c.system: (c.provider, c.session_revision + 1) for c in family(session)})
            resume = IdleSession(
                session.user_id,
                views,
                session.safety_pending
                or any(c.runtime.session.safety_pending for c in family(session)),
                session.touched,
            )
            if session.account is None:
                idle_guests[token_digest(keys[0])] = resume
            else:
                idle_accounts[session.user_id] = resume
            evictions[name] += 1
            await release(session)
            remaining -= 1
        return len(roots) - remaining

    def check_revision(revision):
        if revision != session_policy()[0]:
            raise HTTPException(
                409, {"code": "stale_policy", "message": "会话策略已变更，请重新载入后再操作。"}
            )

    async def configure_sessions(admin, revision, settings):
        async with cleanup_lock:
            check_revision(revision)
            store = accounts()
            record = settings.model_dump() if settings else {}
            record["revision"] = revision + 1
            change = {
                "before": {k: p.settings() for k, p in effective_pools().items()},
                "after": record
                if settings
                else {k: p.settings() for k, p in default_pools().items()},
            }
            with store.db:
                store.costs._put("session_pools", record)
                store.costs.audit(
                    admin, "update_sessions" if settings else "reset_sessions", change
                )
            session_policy.cache_clear()
            return session_stats()

    async def reclaim_sessions(admin, body):
        async with cleanup_lock:
            check_revision(body.revision)
            count = await trim_pool(body.pool, manual=True)
            detail = {
                "pool": body.pool,
                "idle_minutes": effective_pools()[body.pool].pressure_idle_s // 60,
                "reclaimed": count,
            }
            with accounts().db:
                accounts().costs.audit(admin, "reclaim_sessions", detail)
            return {"reclaimed": count, **session_stats()}

    async def purge_expired(adopt: bool = False, returning_key: str = ""):
        async with cleanup_lock:
            returning = sessions.get(returning_key)
            store = Store(root / config["paths"]["app_db"])
            try:
                now = time.time()
                discard_trace_copies(store)
                if adopt:
                    # Pre-lease records exist only before the first start of this version.
                    store.adopt_web_identities(now + MAX_IDLE)
                expired = set(store.expired_web_identities(now))
                if expired:
                    for digest, resume in list(idle_guests.items()):
                        if resume.user_id in expired:
                            idle_guests.pop(digest)
                for user_id in expired:
                    active = [(k, s) for k, s in sessions.items() if s.user_id == user_id]
                    if any(in_use(s) for _, s in active):
                        continue
                    try:
                        for key, session in active:
                            sessions.pop(key, None)
                            for context in family(session):
                                await close(context)
                        # Trace first: forget() also drops the deadline row, so any failure
                        # before it leaves the identity listed and the next pass retries.
                        tracer = Tracer(root / config["paths"]["runs"])
                        directory = tracer.user_dir(user_id).resolve()
                        if directory.is_relative_to(tracer.root.resolve()) and directory.exists():
                            shutil.rmtree(directory)
                        store.forget(user_id, compact=False)
                        checkpoint_later()
                    except Exception:
                        logger.exception("Could not remove an expired browser identity")
            finally:
                store.close()
            # Accounts keep their records; only ended logins and idle memory are released.
            ended = set(accounts().purge_sessions(time.time()))
            for key in [k for k, s in sessions.items() if s.account and token_digest(k) in ended]:
                sessions.pop(key, None)
            for key in [
                k for k, at in extended.items() if k not in sessions and time.monotonic() - at > 300
            ]:
                extended.pop(key)
            for root_session in list(accounts_live.values()):
                if not keys_of(root_session) and not in_use(root_session):
                    await release(root_session)
            # Keep account hints for at most the previous in-memory lifetime.
            cutoff = time.monotonic() - MAX_IDLE
            for user_id, resume in list(idle_accounts.items()):
                if resume.touched <= cutoff:
                    idle_accounts.pop(user_id)
            await trim_pool("guest", returning)
            await trim_pool("account", returning)

    async def purge_safely(key: str = ""):
        try:
            await purge_expired(returning_key=key)
        except Exception:
            # A cleanup fault must not take down serving or the periodic reaper.
            logger.exception("Expired browser data cleanup failed")

    async def close(session):
        try:
            await session.runtime.close_model()
        finally:
            session.runtime.close()

    async def release(root_session):
        """Drop a session family's cookies from memory and close its runtimes."""
        for key in keys_of(root_session):
            sessions.pop(key, None)
            extended.pop(key, None)
        if accounts_live.get(root_session.user_id) is root_session:
            accounts_live.pop(root_session.user_id)
        for context in family(root_session):
            # A progress stream can be opened before a chat that never arrives.
            # Wake its reader so it cannot keep the released family alive.
            for queue in context.progress_streams.values():
                if queue.empty():
                    queue.put_nowait(None)
            try:
                await close(context)
            except Exception:
                # The records are already settled; a client that will not close is only logged.
                logger.exception("Could not close a released browser runtime")

    def checkpoint_later():
        """After deletions, checkpoint in a worker thread instead of blocking every request.
        One run at a time; requests during a run queue exactly one more."""
        running = checkpoints["task"]
        if running is not None and not running.done():
            checkpoints["again"] = True
            return
        checkpoints["task"] = asyncio.create_task(run_checkpoints())

    async def run_checkpoints():
        while True:
            checkpoints["again"] = False
            try:
                await asyncio.to_thread(checkpoint, root / config["paths"]["app_db"])
            except Exception:
                logger.exception("Background database checkpoint failed")
            if not checkpoints["again"]:
                return

    async def reap():
        while True:
            await asyncio.sleep(60)
            await purge_safely()

    @asynccontextmanager
    async def lifespan(_app):
        await purge_expired(adopt=True)
        missing = sorted(i for i in admins if accounts().get(i) is None)
        if missing:
            # A deleted administrator stays without rights: ids are never handed out again.
            logger.warning("Administrator ids without an account: %s", ", ".join(missing))
        cleanup = asyncio.create_task(reap())
        probe_task = asyncio.create_task(probe.schedule())
        afdian_task = asyncio.create_task(afdian.schedule())
        yield
        cleanup.cancel()
        probe_task.cancel()
        afdian_task.cancel()
        await asyncio.gather(cleanup, probe_task, afdian_task, return_exceptions=True)
        for root_session in live_roots():
            for context in family(root_session):
                await close(context)
        sessions.clear()
        accounts_live.clear()
        idle_guests.clear()
        idle_accounts.clear()
        if checkpoints["task"] is not None:
            await asyncio.gather(checkpoints["task"], return_exceptions=True)
        billing_db.clear()
        if account_db:
            account_db.pop().close()

    app = FastAPI(title="知命", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    @app.get("/api/evaluation-progress")
    async def evaluation_progress():
        """Return the redacted live status of the external evaluation queue."""
        path = root / EVALUATION_PROGRESS
        if not path.is_file():
            return {
                "schema_version": 1,
                "status": "not_started",
                "planned_cases": 0,
                "completed_cases": 0,
                "percent": 0,
                "batches": [],
                "error_count": 0,
                "recent_errors": [],
            }
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return JSONResponse(
                {"schema_version": 1, "status": "unavailable", "error_count": 1},
                headers={"Cache-Control": "no-store"},
            )
        # Keep this API useful to the browser while excluding traces, prompts,
        # answers, credentials, and arbitrary fields from the progress file.
        batches = []
        for batch in payload.get("batches", []):
            batches.append(
                {
                    key: batch.get(key)
                    for key in ("name", "expected", "completed", "terminal", "status", "last_case")
                    if key in batch
                }
            )
        errors = []
        for error in payload.get("recent_errors", [])[-100:]:
            item = {
                key: error.get(key)
                for key in ("batch", "case", "repeat", "kind", "tool", "code", "message")
                if key in error
            }
            errors.append(item)
        response = {
            key: payload.get(key)
            for key in (
                "schema_version",
                "updated",
                "status",
                "active_job",
                "runtime_model",
                "judge_model",
                "planned_cases",
                "completed_cases",
                "percent",
                "error_count",
            )
            if key in payload
        }
        response.update({"batches": batches, "recent_errors": errors})
        return JSONResponse(response, headers={"Cache-Control": "no-store"})

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        # Quoted in unexpected-error replies and the server log, so a report can be traced.
        request.state.request_id = secrets.token_hex(6)
        is_webhook = request.url.path.startswith("/api/webhooks/afdian/")
        device = request.cookies.get(DEVICE_COOKIE, "")
        identity, _, signature = device.partition(".")
        secret = accounts().device_secret()
        expected = hmac.new(secret, identity.encode(), hashlib.sha256).hexdigest()
        fresh_device = not (
            re.fullmatch(r"[a-f0-9]{64}", identity) and hmac.compare_digest(signature, expected)
        )
        if fresh_device:
            identity = secrets.token_hex(32)
            signature = hmac.new(secret, identity.encode(), hashlib.sha256).hexdigest()
            device = identity + "." + signature
        request.state.device = identity
        response = None
        try:
            response = await respond(request, call_next)
        finally:
            # Close even a cancelled turn. Serialization and HTTP errors take
            # precedence over an outcome produced inside the chat handler.
            if row := getattr(request.state, "reply", None):
                replies.finish(row, response.status_code if response is not None else 0)
                if row.receipt:
                    response.headers["X-Zhiming-Reply"] = row.receipt
        if fresh_device and not is_webhook:
            response.set_cookie(
                DEVICE_COOKIE,
                device,
                max_age=365 * 24 * 3600,
                secure=public_origin is not None,
                httponly=True,
                samesite="strict",
            )
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def respond(request: Request, call_next):
        is_webhook = request.url.path.startswith("/api/webhooks/afdian/")
        if share_credentials is not None and not is_webhook:
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            try:
                credentials = base64.b64decode(token, validate=True)
            except (ValueError, binascii.Error):
                credentials = b""
            if scheme.lower() != "basic" or not secrets.compare_digest(
                credentials, share_credentials
            ):
                return problem(
                    401,
                    "share_auth_required",
                    "请输入朋友体验的用户名和访问口令。",
                    headers={"WWW-Authenticate": 'Basic realm="ZhiMing Friends", charset="UTF-8"'},
                )
        if request.method not in ("GET", "HEAD", "OPTIONS") and not is_webhook:
            origin = request.headers.get("origin")
            expected_origin = public_origin or str(request.base_url).rstrip("/")
            if origin and origin != expected_origin:
                return problem(403, "origin_rejected", "请从知命页面发起请求。")
            if request.headers.get("x-zhiming-client") != "web":
                return problem(403, "client_rejected", "请求来源无效，请从知命页面操作。")
        key = request.cookies.get(COOKIE, "")
        await purge_safely(key)
        if request.method == "POST" and request.url.path == "/api/chat":
            # Include validation errors and failures before a runtime can load.
            # The lookup does not allocate a slot or renew an idle runtime.
            uid = accounts().session_user(key, time.time()) if key and len(key) <= 128 else None
            request.state.reply = replies.begin(request.state.request_id, uid, key)
        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "Unhandled error in %s %s [%s]",
                request.method,
                request.url.path,
                request.state.request_id,
            )
            return problem(
                500,
                "internal_error",
                "服务出现意外错误，请稍后重试；若反复出现，请附上错误编号反馈。",
                request_id=request.state.request_id,
            )
        # Background inbox checks must neither renew a login nor pin a model runtime.
        if request.url.path.startswith("/api/inbox"):
            return response
        session = sessions.get(key)
        account_access = getattr(request.state, "account_access", False)
        if session is not None:
            # A background admin poll or static file renews the login/guest
            # lease, but should not pin a consultation runtime indefinitely.
            touch(session, runtime_used=getattr(request.state, "runtime_used", False))
            account_access = session.account is not None
        if account_access:
            keep_login(key)
        elif session is None:
            resume = idle_guests.get(token_digest(key))
            if not resume:
                return response
            # Reading the login page also extends a guest lease, even without
            # a consultation runtime. Never overwrite a new login cookie.
            with closing(Store(root / config["paths"]["app_db"])) as store:
                store.touch_web_identity(resume.user_id, time.time() + MAX_IDLE)
        response.set_cookie(
            COOKIE,
            key,
            httponly=True,
            secure=public_origin is not None,
            samesite="strict",
            max_age=ACCOUNT_IDLE if account_access else MAX_IDLE,
        )
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        path = request.url.path
        if exc.status_code == 404 and request.method in ("GET", "HEAD"):
            if not path.startswith(("/api/", "/static/")):
                return FileResponse(STATIC / "notfound.html", status_code=404)
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if detail.get("code") and (row := getattr(request.state, "reply", None)):
            row.outcome(detail["code"])
        if detail:
            message = detail.get("message", "")
        elif isinstance(exc.detail, str) and exc.detail != HTTPStatus(exc.status_code).phrase:
            message = exc.detail
        else:
            # Framework defaults ("Not Found") are replaced by plain Chinese.
            message = STATUS_MESSAGES.get(exc.status_code, "请求未能完成，请稍后重试。")
        extra = {k: v for k, v in detail.items() if k not in ("code", "message")}
        return problem(
            exc.status_code,
            detail.get("code") or STATUS_CODES.get(exc.status_code, "error"),
            message,
            headers=exc.headers,
            **extra,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError):
        errors = [
            {
                "field": ".".join(
                    str(part) for part in error.get("loc", ()) if part not in ("body", "query")
                ),
                "message": readable_error(error),
            }
            for error in exc.errors()
        ]
        message = errors[0]["message"] if errors else "请检查填写的内容是否正确。"
        return problem(422, "invalid_input", message, errors=errors)

    @app.exception_handler(AccountError)
    async def account_refused(request: Request, exc: AccountError):
        status = (
            429
            if exc.code == "registration_limited"
            else 404
            if exc.code == "quota_request_missing"
            else 409
            if exc.code
            in (
                "email_taken",
                "username_taken",
                "quota_request_changed",
                "quota_offer_paused",
                "quota_github_claimed",
                "audience_changed",
            )
            else 422
        )
        return problem(status, exc.code, exc.message)

    @app.exception_handler(QuotaExceeded)
    async def quota_refused(request: Request, exc: QuotaExceeded):
        if isinstance(exc, SiteLimited):
            return problem(503, exc.code, exc.message, headers={"Retry-After": "60"})
        return problem(403, exc.code, exc.message)

    @app.exception_handler(BillingError)
    async def billing_refused(request: Request, exc: BillingError):
        return problem(exc.status_code, exc.code, exc.message)

    def keep_login(key):
        """Slide an account login's expiry; written at most every five minutes."""
        now = time.monotonic()
        if now - extended.get(key, -3600.0) > 300:
            extended[key] = now
            accounts().extend_session(key, time.time() + ACCOUNT_IDLE)

    def build(user_id, provider):
        if provider != "demo" and accounts().get(user_id) is None:
            raise HTTPException(
                403,
                {
                    "code": "account_required",
                    "message": "请先登录账号使用真实模型；访客可使用离线演示。",
                },
            )
        try:
            return runtime_factory(
                root=root,
                user_id=user_id,
                provider="demo" if provider == "demo" else None,
                **(
                    {
                        "model_transform": lambda model: MeteredModel(
                            model, accounts(), user_id, gate
                        )
                    }
                    if provider != "demo"
                    else {}
                ),
            )
        except Exception as exc:
            logger.exception("Could not start browser runtime")
            raise HTTPException(503, "服务暂时无法启动，请检查本地模型配置与知识库。") from exc

    def touch(session, *, runtime_used=True):
        if runtime_used:
            session.touched = time.monotonic()
        if session.account is None:
            # Guests are cleared after an idle period; accounts keep their records.
            session.runtime.store.touch_web_identity(session.user_id, time.time() + MAX_IDLE)

    def family(session):
        root_session = session.owner or session
        return [root_session, *root_session.contexts.values()]

    def context_for(root_session, system):
        if system == "auto":
            return root_session
        if system not in root_session.contexts:
            provider, revision = root_session.idle_views.get(system, (root_session.provider, 0))
            context = BrowserSession(
                root_session.user_id,
                build(root_session.user_id, provider),
                provider,
                system=system,
                owner=root_session,
                session_revision=revision,
            )
            context.runtime.session.safety_pending = root_session.safety_pending
            attach_progress(context)
            root_session.contexts[system] = context
        return root_session.contexts[system]

    def load_root(user_id, provider, resume=None):
        revision = 0
        if resume:
            provider, revision = resume.views["auto"]
        session = BrowserSession(user_id, build(user_id, provider), provider)
        if resume:
            session.idle_views = resume.views
            session.session_revision = revision
            session.safety_pending = session.runtime.session.safety_pending = resume.safety_pending
        attach_progress(session)
        restore_birth(session)
        return session

    def resolve(key: str, provider: str = "configured"):
        """Restore guest bindings in this process or verify an account login in SQLite."""
        session = sessions.get(key)
        if session is not None or not key or len(key) > 128:
            return session
        digest = token_digest(key)
        if guest := idle_guests.get(digest):
            require_slot("guest")
            session = load_root(guest.user_id, "demo", guest)
            idle_guests.pop(digest)
            sessions[key] = session
            return session
        user_id = accounts().session_user(key, time.time())
        account = accounts().get(user_id) if user_id else None
        if account is None:
            return None
        session = accounts_live.get(user_id)
        if session is None:
            require_slot("account")
            session = load_root(user_id, provider, idle_accounts.get(user_id))
            session.account = public_account(account)
            idle_accounts.pop(user_id, None)
            accounts_live[user_id] = session
        sessions[key] = session
        return session

    def public_account(account):
        return {
            "email": account["email"],
            "created_at": account["created_at"],
            "quota": accounts().quota(account["user_id"]),
            "billing": billing().user_summary(account["user_id"]),
        }

    def restore_birth(root_session):
        saved = root_session.runtime.store.get_web_birth(root_session.user_id)
        if saved is None:
            root_session.resolved_birth = None
            return
        try:
            root_session.birth = BirthInfo.model_validate(saved[0])
        except ValueError:
            # A saved place may have left the region data; keep the revision, ask again.
            root_session.birth = BirthInfo()
        root_session.birth_version = saved[1]
        root_session.resolved_birth = root_session.runtime.store.get_resolved_birth(
            root_session.user_id
        )

    def birth_clock_tz(birth: BirthInfo) -> str:
        if birth.location_id:
            location = selected_region(birth.location_id)
            if location["tz"] == "Asia/Urumqi":
                return birth.clock_tz or "Asia/Shanghai"
            return birth.clock_tz or location["tz"]
        return "Asia/Shanghai"

    def ensure_resolved_birth(owner: BrowserSession, birth: BirthInfo) -> dict | None:
        """Resolve and reuse a single server-private HH:MM per (date, time_period, tz)."""
        if not birth.date or not birth.unknown_time:
            return None
        period = birth.time_period or "unknown"
        tz = birth_clock_tz(birth)
        existing = owner.resolved_birth
        if existing is None:
            existing = owner.runtime.store.get_resolved_birth(owner.user_id)
        if (
            isinstance(existing, dict)
            and existing.get("date") == birth.date.isoformat()
            and existing.get("time_period") == period
            and isinstance(existing.get("resolved_time"), str)
            and is_valid_clock_minute(birth.date, existing["resolved_time"], tz)
        ):
            return {**existing, "tz": tz}
        return {
            "date": birth.date.isoformat(),
            "time_period": period,
            "tz": tz,
            "resolved_time": sample_birth_time(birth.date, period, tz),
        }

    def effective_birth_of(birth: BirthInfo, resolved: dict | None) -> BirthInfo:
        """Concrete birth passed to calculators and agents; never returned to clients."""
        if (
            birth.date
            and birth.unknown_time
            and isinstance(resolved, dict)
            and resolved.get("resolved_time")
        ):
            return birth.model_copy(
                update={
                    "time": resolved["resolved_time"],
                    "unknown_time": False,
                    "time_period": "",
                }
            )
        return birth

    def sanitize_history_items(store: Store, user_id: str, items: list[dict]) -> list[dict]:
        if not items:
            return items
        ids = [item["reading_id"] for item in items if item.get("reading_id")]
        if not ids:
            return items
        placeholders = ",".join("?" for _ in ids)
        rows = store.db.execute(
            f"SELECT reading_id, birth_context_json FROM readings WHERE user_id=? "
            f"AND reading_id IN ({placeholders})",
            [user_id, *ids],
        ).fetchall()
        contexts = {
            row["reading_id"]: json.loads(row["birth_context_json"] or "{}") for row in rows
        }
        result = []
        for item in items:
            ctx = contexts.get(item.get("reading_id")) or {}
            sampled = ctx.get("_sampled_time")
            public_birth = ctx.get("birth") if isinstance(ctx.get("birth"), dict) else {}
            if sampled and public_birth.get("unknown_time"):
                period = str(public_birth.get("time_period") or "unknown")
                cleaned = dict(item)
                cleaned["question"] = redact_sampled_time_text(
                    str(cleaned.get("question") or ""), sampled, period
                )
                cleaned["summary"] = redact_sampled_time_text(
                    str(cleaned.get("summary") or ""), sampled, period
                )
                result.append(cleaned)
            else:
                result.append(item)
        return result

    def get_session(request: Request, system: str | None = None, *, require_epoch: bool = False):
        session = resolve(request.cookies.get(COOKIE, ""))
        if session is None:
            raise HTTPException(
                401,
                {
                    "code": "session_expired",
                    "message": "会话已过期。访客请刷新页面重新开始；账号用户请重新登录，云端记录不受影响。",
                },
            )
        request.state.runtime_used = True
        touch(session)
        require_model_account(session, session.provider)
        selected = system or request.query_params.get("system", "auto")
        if selected not in ("auto", *SYSTEM_LABELS):
            raise HTTPException(422, "咨询功能无效")
        context = context_for(session, selected)
        if (
            require_epoch
            and request.headers.get("x-zhiming-session-epoch") != context.runtime.session.id
        ):
            raise HTTPException(
                409, {"code": "session_changed", "message": "对话已更新，请刷新页面后重试。"}
            )
        session.safety_pending = session.safety_pending or any(
            c.runtime.session.safety_pending for c in family(session)
        )
        context.runtime.session.safety_pending = session.safety_pending
        return context

    def expected_birth_version(request, explicit=None):
        if explicit is not None:
            return explicit
        value = request.headers.get("x-zhiming-birth-version")
        if value is None:
            return None
        if not value.isdecimal():
            raise HTTPException(422, "出生资料版本无效")
        return int(value)

    def birth_conflict(code, message):
        raise HTTPException(409, {"code": code, "message": message})

    def share_birth(session, birth, expected):
        """Caller holds the owner's short birth_lock; no model calls in this section."""
        owner = session.owner or session
        changed = birth.canonical() != owner.birth.canonical()
        if expected is not None and expected != owner.birth_version:
            birth_conflict("birth_version_conflict", "出生资料已在其他页面更新，请同步后重新提交。")
        if changed:
            # Initial imports remain compatible; every later mutation needs a revision.
            if owner.birth_version and expected is None:
                birth_conflict("birth_version_required", "修改出生资料前请先同步当前资料版本。")
            if owner.active_birth_requests:
                birth_conflict("birth_in_use", "正在按当前生辰解读，请等待完成后再修改出生资料。")
            resolved = ensure_resolved_birth(owner, birth)
            effective = effective_birth_of(birth, resolved)
            # A database failure must not advance the in-memory birth revision.
            values, _ = birth_profile(effective)
            profile = session.runtime.store.get_profile(session.user_id)
            if any(profile.get(k) != v for k, v in values.items()):
                session.runtime.store.update_profile_fields(
                    session.user_id,
                    values,
                    birth.public_evidence() if birth.unknown_time else effective.evidence(),
                )
            # Saved with its revision, so an account restores both on its next login.
            session.runtime.store.save_web_birth(
                session.user_id,
                birth.model_dump(mode="json"),
                owner.birth_version + 1,
                resolved=resolved or {},
            )
            owner.birth = birth.model_copy(deep=True)
            owner.resolved_birth = resolved
            owner.birth_version += 1
            for context in family(owner):
                context.chart = None
                if not context.runtime.session.pinned_reading_id:
                    invalidate_birth(context)
        elif birth.date and birth.unknown_time and owner.resolved_birth is None:
            # Lazy upgrade for pre-existing saved fuzzy births that predate sampling.
            resolved = ensure_resolved_birth(owner, birth)
            effective = effective_birth_of(birth, resolved)
            values, _ = birth_profile(effective)
            profile = session.runtime.store.get_profile(session.user_id)
            if any(profile.get(k) != v for k, v in values.items()):
                session.runtime.store.update_profile_fields(
                    session.user_id, values, birth.public_evidence()
                )
            session.runtime.store.save_web_birth(
                session.user_id,
                owner.birth.model_dump(mode="json"),
                owner.birth_version,
                resolved=resolved or {},
            )
            owner.resolved_birth = resolved

    def birth_profile(birth):
        location = selected_region(birth.location_id) if birth.location_id else None
        tz = (birth.clock_tz or location["tz"]) if location else None
        if location and location["tz"] == "Asia/Urumqi" and not birth.clock_tz:
            tz = None
        values = dict(
            birth_local_dt=(birth.date.isoformat() + (" " + birth.time if birth.time else ""))
            if birth.date
            else None,
            time_known=bool(birth.time) and not birth.unknown_time,
            birth_place=birth.place or None,
            location_id=location["location_id"] if location else None,
            tz=tz,
            lat=location["lat"] if location else None,
            lon=location["lon"] if location else None,
            gender=birth.gender or None,
            true_solar_time=birth.true_solar_time,
            zishi_rule=birth.zishi_rule,
            calendar_input="solar",
            dayun_time_basis="civil",
            lunar_date=None,
            leap_month=None,
        )
        return values, location

    def invalidate_birth(session):
        target = session.runtime.session
        dependent = any(target.state.get(k) for k in ("bazi_id", "chart_id", "daily_result"))
        dependent = (
            dependent
            or bool(set(target.state.get("specialist_facts", {})) & {"bazi", "astro", "daily"})
            or bool(
                set((session.reading or {}).get("output", {}).get("systems_used", []))
                & {"bazi", "astro", "daily"}
            )
        )
        if dependent:
            selected = {
                k: v
                for k, v in target.state.items()
                if k in ("selected_systems", "selected_spread", "ref_alias")
            }
            # Keep an unfinished draw even when its accompanying birth calculation is
            # corrected. The model must never silently redraw an existing set of cards.
            kept_tarot = target.state.get("specialist_facts", {}).get("tarot", {})
            pending_tarot = target.state.get("tarot_result") or kept_tarot.get("values", {}).get(
                "tarot_result"
            )
            if pending_tarot and not target.state.get("complete"):
                keep = {
                    k: target.state[k]
                    for k in (
                        "active_reading_id",
                        "parent_reading_id",
                        "question",
                        "question_message_index",
                        "seed",
                        "requested_spread",
                        "tarot_drawn",
                        "tarot_result",
                        "systems",
                    )
                    if k in target.state
                }
                signals = [
                    s for s in target.state.get("signals", []) if s["system"] == "tarot"
                ] or kept_tarot.get("signals", [])
                selected.update(
                    keep,
                    signals=signals,
                    complete=False,
                    allowed_refs={s["ref_id"] for s in signals},
                    kb_refs={s["kb_ref"] for s in signals},
                    facts=[c["name"] for c in pending_tarot["cards"]],
                    tarot_result=pending_tarot,
                    tarot_drawn=True,
                    kb_version=target.state.get("kb_version") or pending_tarot.get("kb_version"),
                )
                if kept_tarot:
                    selected["specialist_facts"] = {"tarot": kept_tarot}
            target.state = selected
            target.cache.clear()
            target.messages = [m for m in target.messages if m["role"] == "system"]
            session.reading = None
            session.birth_stale = True
            for message in session.messages:
                message["stale"] = True
        target.birth_binding = None
        target.birth_context = None
        target.birth_version_valid = None
        session.bound_birth = None

    def bind_birth(session, birth, public_birth=None, *, authoritative=False):
        runtime = session.runtime
        target = runtime.session
        target.profile = runtime.store.get_profile(session.user_id)
        target.birth_binding = None
        if not birth.date and not authoritative:
            return
        values, location = birth_profile(birth)
        changed = any(target.profile.get(k) != v for k, v in values.items())
        if session.bound_birth is not None and session.bound_birth.canonical() != birth.canonical():
            invalidate_birth(session)
        if changed:
            evidence_text = (
                public_birth.public_evidence()
                if public_birth is not None and public_birth.unknown_time
                else birth.evidence()
            )
            target.profile = runtime.store.update_profile_fields(
                session.user_id, values, evidence_text
            )
        target.birth_binding = {"profile": values, "location": location}
        session.bound_birth = birth.model_copy(deep=True)
        if location:
            target.state.setdefault("locations", {})[location["location_id"]] = location

    def shared_safety(session):
        owner = session.owner or session
        owner.safety_pending = session.runtime.session.safety_pending
        for context in family(owner):
            context.runtime.session.safety_pending = owner.safety_pending

    def available(session):
        if session.lock.locked():
            raise HTTPException(409, "正在解读，请等待本轮完成。")

    def state(session):
        reading = session.reading
        if reading:
            reading = sanitize_reading_for_client(
                {
                    **reading,
                    "responses": session.runtime.store.reading_responses(
                        session.user_id, reading["reading_id"]
                    ),
                    "stale": reading_is_stale(session, reading.get("birth_context")),
                }
            )
        owner = session.owner or session
        history, total = session.runtime.store.reading_page(session.user_id, limit=30)
        history = sanitize_history_items(session.runtime.store, session.user_id, history)
        return {
            "system": session.system,
            "instance": instance,
            "account": {
                **owner.account,
                "quota": accounts().quota(owner.user_id),
                "billing": billing().user_summary(owner.user_id),
            }
            if owner.account
            else None,
            "inbox_key": token_digest("inbox:" + owner.user_id) if owner.account else None,
            "session_epoch": session.runtime.session.id,
            "session_revision": session.session_revision,
            "birth_version": (session.owner or session).birth_version,
            "birth_stale": session.birth_stale,
            "followup_reading_id": session.runtime.session.pinned_reading_id,
            "provider": session.provider,
            "messages": session.messages,
            "birth": (session.owner or session).birth.model_dump(mode="json"),
            "reading": reading,
            "chart": session.chart,
            "name_analysis": session.name_analysis,
            "tarot_round": session.tarot_round,
            "safety_pending": session.runtime.session.safety_pending,
            "pending_cast": {
                "question": session.runtime.session.state["question"],
                "result": session.runtime.session.state["liuyao_result"],
            }
            if session.system == "liuyao"
            and not reading
            and session.runtime.session.state.get("liuyao_result")
            else None,
            "history": history,
            "history_total": total,
            "busy": session.lock.locked(),
        }

    def reading_is_stale(session, context):
        return bool(context) and context.get("version") != (session.owner or session).birth_version

    @app.get("/api/session")
    async def session_info(
        request: Request,
        response: Response,
        provider: Literal["configured", "demo"] = "configured",
        system: SystemName = "auto",
    ):
        session = resolve(request.cookies.get(COOKIE, ""), provider)
        if session is None:
            require_slot("guest")
            key = secrets.token_urlsafe(32)
            user_id = "web-" + secrets.token_hex(16)
            provider = "demo"
            session = BrowserSession(user_id, build(user_id, provider), provider)
            attach_progress(session)
            sessions[key] = session
            response.set_cookie(
                COOKIE,
                key,
                httponly=True,
                secure=public_origin is not None,
                samesite="strict",
                max_age=MAX_IDLE,
            )
        request.state.runtime_used = True
        touch(session)
        return state(context_for(session, system))

    def attach_progress(session):
        def listen(record):
            label = progress_label(record)
            if label and session.progress_active:
                if session.progress.full():
                    session.progress.get_nowait()
                session.progress.put_nowait({"label": label})

        session.runtime.tracer.listeners.append(listen)

    def progress_queue(session, identity):
        if not identity:
            return session.progress
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", identity):
            raise HTTPException(400, "进度请求编号无效")
        if identity == session.progress_id:
            return session.progress
        if identity not in session.progress_streams:
            if len(session.progress_streams) >= 8:
                raise HTTPException(429, "进度连接过多")
            session.progress_streams[identity] = asyncio.Queue(maxsize=128)
        return session.progress_streams[identity]

    @app.get("/api/progress")
    async def progress(request: Request, request_id: str = ""):
        session = get_session(request)
        queue = progress_queue(session, request_id)
        if request_id in session.progress_readers:
            raise HTTPException(409, "此请求已有进度连接")
        session.progress_readers.add(request_id)

        async def events():
            try:
                while not await request.is_disconnected():
                    if (
                        request_id == session.progress_id
                        and not session.progress_active
                        and queue.empty()
                    ):
                        yield "event: done\ndata: {}\n\n"
                        break
                    try:
                        item = await asyncio.wait_for(queue.get(), 15)
                    except TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if item is None:
                        yield "event: done\ndata: {}\n\n"
                        break
                    yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"

            finally:
                session.progress_readers.discard(request_id)
                if session.progress_streams.get(request_id) is queue:
                    session.progress_streams.pop(request_id, None)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/chat/receipt")
    async def acknowledge_reply(body: ReplyReceipt, request: Request):
        if not replies.acknowledge(
            body.request_id, body.receipt, request.cookies.get(COOKIE, ""), body.result
        ):
            raise HTTPException(404)
        return {"ok": True}

    @app.post("/api/liuyao")
    async def preview_cast(body: Cast, request: Request):
        session = get_session(request, "liuyao", require_epoch=True)
        available(session)
        if session.runtime.session.safety_pending:
            raise HTTPException(409, "请先在对话中确认此刻安全，再继续排卦。")
        return calculate(body)

    @app.put("/api/readings/{reading_id}/outcome")
    async def save_outcome(reading_id: str, body: OutcomeInput, request: Request):
        session = get_session(request, "liuyao", require_epoch=True)
        available(session)
        async with session.lock:
            store = session.runtime.store
            note = body.note.strip()
            if not store.save_outcome(session.user_id, reading_id, note, body.previous):
                saved = store.get_reading(session.user_id, reading_id)
                if not saved or "liuyao" not in saved["systems_used"]:
                    raise HTTPException(404, "找不到这份六爻解读。")
                raise HTTPException(409, "记录已在别处修改，请先复制草稿，再从足迹重新打开。")
            if session.reading and session.reading["reading_id"] == reading_id:
                session.reading["outcome_note"] = note
            return {"outcome_note": note}

    @app.post("/api/chat")
    async def chat(body: ChatInput, request: Request):
        row = request.state.reply
        row.feature = SYSTEM_LABELS.get(body.system, "问道")
        session = get_session(request, body.system)
        row.mode = "离线演示" if session.provider == "demo" else "真实模型"
        replies.publish()
        epoch = request.headers.get("x-zhiming-session-epoch")
        if epoch and epoch != session.runtime.session.id:
            raise HTTPException(
                409,
                {
                    "code": "session_changed",
                    "message": "对话已更新，问题尚未发送。请核对当前对话后重新发送。",
                },
            )
        owner = session.owner or session
        available(session)
        async with session.lock:
            # During a safety hold the user must be able to answer without casting.
            if body.system == "liuyao" and not (
                body.cast or body.reading_id or session.runtime.session.safety_pending
            ):
                raise HTTPException(422, "请提交完整六爻，追问只需指定原解读。")
            saved_target = None
            if body.reading_id:
                saved_target = session.runtime.store.get_reading(session.user_id, body.reading_id)
                if not saved_target:
                    raise HTTPException(404, "找不到这份解读。")
                if body.system != "auto" and body.system not in saved_target["systems_used"]:
                    raise HTTPException(422, "请在对应功能页面继续这份解读。")
                if "liuyao" in saved_target["systems_used"] and body.system != "liuyao":
                    raise HTTPException(422, "请在六爻问事页面追问原卦。")
            if body.cast and session.reading:
                raise HTTPException(409, "本次已解读，请刷新查看或重新起问。")
            identity = request.headers.get("x-zhiming-progress", "")
            queue = progress_queue(session, identity)
            session.progress = queue
            session.progress_id = identity
            if identity:
                session.progress_streams.pop(identity, None)
            while not session.progress.empty():
                session.progress.get_nowait()
            session.progress_active = True
            session.progress.put_nowait({"label": "正在理解你的问题"})
            uses_birth = False
            birth_version = None
            try:
                if body.picks:
                    # The first draw opens the round; a reply within it keeps its question and
                    # takes the latest choice, as Session.choose_picks does for the reading.
                    session.tarot_round = {
                        "question": (session.tarot_round or {}).get("question", body.message),
                        "spread": body.spread,
                        "picks": list(body.picks),
                    }
                # The direct/demo chart path also passes safety before any computation.
                safety_profile = {}
                if body.birth.location_id:
                    safety_profile["tz"] = selected_region(body.birth.location_id)["tz"]
                safety = await session.runtime.safety_response(body.message, safety_profile)
                shared_safety(session)
                if safety is not None:
                    row.outcome(safety.status)
                    session.messages.extend(
                        [
                            {"role": "user", "text": body.message, "system": body.system},
                            {
                                "role": "assistant",
                                "text": safety.text,
                                "status": safety.status,
                                "system": body.system,
                            },
                        ]
                    )
                    return {**state(session), "busy": False}
                chart_question = None
                effective_birth = body.birth
                resolved_birth = None
                if not saved_target:
                    session.runtime.session.pinned_reading_id = None
                if body.system in BIRTH_SYSTEMS and not saved_target:
                    async with owner.birth_lock:
                        if "birth" in body.model_fields_set:
                            share_birth(
                                session,
                                body.birth,
                                expected_birth_version(request, body.expected_birth_version),
                            )
                        else:
                            body.birth = owner.birth.model_copy(deep=True)
                            if (
                                body.birth.date
                                and body.birth.unknown_time
                                and owner.resolved_birth is None
                            ):
                                share_birth(session, body.birth, owner.birth_version)
                        resolved_birth = (
                            dict(owner.resolved_birth)
                            if body.birth.unknown_time and owner.resolved_birth
                            else None
                        )
                        effective_birth = effective_birth_of(body.birth, resolved_birth)
                        birth_version = owner.birth_version
                        owner.active_birth_requests.add(session.system)
                        uses_birth = True
                if body.system in ("bazi", "astro") and not saved_target:
                    try:
                        raw_chart = effective_birth.chart(body.system)
                        raw_chart["birth_version"] = birth_version
                        session.chart = sanitize_chart_for_client(
                            raw_chart, body.birth.model_dump(mode="json")
                        )
                    except NeedsInput as exc:
                        session.chart = None
                        chart_question = exc.question
                evidence = effective_birth.evidence()
                message = body.message
                if evidence and body.system in BIRTH_SYSTEMS and not saved_target:
                    message += "\n\n我在出生信息表中填写的资料：" + evidence + "。"
                session.runtime.session.state["selected_systems"] = (
                    [body.system] if body.system != "auto" else None
                )
                session.runtime.session.state["selected_spread"] = (
                    body.spread if body.system == "tarot" else None
                )
                if body.system == "tarot":
                    message += (
                        "\n我选择的牌阵为："
                        + {
                            "single": "单张牌",
                            "three_card": "三张牌",
                            "decision": "A/B二选一决策牌阵",
                        }[body.spread]
                        + "。"
                    )
                session.runtime.session.pinned_reading_id = body.reading_id
                if saved_target:
                    try:
                        restored = await session.runtime.registry.run(
                            "read_reading",
                            ReadInput(reading_id=body.reading_id),
                            session.runtime.session,
                        )
                    except (FileNotFoundError, ValueError) as exc:
                        raise HTTPException(
                            409, "这份解读的历史数据暂时无法恢复，请检查对应知识库版本。"
                        ) from exc
                    if not restored.ok:
                        raise HTTPException(409, "无法恢复这份解读，请刷新后重试。")
                    # run_turn appends the pending user question after this restoration.
                    session.runtime.session.state["question_message_index"] = len(
                        session.runtime.session.user_messages
                    )
                    if (
                        body.system == "liuyao"
                        and (session.reading or {}).get("reading_id") != body.reading_id
                    ):
                        session.messages.clear()
                    session.reading = {
                        "view": body.system,
                        "reading_id": body.reading_id,
                        "question": saved_target["question"],
                        "outcome_note": saved_target["outcome_note"],
                        "output": saved_target["output_json"],
                        "tarot": saved_target["tarot_json"],
                        "calculations": saved_target.get("calculations_json"),
                        "birth_context": saved_target.get("birth_context_json"),
                        "historical": True,
                    }
                    session.runtime.session.birth_binding = None
                    session.runtime.session.birth_version_valid = None
                    if body.system != "liuyao":
                        message += f"\n本次只追问历史解读 {body.reading_id}；请先read_reading读取该记录，不要重新计算。"
                elif body.system in BIRTH_SYSTEMS:
                    bind_birth(
                        session,
                        effective_birth,
                        public_birth=body.birth,
                        authoritative=body.system in ("bazi", "astro"),
                    )
                    birth_context = {
                        "version": birth_version,
                        "birth": body.birth.model_dump(mode="json"),
                    }
                    if resolved_birth and resolved_birth.get("resolved_time"):
                        birth_context["_sampled_time"] = resolved_birth["resolved_time"]
                    session.runtime.session.birth_context = birth_context
                    session.runtime.session.birth_version_valid = lambda: (
                        owner.birth_version == birth_version
                    )
                session.messages.append(
                    {"role": "user", "text": body.message, "system": body.system}
                )
                if session.provider == "demo" and (
                    body.system in DEMO_UNSUPPORTED
                    or (saved_target and body.system in ("bazi", "astro"))
                ):
                    # Never answer unsupported questions with unrelated tarot cards.
                    row.outcome("demo_unsupported")
                    session.messages.append(
                        {
                            "role": "assistant",
                            "text": DEMO_UNSUPPORTED.get(
                                body.system,
                                "历史解读已恢复；离线演示仅支持排盘，继续解读请切换真实模型后从足迹选择这份记录。",
                            ),
                            "status": "demo_unsupported",
                            "system": body.system,
                        }
                    )
                    return {**state(session), "busy": False}
                if session.provider == "demo" and body.system in ("bazi", "astro"):
                    if chart_question:
                        answer = chart_question
                    elif body.system == "bazi":
                        pillars = session.chart["result"]["pillars"]
                        answer = (
                            "你的"
                            + ("四柱" if "time" in pillars else "三柱")
                            + "为："
                            + "，".join(
                                label + str(pillars[key])
                                for key, label in (
                                    ("year", "年柱"),
                                    ("month", "月柱"),
                                    ("day", "日柱"),
                                    ("time", "时柱"),
                                )
                                if key in pillars
                            )
                            + "。日主为"
                            + session.chart["result"]["day_master"]
                            + "。"
                        )
                    else:
                        answer = (
                            "本命星盘已计算："
                            + "，".join(
                                p["body_zh"] + "在" + p["sign_zh"] + "座"
                                for p in session.chart["result"]["planets"][:2]
                            )
                            + "。"
                        )
                    answer += "\n当前为离线排盘，未调用模型解读；深度咨询可切换真实模型。"
                    row.outcome("chart_only")
                    session.messages.append(
                        {
                            "role": "assistant",
                            "text": answer,
                            "status": "chart_only",
                            "system": body.system,
                        }
                    )
                    return {**state(session), "busy": False}
                if body.system == "liuyao":
                    prepare(session.runtime, body.message, body.cast, saved_target)
                # Set on every request, so a choice never carries over to a later question.
                session.runtime.session.choose_picks(tuple(body.picks) if body.picks else None)
                try:
                    outcome = await asyncio.wait_for(
                        session.runtime.turn(message, safety_checked=True), timeout=360
                    )
                    session.last_birth = evidence
                except TimeoutError:
                    outcome = failure(
                        session.runtime.session,
                        "timeout",
                        "request_timeout",
                        "本轮达到请求时限，请稍后继续或缩小问题范围。",
                    )
                except Exception:
                    logger.exception("Browser turn failed")
                    outcome = None
                    answer = "这次解读暂时未能完成。请检查模型连接，或切换离线演示后重试。"
                if outcome:
                    answer = outcome.text or "本轮未形成解读，你可以补充信息后继续。"
                    redact_hhmm: str | None = None
                    redact_period = "unknown"
                    if saved_target:
                        saved_ctx = saved_target.get("birth_context_json") or {}
                        saved_birth = (
                            saved_ctx.get("birth") if isinstance(saved_ctx, dict) else None
                        ) or {}
                        if saved_birth.get("unknown_time"):
                            redact_hhmm = saved_ctx.get("_sampled_time")
                            redact_period = str(saved_birth.get("time_period") or "unknown")
                    elif (
                        body.system in BIRTH_SYSTEMS and body.birth.unknown_time and resolved_birth
                    ):
                        redact_hhmm = resolved_birth.get("resolved_time")
                        redact_period = str(body.birth.time_period or "unknown")
                    if redact_hhmm:
                        answer = redact_sampled_time_text(answer, redact_hhmm, redact_period)
                    if outcome.data.get("reading"):
                        session.tarot_round = None
                        saved = session.runtime.store.get_reading(
                            session.user_id, outcome.data["reading_id"]
                        )
                        session.reading = {
                            "view": body.system,
                            "reading_id": outcome.data["reading_id"],
                            "question": saved.get("question") if saved else None,
                            "output": saved["output_json"]
                            if body.system == "liuyao" and saved
                            else outcome.data["reading"],
                            "outcome_note": saved["outcome_note"] if saved else "",
                            "tarot": saved.get("tarot_json") if saved else None,
                            "calculations": saved.get("calculations_json") if saved else None,
                            "birth_context": saved.get("birth_context_json") if saved else None,
                            "historical": bool(saved_target),
                        }
                        session.birth_stale = False
                # Only this turn's outcome counts. A previous reading may still
                # be visible after an error or an empty model response.
                if outcome and outcome.text.strip():
                    row.outcome(outcome.status, (outcome.data.get("failure") or {}).get("reason"))
                else:
                    row.outcome("error" if outcome is None else "empty")
                session.messages.append(
                    {
                        "role": "assistant",
                        "text": answer,
                        "status": outcome.status if outcome else "error",
                        "failure": outcome.data.get("failure") if outcome else None,
                        "system": body.system,
                    }
                )
            finally:
                owner.touched = time.monotonic()
                if uses_birth:
                    async with owner.birth_lock:
                        owner.active_birth_requests.discard(session.system)
                session.progress_active = False
                if session.progress.full():
                    session.progress.get_nowait()
                session.progress.put_nowait(None)
        return state(session)

    @app.post("/api/new")
    async def new_chat(body: NewInput, request: Request):
        session = get_session(request, body.system)
        available(session)
        async with session.lock:
            await restart(session, body.provider)
        return state(session)

    async def restart(session, provider):
        """Start this feature's conversation afresh; the caller holds its lock."""
        require_model_account(session, provider)
        replacement = build(session.user_id, provider)
        replacement.session.safety_pending = session.runtime.session.safety_pending
        await close(session)
        session.runtime = replacement
        session.session_revision += 1
        attach_progress(session)
        session.provider = provider
        session.messages.clear()
        session.last_birth = ""
        session.reading = None
        session.chart = None
        session.tarot_round = None
        session.name_analysis = None
        session.bound_birth = None
        session.birth_stale = False

    def require_model_account(session, provider):
        if provider != "demo" and (session.owner or session).account is None:
            raise HTTPException(
                403,
                {
                    "code": "account_required",
                    "message": "请先登录账号使用真实模型；访客可使用离线演示。",
                },
            )

    @app.get("/api/readings/{reading_id}")
    async def reading(reading_id: str, request: Request):
        session = get_session(request)
        saved = session.runtime.store.get_reading(session.user_id, reading_id)
        if not saved:
            raise HTTPException(404, "找不到这份解读。")
        return sanitize_reading_for_client(
            {
                "reading_id": reading_id,
                "question": saved["question"],
                "output": saved["output_json"],
                "outcome_note": saved["outcome_note"],
                "tarot": saved["tarot_json"],
                "calculations": saved.get("calculations_json"),
                "birth_context": saved.get("birth_context_json"),
                "historical": True,
                "stale": reading_is_stale(session, saved.get("birth_context_json")),
                "responses": session.runtime.store.reading_responses(session.user_id, reading_id),
            }
        )

    @app.delete("/api/session")
    async def forget(request: Request):
        session = get_session(request)
        for context in family(session):
            available(context)
        async with session.lock:
            try:
                session.runtime.forget(compact=False)
            except OSError as exc:
                raise records_not_removed() from exc
            checkpoint_later()
            for context in family(session):
                context.session_revision += 1
                if context is not session:
                    # The database and traces are already removed for the shared identity.
                    context.runtime.session.profile = {"version": 0}
                    context.runtime.session.messages = [
                        {"role": "system", "content": context.runtime.system_prompt}
                    ]
                    context.runtime.session.state.clear()
                    context.runtime.session.cache.clear()
                    context.runtime.session.user_messages.clear()
                context.runtime.session.birth_binding = None
                context.runtime.session.pinned_reading_id = None
                context.runtime.session.birth_context = None
                context.runtime.session.birth_version_valid = None
                context.bound_birth = None
                context.birth_stale = False
                context.messages.clear()
                context.last_birth = ""
                context.reading = context.chart = context.tarot_round = context.name_analysis = None
            owner = session.owner or session
            owner.birth = BirthInfo()
            owner.resolved_birth = None
            owner.birth_version += 1
            # Keep the revision moving forward for pages that reload after a restart.
            session.runtime.store.save_web_birth(
                session.user_id,
                owner.birth.model_dump(mode="json"),
                owner.birth_version,
                resolved={},
            )
        return state(session)

    # ---------- History management ----------

    @app.get("/api/history")
    async def history_page(
        request: Request,
        system: Literal["", "bazi", "astro", "tarot", "name", "dream", "daily", "liuyao"] = "",
        q: str = Query("", max_length=100),
        offset: int = Query(0, ge=0),
        limit: int = Query(20, ge=1, le=50),
    ):
        # The filter names a system; the session itself is always the shared root.
        session = get_session(request, "auto")
        items, total = session.runtime.store.reading_page(
            session.user_id, system or None, q, offset, limit
        )
        items = sanitize_history_items(session.runtime.store, session.user_id, items)
        return {"items": items, "total": total, "offset": offset, "limit": limit}

    @app.delete("/api/readings/{reading_id}")
    async def delete_reading(reading_id: str, request: Request):
        session = get_session(request, "auto")
        async with every_lock(session):
            if not session.runtime.store.delete_reading(session.user_id, reading_id):
                raise HTTPException(404, "找不到这份解读，可能已被删除。")
            detach_readings(session, {reading_id})
        checkpoint_later()
        return {"deleted": [reading_id]}

    @app.delete("/api/readings")
    async def delete_all_readings(request: Request):
        session = get_session(request, "auto")
        async with every_lock(session):
            deleted = session.runtime.store.delete_readings(session.user_id)
            detach_readings(session, set(deleted))
        checkpoint_later()
        return {"deleted": deleted}

    @asynccontextmanager
    async def every_lock(session):
        """One critical section over every feature of the session family: no conversation
        runs, starts or reads its state while records are removed. A busy feature refuses
        the deletion instead of being waited for."""
        contexts = family(session)
        for context in contexts:
            available(context)
        async with AsyncExitStack() as stack:
            # Always the same order (root first); no other path holds more than one lock.
            for context in contexts:
                await stack.enter_async_context(context.lock)
            yield

    def detach_readings(root_session, reading_ids):
        """Under every_lock: nothing on the page, in a conversation or in the model's memory
        note may refer to deleted records. Clears state in memory; never rebuilds a runtime,
        so it cannot fail half-way for want of a model configuration."""
        scrub_traces(root_session.user_id, reading_ids)
        for context in family(root_session):
            if reading_ids:
                # Earlier rounds survive in messages even when the active reading changes.
                # Without per-message provenance, reset every loaded conversation rather
                # than sending deleted questions or answers to the model again.
                clear_conversation(context)
            refresh_memory(context)

    def clear_conversation(context):
        """What a new conversation starts with, keeping the runtime and its model client."""
        target = context.runtime.session
        if context.system == "liuyao":
            target.messages = [{"role": "system", "content": context.runtime.system_prompt}]
        else:
            target.messages = [m for m in target.messages if m["role"] == "system"]
        target.state.clear()
        target.cache.clear()
        target.user_messages.clear()
        target.pending_picks = None
        target.pinned_reading_id = None
        target.birth_binding = None
        target.birth_context = None
        target.birth_version_valid = None
        context.session_revision += 1
        context.messages.clear()
        context.last_birth = ""
        context.reading = None
        context.tarot_round = None
        context.bound_birth = None
        context.birth_stale = False

    def refresh_memory(context):
        target = context.runtime.session
        recent = context.runtime.store.recent_readings(context.user_id)
        for message in target.messages:
            if message["role"] == "system" and str(message.get("content", "")).startswith(
                MEMORY_NOTE
            ):
                message["content"] = memory_note(target.profile, recent)

    def scrub_traces(user_id, reading_ids):
        """Best effort: drop trace records tagged with deleted readings."""
        tracer = Tracer(root / config["paths"]["runs"])
        directory = tracer.user_dir(user_id).resolve()
        if not reading_ids or not directory.is_relative_to(tracer.root.resolve()):
            return
        for path in directory.glob("*.jsonl") if directory.is_dir() else ():
            try:
                lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
                kept = []
                for line in lines:
                    try:
                        tagged = json.loads(line).get("reading_id") in reading_ids
                    except (ValueError, AttributeError):
                        tagged = False
                    if not tagged:
                        kept.append(line)
                if len(kept) == len(lines):
                    continue
                if kept:
                    temporary = path.with_suffix(".scrub")
                    temporary.write_text("".join(kept), encoding="utf-8")
                    temporary.replace(path)
                else:
                    path.unlink()
            except OSError:
                logger.exception("Could not remove trace records of deleted readings")

    @app.get("/api/export")
    async def export_records(request: Request):
        session = get_session(request, "auto")
        owner = session.owner or session
        account = accounts().get(owner.user_id) if owner.account else None
        exported = sanitize_export_for_client(
            session.runtime.store.export_user(session.user_id),
            owner.resolved_birth,
        )
        payload = {
            "format": "zhiming-export",
            "format_version": 2,
            "exported_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
            "scope": EXPORT_SCOPE,
            "account": {k: v for k, v in account.items() if k != "user_id"} if account else None,
            "quota_request": quota_requests().get(owner.user_id) if account else None,
            "notifications": accounts().inbox.export(owner.user_id) if account else [],
            **exported,
        }
        day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="zhiming-records-{day}.json"',
                "Cache-Control": "no-store",
            },
        )

    # ---------- Accounts ----------

    def client_of(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def registration_pair(request: Request) -> str:
        address = client_of(request)
        try:
            ip = ipaddress.ip_address(address)
            address = (
                str(ip.ipv4_mapped or ip) if isinstance(ip, ipaddress.IPv6Address) else str(ip)
            )
        except ValueError:
            pass
        # Only the trusted ASGI client address is used, never a client-supplied forwarded header.
        return hmac.new(
            accounts().device_secret(),
            (address + "\0" + request.state.device).encode(),
            hashlib.sha256,
        ).hexdigest()

    def throttle(*limits):
        """limits: (key, attempts, window seconds); refuse while any is exhausted."""
        wait = max(limiter.retry_after(key, count, window) for key, count, window in limits)
        if wait:
            minutes = max(1, -(-wait // 60))
            raise HTTPException(
                429,
                {"code": "rate_limited", "message": f"尝试次数过多，请约 {minutes} 分钟后再试。"},
                headers={"Retry-After": str(wait)},
            )

    def require_account(session):
        owner = session.owner or session
        if owner.account is None:
            raise HTTPException(403, {"code": "account_required", "message": "请先登录账号。"})
        return owner

    def idle_guest(request: Request):
        """The browser's guest session, checked to be free before its records move."""
        key = request.cookies.get(COOKIE, "")
        current = sessions.get(key)
        if current is None:
            return idle_guests.get(token_digest(key))
        if current.account is not None:
            return None
        for context in family(current):
            if context.lock.locked():
                raise HTTPException(
                    409,
                    {"code": "busy", "message": "访客会话正在解读，请等待本轮完成后再登录。"},
                )
        return current

    def same_birth(first, second):
        try:
            return (
                BirthInfo.model_validate(first).canonical()
                == BirthInfo.model_validate(second).canonical()
            )
        except ValueError:
            return False

    def hand_over(guest, user_id, keep):
        """Import guest records without moving the originals before commit. Failed imports
        keep their originals and durably queue any unremovable copies for cleanup."""
        if guest is None:
            return {"readings": 0, "adopted_birth": False}
        if isinstance(guest, IdleSession):
            # Registration and import must work even if the guest pool is full.
            with closing(Store(root / config["paths"]["app_db"])) as store:
                return move_records(store, guest.user_id, user_id, keep)
        return move_records(guest.runtime.store, guest.user_id, user_id, keep)

    def move_records(store, guest_id, user_id, keep):
        if not keep:
            if not remove_trace_dir(guest_id):
                raise records_not_removed()
            store.forget(guest_id, compact=False)
            checkpoint_later()
            return {"readings": 0, "adopted_birth": False}
        try:
            copies = copy_traces(store, guest_id, user_id)
        except OSError as exc:
            raise HTTPException(
                503,
                {
                    "code": "records_not_moved",
                    "message": "访客记录暂时无法转入账号，原记录已保留；临时副本将自动清理，请稍后重试。",
                },
            ) from exc
        try:
            moved = store.merge_user(guest_id, user_id, same_birth, trace_copies=copies)
        except Exception:
            discard_trace_copies(store, guest_id, user_id)
            raise
        if not remove_trace_dir(guest_id):
            # Something is left in the guest's trace directory: an expired lease makes the
            # regular guest cleanup remove it, instead of leaving it behind for good.
            store.touch_web_identity(guest_id, time.time())
        checkpoint_later()
        live = accounts_live.get(user_id)
        if live is not None and moved["adopted_birth"]:
            # Signed in elsewhere with no birth yet: show the adopted one there too.
            restore_birth(live)
        return moved

    def records_not_removed():
        return HTTPException(
            503,
            {
                "code": "records_not_removed",
                "message": "记录暂时无法删除，没有做任何改动，请稍后重试。",
            },
        )

    def trace_dirs(source, target):
        tracer = Tracer(root / config["paths"]["runs"])
        base = tracer.root.resolve()
        old, new = tracer.user_dir(source).resolve(), tracer.user_dir(target).resolve()
        if not old.is_relative_to(base) or not new.is_relative_to(base):
            raise OSError("trace directory outside the trace root")
        return old, new

    def copy_traces(store, source, target):
        """Keep originals until the database commits. Journal copies before touching files,
        so even a failed rollback or a process crash has a durable cleanup path."""
        old, new = trace_dirs(source, target)
        if not old.is_dir():
            return []
        copies = []
        for path in sorted(old.glob("*.jsonl")):
            # Never reuse another attempt's destination, even when its cleanup is pending.
            destination = new / f"{path.stem}-{secrets.token_hex(16)}.jsonl"
            copies.append((path, destination))
        store.stage_trace_copies(source, target, [destination.name for _, destination in copies])
        try:
            new.mkdir(parents=True, exist_ok=True)
            for path, destination in copies:
                shutil.copyfile(path, destination)
        except OSError:
            discard_trace_copies(store, source, target)
            raise
        return [destination.name for _, destination in copies]

    def discard_trace_copies(store, source=None, target=None):
        """Retry uncommitted imports at startup and during ordinary cleanup. Queue entries
        survive failed unlink calls and deletion of either identity's business records."""
        for copy in store.pending_trace_copies():
            if source is not None and copy["source_user_id"] != source:
                continue
            if target is not None and copy["target_user_id"] != target:
                continue
            try:
                _, directory = trace_dirs(copy["source_user_id"], copy["target_user_id"])
                filename = copy["filename"]
                destination = (directory / filename).resolve()
                if Path(filename).name != filename or destination.parent != directory:
                    raise OSError("invalid trace copy path")
                destination.unlink(missing_ok=True)
            except OSError:
                logger.exception("Could not remove an uncommitted trace copy; cleanup will retry")
            else:
                store.clear_trace_copy(copy["target_user_id"], filename)

    def remove_trace_dir(user_id):
        old, _ = trace_dirs(user_id, user_id)
        try:
            if old.exists():
                shutil.rmtree(old)
        except OSError:
            logger.exception("Could not remove the guest trace directory")
            return False
        return True

    async def end_login(key):
        accounts().revoke(key)
        current = sessions.pop(key, None)
        extended.pop(key, None)
        if current is not None and not keys_of(current):
            if not any(c.lock.locked() for c in family(current)):
                await release(current)

    def signed_in(account, moved, status=200):
        now = time.time()
        token = accounts().open_session(account["user_id"], now, now + ACCOUNT_IDLE)
        response = JSONResponse(
            {"account": public_account(account), "moved_readings": moved["readings"]},
            status_code=status,
        )
        response.set_cookie(
            COOKIE,
            token,
            httponly=True,
            secure=public_origin is not None,
            samesite="strict",
            max_age=ACCOUNT_IDLE,
        )
        return response

    async def replace_identity(key, guest):
        if isinstance(guest, IdleSession):
            idle_guests.pop(token_digest(key))
        elif guest is not None:
            await release(guest)
        elif key:
            await end_login(key)

    @app.get("/api/account")
    async def account_info(request: Request):
        """Who this browser is, without creating a session."""
        key = request.cookies.get(COOKIE, "")
        current = sessions.get(key)
        if guest := idle_guests.get(token_digest(key)):
            with closing(Store(root / config["paths"]["app_db"])) as store:
                _, total = store.reading_page(guest.user_id, limit=1)
                birth = store.get_web_birth(guest.user_id)
            return {
                "account": None,
                "guest": {"readings": total, "birth": bool(birth and birth[0].get("date"))},
                "registration_free_tokens": accounts().registration_allowance(),
            }
        if current is None:
            user_id = accounts().session_user(key, time.time()) if key else None
            account = accounts().get(user_id) if user_id else None
            return {
                "account": public_account(account) if account else None,
                "guest": None,
                "registration_free_tokens": accounts().registration_allowance(),
            }
        if current.account is not None:
            return {
                "account": {
                    **current.account,
                    "quota": accounts().quota(current.user_id),
                    "billing": billing().user_summary(current.user_id),
                },
                "guest": None,
                "registration_free_tokens": accounts().registration_allowance(),
            }
        _, total = current.runtime.store.reading_page(current.user_id, limit=1)
        return {
            "account": None,
            "guest": {"readings": total, "birth": bool(current.birth.date)},
            "registration_free_tokens": accounts().registration_allowance(),
        }

    @app.post("/api/account/register")
    async def register(body: Registration, request: Request):
        client = "register:" + client_of(request)
        throttle((client, 10, 3600))
        if not body.accept_privacy:
            raise HTTPException(
                422,
                {"code": "privacy_consent_required", "message": "请先阅读并同意《隐私说明》。"},
            )
        email = check_email(body.email)
        check_password(body.password, email)
        # Counted from here: typos above are free, probing for taken emails is not.
        limiter.record(client)
        if accounts().credentials(email):
            raise AccountError("email_taken", "该邮箱已被注册，请直接登录或换一个邮箱。")
        pair = registration_pair(request)
        wait = accounts().registration_wait(pair, time.time())
        if wait:
            raise HTTPException(
                429,
                {
                    "code": "registration_limited",
                    "message": "同一 IP 下的此设备，7 天内只能注册一个账号，请登录已有账号。",
                },
                headers={"Retry-After": str(wait)},
            )
        password_hash = await asyncio.to_thread(hash_password, body.password)
        # From here on nothing awaits until the records have moved.
        guest = idle_guest(request)
        account = accounts().create(email, password_hash, pair_hash=pair, registered_at=time.time())
        key = request.cookies.get(COOKIE, "")
        try:
            moved = hand_over(guest, account["user_id"], body.keep_guest_records)
        except BaseException:
            # Nothing moved: remove the new, empty account so the email can be used again.
            accounts().undo_registration(account["user_id"])
            raise
        await replace_identity(key, guest)
        return signed_in(account, moved, status=201)

    @app.post("/api/account/login")
    async def sign_in(body: Credentials, request: Request):
        name = "login:" + email_key(body.email)
        client = "login-client:" + client_of(request)
        throttle((name, 5, 900), (client, 20, 900))
        found = accounts().credentials(body.email)
        if found is None:
            await asyncio.to_thread(dummy_verify, body.password)
        if found is None or not await asyncio.to_thread(verify_password, body.password, found[1]):
            limiter.record(name)
            limiter.record(client)
            raise HTTPException(
                401, {"code": "invalid_credentials", "message": "邮箱或密码不正确。"}
            )
        limiter.reset(name)
        account = found[0]
        guest = idle_guest(request)
        key = request.cookies.get(COOKIE, "")
        moved = hand_over(guest, account["user_id"], body.keep_guest_records)
        await replace_identity(key, guest)
        return signed_in(account, moved)

    @app.post("/api/account/logout")
    async def sign_out(request: Request):
        key = request.cookies.get(COOKIE, "")
        current = sessions.get(key)
        if (current is not None and current.account is None) or token_digest(key) in idle_guests:
            raise HTTPException(400, {"code": "not_signed_in", "message": "当前是访客身份。"})
        if key:
            await end_login(key)
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, secure=public_origin is not None, samesite="strict")
        return response

    @app.post("/api/account/password")
    async def change_password(body: PasswordChange, request: Request):
        session = get_session(request, "auto")
        owner = require_account(session)
        attempts = "secret:" + owner.user_id
        throttle((attempts, 5, 900))
        current = accounts().password_hash(owner.user_id) or ""
        if not await asyncio.to_thread(verify_password, body.current_password, current):
            limiter.record(attempts)
            raise HTTPException(403, {"code": "wrong_password", "message": "当前密码不正确。"})
        check_password(body.new_password, owner.account["email"])
        new_hash = await asyncio.to_thread(hash_password, body.new_password)
        accounts().set_password(owner.user_id, new_hash)
        limiter.reset(attempts)
        key = request.cookies.get(COOKIE, "")
        ended = set(accounts().revoke_others(owner.user_id, key))
        for other in [k for k, s in sessions.items() if s is owner and token_digest(k) in ended]:
            sessions.pop(other, None)
        return {"ok": True, "signed_out_elsewhere": len(ended)}

    @app.post("/api/account/delete")
    async def delete_account(body: PasswordConfirmation, request: Request):
        session = get_session(request, "auto")
        owner = require_account(session)
        attempts = "secret:" + owner.user_id
        throttle((attempts, 5, 900))
        current = accounts().password_hash(owner.user_id) or ""
        if not await asyncio.to_thread(verify_password, body.password, current):
            limiter.record(attempts)
            raise HTTPException(403, {"code": "wrong_password", "message": "密码不正确。"})
        async with every_lock(owner):
            # Traces, then records, then the account: a failure leaves the account usable.
            try:
                owner.runtime.forget(compact=False)
            except OSError as exc:
                raise records_not_removed() from exc
            accounts().delete(owner.user_id)
        checkpoint_later()
        await release(owner)
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, secure=public_origin is not None, samesite="strict")
        return response

    # ---------- Free-quota requests ----------

    def quota_request_user(request: Request) -> str | None:
        key = request.cookies.get(COOKIE, "")
        return accounts().session_user(key, time.time()) if key and len(key) <= 128 else None

    @app.get("/api/quota-offer")
    async def quota_offer():
        return quota_requests().offer()

    @app.get("/api/quota-request")
    async def quota_request(request: Request):
        user_id = quota_request_user(request)
        if user_id is None:
            return problem(403, "account_required", "请先登录账号。")
        return {
            "offer": quota_requests().offer(),
            "request": quota_requests().get(user_id),
            "quota": accounts().quota(user_id),
        }

    @app.post("/api/quota-request")
    async def submit_quota_request(body: QuotaRequestInput, request: Request):
        user_id = quota_request_user(request)
        if user_id is None:
            return problem(403, "account_required", "请先登录账号。")
        return quota_requests().submit(
            user_id,
            body.source,
            body.github_login,
            body.message,
            body.revision,
            fork_url=body.fork_url,
        )

    # ---------- Billing (Afdian) ----------

    @app.get("/api/billing/plans")
    async def billing_plans():
        return {
            "enabled": resolved_afdian.enabled,
            "creator_url": resolved_afdian.creator_url,
            "plans": resolved_afdian.public_plans(),
            "free_registration_tokens": accounts().registration_allowance(),
            "rules": [
                f"新注册账号赠送永久 {accounts().registration_allowance():,} Tokens，不按月清零。",
                "Zhiming Plus / ZhiMing Pro 额度自订阅时刻起至下月同日同时刻有效，系统优先扣减即将到期的月度额度。",
                "同周期内重复订阅或升级，新额度将直接叠加到账户中；一盏清茶为纯赞赏支持，不含额外 Token 额度，账号页展示致谢徽章。",
                "从知命站内跳转爱发电支付会自动关联账号到账；若直接从爱发电主页发电，请在备注填写你的知命注册邮箱，也可在本页输入订单号自助补录。",
            ],
        }

    @app.get("/api/billing/status")
    async def billing_status(request: Request):
        session = get_session(request, "auto")
        owner = require_account(session)
        return {
            "quota": accounts().quota(owner.user_id),
            "billing": billing().user_summary(owner.user_id),
            "plans": resolved_afdian.public_plans(),
        }

    @app.post("/api/billing/afdian/checkout")
    async def afdian_checkout(body: AfdianCheckoutInput, request: Request):
        session = get_session(request, "auto")
        owner = require_account(session)
        key = "afdian-checkout:" + owner.user_id
        throttle((key, 20, 600))
        limiter.record(key)
        return billing().create_checkout(owner.user_id, body.plan_key)

    @app.post("/api/billing/afdian/sync")
    async def afdian_user_sync(request: Request):
        session = get_session(request, "auto")
        owner = require_account(session)
        key = "afdian-sync:" + owner.user_id
        throttle((key, 3, 60))
        limiter.record(key)
        summary = await afdian.sync_recent(max_pages=1)
        return {
            "sync": summary,
            "quota": accounts().quota(owner.user_id),
            "billing": billing().user_summary(owner.user_id),
        }

    @app.post("/api/billing/afdian/claim")
    async def afdian_claim(body: AfdianClaimInput, request: Request):
        session = get_session(request, "auto")
        owner = require_account(session)
        key = "afdian-claim:" + owner.user_id
        throttle((key, 8, 900))
        limiter.record(key)
        result = await afdian.claim_order(owner.user_id, owner.account["email"], body.out_trade_no)
        return {
            "order": result,
            "quota": accounts().quota(owner.user_id),
            "billing": billing().user_summary(owner.user_id),
        }

    @app.post("/api/webhooks/afdian/{secret}", include_in_schema=False)
    async def afdian_webhook(secret: str, request: Request):
        if not resolved_afdian.verify_webhook_secret(secret):
            raise HTTPException(404)
        client_key = "afdian-webhook:" + client_of(request)
        throttle((client_key, 120, 60))
        limiter.record(client_key)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return await afdian.handle_webhook(payload)

    @app.get("/api/locations")
    async def locations(parent: str | None = None):
        return {"options": region_options(parent)}

    @app.get("/api/locations/{identity}")
    async def location(identity: str):
        try:
            return selected_region(identity)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/calendar/lunar-year")
    async def calendar_lunar_year(year: int = Query(..., ge=1850, le=2100)):
        try:
            return {"year": year, "months": lunar_year_months(year)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/calendar/lunar-to-solar")
    async def calendar_lunar_to_solar(
        year: int = Query(..., ge=1850, le=2100),
        month: int = Query(..., ge=-12, le=12),
        day: int = Query(..., ge=1, le=30),
    ):
        if month == 0:
            raise HTTPException(422, "无效的农历月份。")
        try:
            months = lunar_year_months(year)
            spec = next((item for item in months if item["month"] == month), None)
            if spec is None or day > spec["days"]:
                raise ValueError("所选农历日期不存在，请核对月份与日数。")
            lunar = Lunar.fromYmd(year, month, day)
            solar = lunar.getSolar()
            gregorian = CalendarDate(solar.getYear(), solar.getMonth(), solar.getDay())
            today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
            if not CalendarDate(1850, 1, 1) <= gregorian <= today:
                raise ValueError("换算后的公历日期超出允许范围。")
            month_cn = lunar.getMonthInChinese()
            if lunar.getMonth() < 0 and not month_cn.startswith("闰"):
                month_cn = "闰" + month_cn
            label = f"{lunar.getYearInGanZhi()}年{month_cn}月{lunar.getDayInChinese()}"
            return {
                "solar": gregorian.isoformat(),
                "lunar_label": label,
            }
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/calendar/solar-to-lunar")
    async def calendar_solar_to_lunar(date: CalendarDate):
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        if not CalendarDate(1850, 1, 1) <= date <= today:
            raise HTTPException(422, "日期超出允许范围。")
        lunar = Solar.fromYmdHms(date.year, date.month, date.day, 12, 0, 0).getLunar()
        month_cn = lunar.getMonthInChinese()
        if lunar.getMonth() < 0 and not month_cn.startswith("闰"):
            month_cn = "闰" + month_cn
        label = f"{lunar.getYearInGanZhi()}年{month_cn}月{lunar.getDayInChinese()}"
        return {
            "year": lunar.getYear(),
            "month": lunar.getMonth(),
            "day": lunar.getDay(),
            "leap": lunar.getMonth() < 0,
            "lunar_label": label,
        }

    @app.post("/api/chart")
    async def chart(body: ChartInput, request: Request):
        session = get_session(request, body.system)
        available(session)
        async with session.lock:
            if session.runtime.session.safety_pending:
                return {
                    **state(session),
                    "busy": False,
                    "chart": None,
                    "question": "请先在对话中确认此刻安全，再继续排盘。",
                    "code": "safety_confirmation_required",
                }
            owner = session.owner or session
            async with owner.birth_lock:
                share_birth(
                    session,
                    body.birth,
                    expected_birth_version(request, body.expected_birth_version),
                )
                effective = effective_birth_of(body.birth, owner.resolved_birth)
                session.chart = None
                try:
                    raw_chart = effective.chart(body.system)
                    raw_chart["birth_version"] = owner.birth_version
                    session.chart = sanitize_chart_for_client(
                        raw_chart, body.birth.model_dump(mode="json")
                    )
                except NeedsInput as exc:
                    return {
                        **state(session),
                        "busy": False,
                        "question": exc.question,
                        "code": exc.code,
                    }
        return state(session)

    @app.put("/api/birth")
    async def save_birth(body: BirthInfo, request: Request):
        session = get_session(request)
        available(session)
        async with session.lock:
            async with (session.owner or session).birth_lock:
                share_birth(session, body, expected_birth_version(request))
        return state(session)

    @app.post("/api/name")
    async def name_grids(body: NameQuery, request: Request):
        session = get_session(request, "name")
        available(session)
        if session.runtime.session.safety_pending:
            return {
                "result": None,
                "question": "请先在对话中确认此刻安全，再继续测名。",
                "code": "safety_confirmation_required",
            }
        try:
            result = analyze(body.surname, body.given, body.forms)
        except UnihanMissing as exc:
            raise HTTPException(503, "缺少康熙笔画数据，请先运行 scripts.fetch_data。") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if result["status"] != "ok":
            chars = "、".join(f"“{c}”" for c in result["unknown"])
            return {
                "result": None,
                "question": f"无法确定{chars}的康熙笔画，请确认写法（可提供繁体或常用异体）；不会猜测笔画。",
                "code": "unknown_name_char",
            }
        result["elements"] = {grid: element(number) for grid, number in result["grids"].items()}
        # Keep the original choices so confirmed variants can still be changed after navigation.
        choices = (
            analyze(body.surname, body.given).get("ambiguities", [])
            if body.forms
            else result["ambiguities"]
        )
        session.name_analysis = {"result": result, "forms": dict(body.forms), "choices": choices}
        return {"result": result}

    @app.post("/api/almanac")
    async def day_almanac(body: AlmanacInput, request: Request):
        client_key = "almanac:" + client_of(request)
        throttle((client_key, 90, 60))
        limiter.record(client_key)
        session = get_session(request, "daily")
        day = body.date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        day_master, question, birth_preview = None, None, None
        if body.birth.date and body.birth.location_id:
            if session.runtime.session.safety_pending:
                question = "请先在对话中确认此刻安全，再查看个人流日。"
            else:
                try:
                    owner = session.owner or session
                    if body.birth.unknown_time:
                        almanac_resolved = None
                        if body.birth.canonical() == owner.birth.canonical():
                            if owner.resolved_birth is not None:
                                almanac_resolved = owner.resolved_birth
                            else:
                                async with owner.birth_lock:
                                    if body.birth.canonical() == owner.birth.canonical():
                                        if owner.resolved_birth is None:
                                            share_birth(session, owner.birth, owner.birth_version)
                                        almanac_resolved = owner.resolved_birth
                        if almanac_resolved is None:
                            almanac_resolved = {
                                "resolved_time": sample_birth_time(
                                    body.birth.date,
                                    body.birth.time_period or "unknown",
                                    birth_clock_tz(body.birth),
                                )
                            }
                        effective = effective_birth_of(body.birth, almanac_resolved)
                    else:
                        effective = body.birth
                    bazi_res = effective.chart("bazi")["result"]
                    day_master = bazi_res["day_master"] or None
                    astro_preview = None
                    try:
                        astro_res = effective.chart("astro")["result"]
                        planets = astro_res.get("planets") or []
                        sun = next((p for p in planets if p.get("body") == "Sun"), None)
                        asc = astro_res.get("asc") if not body.birth.unknown_time else None
                        aspects = sorted(
                            astro_res.get("aspects") or [], key=lambda item: item.get("orb", 99)
                        )[:8]
                        astro_preview = {
                            "sun_sign_zh": f"{sun['sign_zh']}座" if sun else None,
                            "asc_sign_zh": f"{asc['sign_zh']}座" if asc else None,
                            "asc_lon": round(asc["lon"], 1) if asc else 0.0,
                            "planets": [
                                {
                                    "body": p["body"],
                                    "lon": round(p["lon"], 1),
                                    "sign_zh": p["sign_zh"],
                                }
                                for p in planets
                            ],
                            "aspects": [
                                {"a": asp["a"], "b": asp["b"], "type": asp["type"]}
                                for asp in aspects
                            ],
                        }
                    except Exception:
                        astro_preview = None
                    birth_preview = {
                        "bazi": {
                            "pillars": bazi_res.get("pillars") or {},
                            "day_master": day_master,
                            "unknown_time": bool(body.birth.unknown_time),
                        },
                        "astro": astro_preview,
                    }
                except NeedsInput as exc:
                    question = exc.question
        return {
            **almanac(day, day_master, session.runtime.kb),
            "question": question,
            "birth_preview": birth_preview,
        }

    @app.get("/")
    async def index(request: Request):
        # Only a signed-in account skips the entrance; guests see the login option first.
        key = request.cookies.get(COOKIE, "")
        if key and accounts().session_user(key, time.time()):
            return RedirectResponse("/ask", status_code=303)
        # Never cache the entrance: the answer depends on whether the session is alive.
        return FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-store"})

    @app.get("/login", include_in_schema=False)
    async def login():
        return FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-store"})

    @app.get("/privacy", include_in_schema=False)
    async def privacy():
        return FileResponse(STATIC / "privacy.html")

    @app.get("/quota-request", include_in_schema=False)
    async def quota_request_page(request: Request):
        if quota_request_user(request) is None:
            return RedirectResponse("/login?next=/quota-request", status_code=303)
        return FileResponse(STATIC / "quota-request.html", headers={"Cache-Control": "no-store"})

    @app.get("/billing", include_in_schema=False)
    async def billing_page():
        return FileResponse(STATIC / "billing.html")

    @app.get("/pricing", include_in_schema=False)
    async def pricing_redirect():
        return RedirectResponse("/billing", status_code=302)

    def page(filename):
        async def serve():
            return FileResponse(STATIC / filename)

        return serve

    for slug, filename in PAGES.items():
        app.add_api_route(f"/{slug}", page(filename), methods=["GET"], include_in_schema=False)

    async def drop_logins(user_id, ended):
        """After an administrator ends an account's logins, forget them in memory too."""
        idle_accounts.pop(user_id, None)
        for key in [k for k, s in sessions.items() if s.account and token_digest(k) in ended]:
            sessions.pop(key, None)
            extended.pop(key, None)
        current = accounts_live.get(user_id)
        if current is not None and not keys_of(current):
            if not any(c.lock.locked() for c in family(current)):
                await release(current)

    def current_account(request: Request):
        # The console must remain accessible when both consultation pools are full.
        key = request.cookies.get(COOKIE, "")
        user_id = accounts().session_user(key, time.time()) if key and len(key) <= 128 else None
        account = accounts().get(user_id) if user_id else None
        if not account:
            return None
        request.state.account_access = True
        return SimpleNamespace(user_id=user_id, account=account)

    def inbox_owner(request: Request):
        current = current_account(request)
        if not current:
            raise HTTPException(403, "请先登录账号查看站内通知。")
        if request.headers.get("x-zhiming-inbox") != token_digest("inbox:" + current.user_id):
            raise HTTPException(409, "账号已切换，请刷新后重试。")
        return current.user_id

    @app.get("/api/inbox/unread")
    async def unread_notices(request: Request):
        return {"unread": accounts().inbox.unread(inbox_owner(request))}

    @app.get("/api/inbox")
    async def inbox_page(
        request: Request,
        before: int = Query(2**63 - 1, ge=1, le=2**63 - 1),
        viewing: int = Query(0, ge=0, le=2**63 - 1),
    ):
        return accounts().inbox.page(inbox_owner(request), before, viewing)

    @app.post("/api/inbox/read-all")
    async def mark_inbox_read(request: Request, through: int = Query(..., ge=1, le=2**63 - 1)):
        return accounts().inbox.read_all(inbox_owner(request), through)

    @app.post("/api/inbox/{notice_id}/read")
    async def read_notice(notice_id: int, request: Request):
        user = inbox_owner(request)
        item = accounts().inbox.open(user, notice_id) if 0 < notice_id < 2**63 else None
        if not item:
            raise HTTPException(404, "这条通知不存在或已撤回。")
        return item

    def session_stats():
        pools = {}
        now = time.monotonic()
        for name, pool in effective_pools().items():
            roots = pool_roots(name)
            busy = sum(in_use(s) for s in roots)
            pools[name] = {
                "live": len(roots),
                "busy": busy,
                "available": available_slots(name),
                "reclaimable": sum(
                    1
                    for s in roots
                    if now - s.touched >= pool.pressure_idle_s and not in_use(s) and keys_of(s)
                ),
                "limit": pool.limit,
                "high_water": pool.high_water,
                "idle_s": pool.idle_s,
                "pressure_idle_s": pool.pressure_idle_s,
                "evictions": evictions[name],
                "refusals": refusals[name],
                "last_refused_at": last_refused_at[name],
            }
        return {
            "live_sessions": len(live_roots()),
            "session_pools": pools,
            "session_policy": {
                "revision": session_policy()[0],
                "capacity": SESSION_CAPACITY,
                "defaults": {k: p.settings() for k, p in default_pools().items()},
            },
        }

    install_admin(
        app,
        AdminContext(
            accounts=accounts,
            quota_requests=quota_requests,
            current=current_account,
            drop_logins=drop_logins,
            configure_sessions=configure_sessions,
            reclaim_sessions=reclaim_sessions,
            replies=replies,
            gate=gate,
            probe=probe,
            afdian=afdian,
            admins=admins,
            monitor_token=monitor_token,
            monitor_status=monitor_status,
            release_file=release_file,
            data_dir=(root / config["paths"]["app_db"]).parent,
            stats=lambda: {
                "instance": instance,
                "started_at": started,
                "uptime_s": round(time.time() - started),
                **session_stats(),
            },
        ),
    )

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


if __name__ == "__main__":
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="知命 · 本地网页版")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--public-origin", help="公开访问的 HTTPS 地址（不含路径）")
    parser.add_argument("--share-password-file", type=Path, help="可选的本地访问口令文件")
    parser.add_argument(
        "--admin-ids",
        default=os.environ.get("ZHIMING_ADMIN_IDS"),
        help="可打开 /admin 管理页的账号 ID（acct-…），逗号分隔（默认读取 ZHIMING_ADMIN_IDS）；"
        "用 python -m ops.admin resolve 账号名 查询",
    )
    args = parser.parse_args()
    password = (
        args.share_password_file.read_text(encoding="utf-8").strip()
        if args.share_password_file
        else None
    )
    uvicorn.run(
        create_web_app(
            public_origin=args.public_origin,
            share_password=password,
            admin_ids=args.admin_ids,
            monitor_token=os.environ.get("ZHIMING_MONITOR_TOKEN") or None,
        ),
        host="127.0.0.1",
        port=args.port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )
