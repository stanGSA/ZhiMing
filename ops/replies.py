"""Per-question, process-local reply status. Never retain messages or model output."""

from __future__ import annotations

import asyncio
import hmac
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from memory.accounts import token_digest

# Only fixed labels can enter the admin feed, including on provider errors.
REPLIES = {
    "submit_reading": "解读完成",
    "text": "文字回复",
    "ask_user": "请用户补充信息",
    "chart_only": "离线排盘",
    "crisis_support": "支持性回复",
}
FAILURES = {
    "free_quota_exhausted": "账号额度不足",
    "account_suspended": "账号已暂停调用",
    "site_budget_exhausted": "全站预算已用完",
    "model_paused": "模型服务暂停",
    "model_busy": "模型排队超时",
    "quota_exhausted": "额度受限",
    "usage_unavailable": "模型未返回用量",
    "request_timeout": "本轮处理超时",
    "timeout": "本轮处理超时",
    "provider_timeout": "模型响应超时",
    "rate_limit": "模型服务限流",
    "authorization": "模型授权失败",
    "provider_unavailable": "模型服务不可用",
    "model_error": "模型调用失败",
    "context_limit": "上下文超限",
    "output_truncated": "模型输出被截断",
    "retry_limit": "重复处理失败",
    "limit_reached": "已达处理上限",
    "token_budget": "本轮用量超限",
    "step_limit": "已达步骤上限",
    "demo_unsupported": "离线演示不支持此功能",
    "busy": "会话容量已满",
    "session_changed": "会话已更新，请重新发送",
    "session_expired": "会话已过期",
    "birth_conflict": "生辰数据已更新",
    "error": "解读异常",
}
HTTP_ERRORS = {
    0: "请求中断",
    400: "请求参数有误",
    401: "未登录或会话已过期",
    403: "请求受限",
    404: "找不到相关记录",
    409: "会话忙或状态已更新",
    422: "输入校验未通过",
    429: "请求过于频繁",
    500: "服务内部错误",
    503: "服务暂时不可用",
}


@dataclass
class Reply:
    request_id: str
    account_id: str | None
    binding: str
    started_at: float = field(default_factory=time.time)
    started: float = field(default_factory=time.monotonic)
    feature: str = "—"
    mode: str = "—"
    status: str = "processing"
    detail: str = "正在处理"
    elapsed_ms: int | None = None
    http_status: int | None = None
    receipt: str = ""
    display: str = ""

    def outcome(self, status: str, reason: str | None = None):
        if status in REPLIES and not reason:
            self.status = "generated"
            self.detail = REPLIES[status]
        else:
            self.status = "failed"
            self.detail = FAILURES.get(reason) or FAILURES.get(status, "未生成有效回复")

    def public(self, names):
        if self.account_id:
            who = names.get(self.account_id, "已注销账号")
        else:
            who = f"访客 · {self.binding[:6]}" if self.binding else "未识别"
        return {
            "id": self.request_id,
            "who": who,
            "feature": self.feature,
            "mode": self.mode,
            "started_at": self.started_at,
            "elapsed_ms": self.elapsed_ms,
            "status": self.status if self.elapsed_ms is not None else "processing",
            "detail": self.detail if self.elapsed_ms is not None else "正在处理",
            "http_status": self.http_status,
            "display": self.display,
        }


class ReplyFeed:
    """One row per POST, independent of retries, model calls and SSE subscribers."""

    limit = 100

    def __init__(self):
        self.active: dict[str, Reply] = {}
        self.recent: OrderedDict[str, Reply] = OrderedDict()
        self.changed = asyncio.Event()

    def publish(self):
        # Replace rather than clear so slow subscribers cannot miss a change.
        self.changed.set()
        self.changed = asyncio.Event()

    def begin(self, request_id, account_id, cookie):
        row = Reply(request_id, account_id, token_digest(cookie) if cookie else "")
        self.active[request_id] = row
        self.publish()
        return row

    def finish(self, row, http_status):
        self.active.pop(row.request_id, None)
        row.elapsed_ms = max(0, round((time.monotonic() - row.started) * 1000))
        row.http_status = http_status
        if http_status != 200 or row.status == "processing":
            if row.status != "failed" or http_status in (0, 500):
                row.detail = HTTP_ERRORS.get(http_status, "请求未完成")
            row.status = "failed"
        elif row.binding:
            # Only the original response gets this capability. A request id alone
            # (including one seen by an administrator) cannot confirm rendering.
            row.receipt = secrets.token_urlsafe(24)
            row.display = "pending"
        self.recent[row.request_id] = row
        if len(self.recent) > self.limit:
            self.recent.popitem(last=False)
        self.publish()

    def acknowledge(self, request_id, receipt, cookie, result):
        row = self.recent.get(request_id)
        if not (row and row.receipt and cookie):
            return False
        if not hmac.compare_digest(row.receipt, receipt) or not hmac.compare_digest(
            row.binding, token_digest(cookie)
        ):
            return False
        if row.display != "pending":
            return row.display == result
        row.display = result
        if row.status == "generated":
            row.status = "success" if result == "shown" else "failed"
            if result != "shown":
                row.detail = "页面状态已更新" if result == "stale" else "页面显示出错"
        self.publish()
        return True

    def snapshot(self, store):
        rows = [*reversed(self.active.values()), *reversed(self.recent.values())]
        ids = {r.account_id for r in rows if r.account_id}
        names = {}
        if ids:
            marks = ",".join("?" for _ in ids)
            names = dict(
                store.db.execute(
                    f"SELECT user_id, username FROM accounts WHERE user_id IN ({marks})", tuple(ids)
                )
            )
        return {
            "generated_at": time.time(),
            "limit": self.limit,
            "rows": [row.public(names) for row in rows],
        }
