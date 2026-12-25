"""Admin console API, health check and the monitor's metrics endpoint.

Only the account ids listed in ``ZHIMING_ADMIN_IDS`` see the console; everyone else gets 404.
Rights follow the id, never the name: account names become free again when an account is
deleted, ids are random and never reused. The monitor reads ``/api/ops/metrics`` from the
same host with a bearer token; it never needs a browser session.
State-changing requests pass the web app's Origin and client-header checks like any other.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    model_validator,
)

from harness.metering import ConcurrencyGate
from memory.accounts import AccountStore, username_key
from memory.costs import SettingsError
from memory.inbox import ConfirmSend, Draft
from memory.quota_requests import QuotaRequests
from ops.replies import ReplyFeed

STATIC = Path(__file__).resolve().parent.parent / "web_static"
ACCOUNT_ID = re.compile(r"acct-[0-9a-f]{32}")
# Error rate and spend windows reported to the monitor.
ERROR_WINDOW = 30 * 60
HOUR = 3600


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field("", max_length=200)


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tokens: int = Field(ge=-10_000_000, le=10_000_000)


class RegistrationAllowance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tokens: int = Field(ge=0, le=1_000_000_000)


class Distribution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tokens: int = Field(ge=1, le=1_000_000_000, strict=True)
    request_id: UUID


class QuotaRequestReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(ge=1, strict=True)
    status: Literal["approved", "needs_details", "closed"]
    reply: str = Field(default="", max_length=600)
    verified_github: bool = Field(default=False, strict=True)


class QuotaRequestSetting(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class ProbeInterval(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    minutes: int = Field(ge=0, le=10080)


SESSION_CAPACITY = 64


class PoolSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    limit: int = Field(ge=1, lt=SESSION_CAPACITY)
    idle_minutes: int = Field(ge=1, le=720)
    pressure_idle_minutes: int = Field(ge=1, le=720)

    @model_validator(mode="after")
    def check_idle(self):
        if self.pressure_idle_minutes > self.idle_minutes:
            raise ValueError("高负载回收时间不能超过常规回收时间。")
        return self


class SessionRevision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)


class SessionSettings(SessionRevision):
    guest: PoolSettings
    account: PoolSettings

    @model_validator(mode="after")
    def check_capacity(self):
        if self.guest.limit + self.account.limit > SESSION_CAPACITY:
            raise ValueError(f"会话总上限不能超过 {SESSION_CAPACITY}。")
        return self


class SessionReclaim(SessionRevision):
    pool: Literal["guest", "account"]


class BindAfdianOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(min_length=1, max_length=254)


@dataclass
class AdminContext:
    accounts: Callable[[], AccountStore]
    quota_requests: Callable[[], QuotaRequests]
    # The signed-in root session for a request, or None; never creates one.
    current: Callable[[Request], object | None]
    # Drop the in-memory logins whose token hashes were ended.
    drop_logins: Callable[[str, list[str]], Awaitable[None]]
    gate: ConcurrencyGate
    admins: frozenset[str]
    monitor_token: str | None
    monitor_status: Path | None
    release_file: Path | None
    data_dir: Path
    stats: Callable[[], dict]
    configure_sessions: Callable[[str, int, SessionSettings | None], Awaitable[dict]]
    reclaim_sessions: Callable[[str, SessionReclaim], Awaitable[dict]]
    replies: ReplyFeed
    probe: object = None
    afdian: object = None


def parse_admin_ids(value: str | list[str] | None) -> frozenset[str]:
    items = value.split(",") if isinstance(value, str) else list(value or ())
    ids = frozenset(item.strip() for item in items if item.strip())
    invalid = [item for item in ids if not ACCOUNT_ID.fullmatch(item)]
    if invalid:
        # Names are refused outright: after a deletion a name can belong to someone else.
        raise ValueError(
            "管理员必须以账号 ID（acct-…）指定，不接受邮箱或账号名；"
            "用 python -m ops.admin resolve 邮箱 查询"
        )
    return ids


def resolve_admins(db_path: Path, names: list[str]) -> list[str]:
    """Account ids for account names, read-only. Raises LookupError for a name not registered."""
    db = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        ids = []
        for name in names:
            row = db.execute(
                "SELECT user_id FROM accounts WHERE username_key=?", (username_key(name),)
            ).fetchone()
            if row is None:
                raise LookupError(name)
            ids.append(row[0])
        return ids
    finally:
        db.close()


def not_found():
    return HTTPException(404)


def site_snapshot(store: AccountStore, gate: ConcurrencyGate, now: float) -> dict:
    """What both the monitor and the console need: budget, error rate, pause state."""
    costs = store.costs
    settings = costs.settings()
    start = costs.day_start(now)
    today = costs.spend(start, now)
    percents = []
    if settings["daily_token_budget"] > 0:
        percents.append(100 * today["tokens"] / settings["daily_token_budget"])
    priced = max(settings["input_price_per_mtok"], settings["output_price_per_mtok"]) > 0
    if settings["daily_cost_budget"] > 0 and priced:
        percents.append(100 * today["cost"] / settings["daily_cost_budget"])
    recent = costs.spend(now - ERROR_WINDOW, now)
    hour = costs.spend(now - HOUR, now)
    first = store.db.execute("SELECT MIN(created_at) FROM site_usage").fetchone()[0]
    week_hours = 0.0 if first is None else min(168.0, max(1.0, (now - first) / HOUR))
    week = costs.spend(now - 168 * HOUR, now)
    suspended = store.db.execute(
        "SELECT COUNT(*) FROM account_controls WHERE suspended_at IS NOT NULL"
    ).fetchone()[0]
    return {
        "generated_at": now,
        "paused": costs.pause_state(),
        "today": {
            **today,
            "day_start": start,
            "resets_at": costs.next_day(now),
            "token_budget": settings["daily_token_budget"],
            "cost_budget": settings["daily_cost_budget"] if priced else 0,
            "currency": settings["currency"],
            "priced": priced,
            "budget_percent": round(max(percents), 1) if percents else None,
            "budget_refused_at": costs.budget_refused_since(now),
        },
        "errors": {
            "window_s": ERROR_WINDOW,
            "calls": recent["calls"],
            "errors": recent["errors"],
            "rate": round(recent["errors"] / recent["calls"], 4) if recent["calls"] else 0.0,
            "kinds": costs.error_kinds(now - ERROR_WINDOW),
        },
        "last_hour": hour,
        "hourly_average_7d": round(week["tokens"] / week_hours) if week_hours else 0,
        "concurrency": gate.snapshot(),
        "suspended_accounts": suspended,
        "events": costs.events(since=now - 86400, limit=50),
    }


def read_json(path: Path | None, limit: int = 256 * 1024) -> dict | None:
    if path is None:
        return None
    try:
        if path.stat().st_size > limit:
            return {"error": "文件过大"}
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"error": "无法读取"}


def install(app: FastAPI, ctx: AdminContext) -> None:
    def admin_of(request: Request) -> str:
        session = ctx.current(request)
        account = getattr(session, "account", None)
        user_id = getattr(session, "user_id", None)
        if not account or user_id not in ctx.admins or ctx.accounts().get(user_id) is None:
            raise not_found()
        return account["email"]

    def known(user_id: str) -> None:
        if ctx.accounts().get(user_id) is None:
            raise HTTPException(404, {"code": "not_found", "message": "找不到该账号。"})

    @app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
    async def health():
        """For uptime probes: the app answers and its database is readable. Says nothing else."""
        try:
            ctx.accounts().db.execute("SELECT 1").fetchone()
        except Exception:
            return JSONResponse(
                {"status": "error"}, status_code=503, headers={"Cache-Control": "no-store"}
            )
        return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})

    @app.get("/api/ops/metrics", include_in_schema=False)
    async def metrics(request: Request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        # Behind Nginx the client is the real remote address, so only on-host callers pass.
        loopback = request.client is not None and request.client.host in ("127.0.0.1", "::1")
        if (
            not loopback
            or not ctx.monitor_token
            or scheme.lower() != "bearer"
            or not hmac.compare_digest(token.encode(), ctx.monitor_token.encode())
        ):
            raise not_found()
        return {
            **site_snapshot(ctx.accounts(), ctx.gate, time.time()),
            "settings": ctx.accounts().costs.settings(),
            "process": ctx.stats(),
            "model_probe": ctx.probe.snapshot() if ctx.probe else None,
        }

    @app.get("/admin", include_in_schema=False)
    async def console(request: Request):
        if ctx.current(request) is None:
            return RedirectResponse("/login?next=/admin", status_code=303)
        try:
            admin_of(request)
        except HTTPException:
            return FileResponse(STATIC / "notfound.html", status_code=404)
        return FileResponse(STATIC / "admin.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/overview")
    async def overview(request: Request):
        admin = admin_of(request)
        store = ctx.accounts()
        now = time.time()
        costs = store.costs
        try:
            disk = shutil.disk_usage(ctx.data_dir)
            disk_info = {"total": disk.total, "free": disk.free, "path": str(ctx.data_dir)}
        except OSError:
            disk_info = None
        monitor = read_json(ctx.monitor_status)
        return {
            "admin": admin,
            "site": site_snapshot(store, ctx.gate, now),
            "hourly": costs.hourly(now),
            "top_accounts": costs.top_accounts(costs.day_start(now)),
            "settings": {
                "effective": costs.settings(),
                "defaults": costs.defaults,
                "overrides": costs.overrides(),
            },
            "audit": costs.audit_log(30),
            "monitor": monitor,
            "registration_free_tokens": store.registration_allowance(),
            "model_probe": ctx.probe.snapshot() if ctx.probe else None,
            "afdian": ctx.afdian.snapshot() if ctx.afdian else None,
            "system": {
                **ctx.stats(),
                "accounts": store.db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
                "disk": disk_info,
                "python": platform.python_version(),
                "pid": os.getpid(),
                "release": read_json(ctx.release_file, 64 * 1024),
            },
        }

    # A sync dependency would move the app's SQLite connection to a worker thread.
    async def require_admin(request: Request) -> str:
        return admin_of(request)

    @app.get("/api/admin/replies")
    async def reply_snapshot(request: Request):
        admin_of(request)
        return ctx.replies.snapshot(ctx.accounts())

    @app.get("/api/admin/replies/stream")
    async def reply_stream(request: Request):
        admin_of(request)

        async def events():
            changed = None
            while not await request.is_disconnected():
                # The login may be revoked while a dashboard is open. Check
                # before every snapshot and on each heartbeat, even when idle.
                try:
                    admin_of(request)
                except HTTPException:
                    yield "event: expired\ndata: {}\n\n"
                    return
                if changed is not ctx.replies.changed:
                    changed = ctx.replies.changed
                    snapshot = ctx.replies.snapshot(ctx.accounts())
                    yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                else:
                    yield "event: heartbeat\ndata: {}\n\n"
                try:
                    await asyncio.wait_for(changed.wait(), 15)
                except TimeoutError:
                    pass

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.put("/api/admin/session-pools")
    async def update_sessions(body: SessionSettings, admin: str = Depends(require_admin)):
        return await ctx.configure_sessions(admin, body.revision, body)

    @app.post("/api/admin/session-pools/reset")
    async def reset_sessions(body: SessionRevision, admin: str = Depends(require_admin)):
        return await ctx.configure_sessions(admin, body.revision, None)

    @app.post("/api/admin/session-pools/reclaim")
    async def reclaim_sessions(body: SessionReclaim, admin: str = Depends(require_admin)):
        return await ctx.reclaim_sessions(admin, body)

    @app.put("/api/admin/settings")
    async def update_settings(
        request: Request, body: dict[str, StrictInt | StrictFloat | StrictStr]
    ):
        admin = admin_of(request)
        try:
            settings = ctx.accounts().costs.update(body, admin)
        except SettingsError as exc:
            raise HTTPException(
                422, {"code": "invalid_setting", "message": exc.message, "field": exc.key}
            ) from None
        ctx.gate.dispatch()
        return {"settings": settings}

    @app.post("/api/admin/settings/reset")
    async def reset_settings(request: Request):
        settings = ctx.accounts().costs.reset(admin_of(request))
        ctx.gate.dispatch()
        return {"settings": settings}

    @app.post("/api/admin/models/pause")
    async def pause(body: Reason, request: Request):
        state = ctx.accounts().costs.manual_pause(body.reason.strip(), admin_of(request))
        return {"paused": state}

    @app.post("/api/admin/models/resume")
    async def resume(request: Request):
        ctx.accounts().costs.manual_resume(admin_of(request))
        return {"paused": None}

    @app.get("/api/admin/accounts")
    async def list_accounts(
        request: Request,
        q: str = Query("", max_length=32),
        offset: int = Query(0, ge=0, le=1_000_000),
        limit: int = Query(50, ge=1, le=200),
    ):
        admin_of(request)
        store = ctx.accounts()
        items, total = store.list_accounts(
            q, offset, limit, since=store.costs.day_start(time.time())
        )
        return {"items": items, "total": total, "offset": offset}

    @app.put("/api/admin/registration-allowance")
    async def registration_allowance(body: RegistrationAllowance, request: Request):
        ctx.accounts().set_registration_allowance(body.tokens, admin_of(request))
        return {"tokens": ctx.accounts().registration_allowance()}

    @app.post("/api/admin/accounts/distribute")
    async def distribute(body: Distribution, request: Request):
        return ctx.accounts().distribute_tokens(
            body.tokens, str(body.request_id), admin_of(request)
        )

    @app.put("/api/admin/model-probe")
    async def probe_settings(body: ProbeInterval, request: Request):
        admin = admin_of(request)
        ctx.probe.configure(body.minutes, admin)
        return ctx.probe.snapshot()

    @app.post("/api/admin/model-probe/run")
    async def probe_run(request: Request):
        admin = admin_of(request)
        return await ctx.probe.run(admin)

    @app.post("/api/admin/accounts/{user_id}/suspend")
    async def suspend(user_id: str, body: Reason, request: Request):
        admin = admin_of(request)
        known(user_id)
        ctx.accounts().set_suspended(user_id, body.reason.strip() or "管理员暂停", admin)
        return {"ok": True}

    @app.post("/api/admin/accounts/{user_id}/unsuspend")
    async def unsuspend(user_id: str, request: Request):
        admin = admin_of(request)
        known(user_id)
        ctx.accounts().set_suspended(user_id, None, admin)
        return {"ok": True}

    @app.post("/api/admin/notifications/preview")
    async def preview_notice(body: Draft, admin: str = Depends(require_admin)):
        return ctx.accounts().inbox.preview(admin, body)

    @app.post("/api/admin/notifications")
    async def send_notice(body: ConfirmSend, admin: str = Depends(require_admin)):
        return ctx.accounts().inbox.send(admin, body)

    @app.get("/api/admin/notifications")
    async def notification_history(
        request: Request, before: int = Query(2**63 - 1, ge=1, le=2**63 - 1)
    ):
        admin_of(request)
        return ctx.accounts().inbox.history(before)

    @app.post("/api/admin/notifications/{notice_id}/withdraw")
    async def withdraw_notice(notice_id: int, admin: str = Depends(require_admin)):
        if not 0 < notice_id < 2**63 or not ctx.accounts().inbox.withdraw(admin, notice_id):
            raise HTTPException(404, "找不到这条通知。")
        return {"ok": True}

    @app.get("/api/admin/quota-requests")
    async def quota_requests(
        request: Request,
        status: Literal["", "pending", "needs_details", "approved", "closed"] = "",
        offset: int = Query(0, ge=0),
    ):
        admin_of(request)
        return ctx.quota_requests().queue(status, offset)

    @app.put("/api/admin/quota-requests/setting")
    async def set_quota_requests(body: QuotaRequestSetting, request: Request):
        admin = admin_of(request)
        store = ctx.quota_requests()
        store.set_enabled(body.enabled, admin)
        return store.offer()

    @app.post("/api/admin/quota-requests/{user_id}/review")
    async def review_quota_request(user_id: str, body: QuotaRequestReview, request: Request):
        admin = admin_of(request)
        return ctx.quota_requests().review(
            user_id, body.revision, body.status, body.reply, admin, body.verified_github
        )

    @app.post("/api/admin/accounts/{user_id}/grant")
    async def grant(user_id: str, body: Grant, request: Request):
        admin = admin_of(request)
        known(user_id)
        ctx.accounts().grant_tokens(user_id, body.tokens, admin)
        return {"quota": ctx.accounts().quota(user_id)}

    @app.post("/api/admin/accounts/{user_id}/logout")
    async def logout(user_id: str, request: Request):
        admin = admin_of(request)
        known(user_id)
        ended = ctx.accounts().revoke_all(user_id, admin)
        await ctx.drop_logins(user_id, ended)
        return {"ended": len(ended)}

    @app.get("/api/admin/afdian/orders")
    async def list_afdian_orders(
        request: Request,
        status: str = Query("", max_length=24),
        q: str = Query("", max_length=80),
        offset: int = Query(0, ge=0, le=1_000_000),
        limit: int = Query(50, ge=1, le=200),
    ):
        admin_of(request)
        if ctx.afdian is None:
            return {"items": [], "total": 0, "offset": offset, "stats": None}
        items, total = ctx.afdian.billing().list_orders_admin(
            status=status, query=q, offset=offset, limit=limit
        )
        return {"items": items, "total": total, "offset": offset, "stats": ctx.afdian.snapshot()}

    @app.post("/api/admin/afdian/sync")
    async def sync_afdian_orders(request: Request):
        admin = admin_of(request)
        if ctx.afdian is None:
            raise HTTPException(
                503, {"code": "afdian_not_configured", "message": "爱发电服务尚未配置。"}
            )
        summary = await ctx.afdian.sync_recent(max_pages=3)
        with ctx.accounts().db:
            ctx.accounts().costs.audit(admin, "afdian_sync", summary)
        return {"sync": summary, "afdian": ctx.afdian.snapshot()}

    @app.post("/api/admin/afdian/orders/{out_trade_no}/bind")
    async def bind_afdian_order(out_trade_no: str, body: BindAfdianOrder, request: Request):
        admin = admin_of(request)
        if ctx.afdian is None:
            raise HTTPException(
                503, {"code": "afdian_not_configured", "message": "爱发电服务尚未配置。"}
            )
        result = ctx.afdian.billing().bind_order_admin(out_trade_no, body.account, admin)
        return {"order": result, "afdian": ctx.afdian.snapshot()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知命管理员账号 ID 查询")
    commands = parser.add_subparsers(dest="command", required=True)
    resolve = commands.add_parser("resolve", help="按邮箱或旧账号名查询账号 ID，输出逗号分隔的 ID")
    resolve.add_argument("names", nargs="+", help="已注册的管理员邮箱或旧账号名")
    resolve.add_argument("--db", type=Path, default=Path("data/app.db"), help="业务库路径")
    args = parser.parse_args(argv)
    try:
        print(",".join(resolve_admins(args.db, args.names)))
    except LookupError as exc:
        print(f"账号不存在：{exc.args[0]}（请先在网站注册）", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(f"无法读取业务库：{type(exc).__name__}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
