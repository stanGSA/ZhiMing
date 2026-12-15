"""Explicit account commands. The current user input authorizes one guarded action."""

from __future__ import annotations

import uuid

from pydantic import ConfigDict, Field, model_validator

from harness.guard import Guard
from harness.models import StrictInput, ToolCall, ToolResult, TurnOutcome
from harness.registry import Registry, Tool
from harness.session import RawInput, Session
from harness.trace import Tracer
from memory.accounts import StaleMemoryError
from memory.claims import KEYS, Claim, parse_claim
from memory.facts import MemoryStore

WRITE_LIMIT = 5


class Evidence(StrictInput):
    model_config = ConfigDict(extra="forbid", strict=True)
    message_id: str = Field(min_length=1, max_length=64)
    start: int = Field(ge=0)
    end: int = Field(gt=0)


class Remember(Evidence):
    key: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=80)
    fact_id: str | None = Field(default=None, min_length=1, max_length=80)


class Forget(Evidence):
    key: str | None = Field(default=None, min_length=1, max_length=64)
    fact_id: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def one_target(self):
        if (self.key is None) == (self.fact_id is None):
            raise ValueError("请指定一种撤回目标")
        return self


def trace_view(arguments: dict, data: dict) -> tuple[dict, dict]:
    key = arguments.get("key")
    return (
        {"key": key} if isinstance(key, str) and key in KEYS else {},
        {k: data[k] for k in ("op", "count", "reason") if k in data},
    )


def feedback(data: dict) -> str:
    reason = data.get("reason")
    if reason == "not_found":
        return "没有找到符合这次要求的有效记忆。"
    if reason == "stale_source":
        return "已有更新的记忆，本次没有覆盖它。"
    if reason == "ambiguous":
        return "无法确定你想撤回哪一条，请在「我的记忆」中选择。"
    if reason == "ambiguous_correction":
        return "你有多条近期关注。请在「我的记忆」中找到要修改的条目，点击「更正这条」。"
    if reason == "value_exists":
        return "新的关注事项已存在，原条目未变更。请核对「我的记忆」。"
    if reason == "invalid_correction":
        return "请明确更正所选的近期关注，例如“你记错了，请记住我最近关注考研”。"
    if reason == "limit":
        return "本次对话已达到 5 次记忆写入上限。请新开对话，或在「我的记忆」中直接删除。"
    if reason == "stale":
        return "记忆授权已变化，本次未保存。请刷新页面后重试。"
    if reason in ("sensitive", "instruction"):
        return "为保护隐私和安全，未保存这条内容。"
    return {
        "ADD": "已记住。你可以在「我的记忆」中查看或删除。",
        "SUPERSEDE": "已更新记忆，之前的内容已转入历史。",
        "CORRECT": "已更正记忆，之前的内容已标为记错。",
        "NOOP": "这条记忆已经存在，没有重复添加。",
        "RETRACT": "已撤回，之后不再使用这条记忆。可在「我的记忆」中删除历史版本。",
    }.get(data["op"], "未保存。请单独说明要记住或忘掉的内容，例如“请记住我喜欢简短回答”。")


class MemoryTools:
    """A tool registry binding for one parent runtime, never copied to a specialist."""

    def __init__(self, store: MemoryStore):
        self.store = store
        self.used = 0
        self.pending: RawInput | None = None

    def tools(self) -> list[Tool]:
        return [
            Tool(
                name,
                description,
                schema,
                self.apply,
                validator=self.validate,
                trace_view=trace_view,
                idempotent=False,
                available=lambda s: self.pending is not None and s.parent_id is None,
            )
            for name, description, schema in (
                ("remember", "保存或更正用户明确授权的整句记忆。", Remember),
                ("forget_memory", "按用户本轮明确的撤回请求忘掉记忆。", Forget),
            )
        ]

    def verified_claim(self, args: Remember | Forget, session: Session) -> Claim | None:
        source = self.pending
        if (
            not session.allow_history_recall
            or session.parent_id is not None
            or session.role != "orchestrator"
            or not source
            or not session.raw_inputs
            or source is not session.raw_inputs[-1]
            or args.message_id != source["message_id"]
            or not 0 <= args.start < args.end <= len(source["text"])
        ):
            return None
        # Parse the original again. A selected substring cannot remove a negation,
        # attribute a quote to its reader or change the key or value.
        claim = parse_claim(source["text"])
        if not claim or (claim.start, claim.end) != (args.start, args.end):
            return None
        if isinstance(args, Remember):
            if claim.op not in ("remember", "correct") or args.value != claim.value:
                return None
            if args.fact_id is not None and (
                claim.op != "correct" or claim.key != "concern.current"
            ):
                return None
        elif claim.op != "forget":
            return None
        if args.key is not None and args.key != claim.key:
            return None
        return claim

    def validate(self, args, session):
        if not self.verified_claim(args, session):
            return "需要当前会话中用户亲手输入且明确授权的完整陈述"
        if self.used >= WRITE_LIMIT:
            return "本次会话的记忆写入已达上限"
        return None

    def persist(self, session: Session, claim: Claim, fact_id: str | None = None) -> dict:
        source = self.pending
        assert source is not None
        return self.store.apply_claim(
            session.user_id,
            generation=source["generation"],
            session_id=session.id,
            source=source,
            claim=claim,
            fact_id=fact_id,
        )

    def apply(self, args, session):
        claim = self.verified_claim(args, session)
        if not claim or self.used >= WRITE_LIMIT:
            return ToolResult.failure("validation_failed", "当前输入未授权此次操作")
        result = self.persist(session, claim, args.fact_id)
        if result["op"] != "REJECT":
            self.used += 1
        return result

    async def execute(
        self,
        session: Session,
        registry: Registry,
        tracer: Tracer,
        text: str,
        generation: int,
        claim: Claim,
        *,
        correction_id: str | None = None,
    ) -> TurnOutcome:
        """Plan a local call. Neither an LLM nor a client chooses the evidence coordinates."""
        if correction_id is not None and (claim.op != "correct" or claim.key != "concern.current"):
            data = {"op": "REJECT", "reason": "invalid_correction"}
            return TurnOutcome(status="memory", text=feedback(data), data=data)
        source = session.capture_input(text, generation)
        if source is None:
            raise StaleMemoryError("记忆授权已失效")
        self.pending = source
        try:
            if claim.op == "reject":
                # Audit a rejected statement without copying its contents into a log.
                data = self.persist(session, claim)
                tracer.log(session, "memory_rejected", reason=data["reason"])
            else:
                arguments = dict(
                    message_id=source["message_id"], start=claim.start, end=claim.end, key=claim.key
                )
                if claim.op != "forget":
                    arguments["value"] = claim.value
                if correction_id is not None:
                    arguments["fact_id"] = correction_id
                call = ToolCall(
                    name="forget_memory" if claim.op == "forget" else "remember",
                    id=uuid.uuid4().hex,
                    arguments=arguments,
                )
                args, failure, _ = Guard(registry).check(call, session)
                result = failure or await registry.run(call.name, args, session)
                tracer.log(session, "tool_result", **registry.trace_payload(call, result))
                data = (
                    result.data
                    if result.ok
                    else {
                        "op": "REJECT",
                        "reason": "limit" if self.used >= WRITE_LIMIT else "invalid",
                    }
                )
        except StaleMemoryError:
            data = {"op": "REJECT", "reason": "stale"}
        finally:
            # Explicit commands are already resolved. Do not let a future extraction,
            # a compaction snapshot or a model turn replay them after withdrawal.
            self.pending = None
            session.raw_inputs.pop()
        return TurnOutcome(status="memory", text=feedback(data), data=data)
