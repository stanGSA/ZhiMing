from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from contextvars import ContextVar

from harness.budget import Budget
from harness.context import compact_context
from harness.failures import failure, model_failure
from harness.guard import Guard
from harness.models import ToolCall, ToolResult, TurnOutcome
from harness.refs import transform
from harness.registry import Registry
from harness.session import Session
from harness.trace import Tracer

# Id of the tool call whose handler is running; task-local under asyncio.gather, so a handler
# that spawns a child session can link the child's trace to the exact parent call.
CURRENT_CALL_ID: ContextVar[str | None] = ContextVar("current_call_id", default=None)
OUTPUT_ALLOWANCE = 2048
REPEATED_FAILURE_LIMIT = 3
TIMEOUT_TEXT = "本轮超过请求时限，尚未形成通过校验的解读。已有计算保留，可以继续。"
SUBMISSION_TOOLS = frozenset({"submit_reading", "patch_reading", "submit_report"})
SUBMISSION_BUCKET = {"submit_reading": "submit_reading", "patch_reading": "submit_reading"}
BIRTH_DIVINATION_REQUEST = re.compile(
    r"八字|四柱|排盘|大运|流年|星盘|本命盘|行运|占星|今日运势|明日运势"
)
CLARIFYING_BIRTH_REPLY = re.compile(r"出生|生辰|年月日|生日")
CLARIFYING_PROMPT_CUE = re.compile(r"[？?]|请补充|请提供|请告知|请先告诉我")


def estimate_call(
    messages: list[dict], tools: list[dict], last_input: int | None, last_count: int
) -> int:
    """Admission estimate for one model call: input tokens plus an output allowance.

    After the first call the real input count of the previous call is known, so only the
    messages appended since then are estimated (two characters per token on average).
    """
    if last_input is None:
        text = json.dumps([messages, tools], ensure_ascii=False)
        return len(text) // 2 + OUTPUT_ALLOWANCE
    text = json.dumps(messages[last_count:], ensure_ascii=False)
    return last_input + len(text) // 2 + OUTPUT_ALLOWANCE


def _pending_input_in_turn(session: Session) -> bool:
    last_user = max((i for i, m in enumerate(session.messages) if m["role"] == "user"), default=-1)
    for message in session.messages[last_user + 1 :]:
        if message["role"] != "tool":
            continue
        try:
            payload = json.loads(message["content"])
        except (TypeError, ValueError):
            continue
        data = payload.get("data") or {}
        report = data.get("report") or {}
        if (
            data.get("status") == "needs_input"
            or data.get("candidates")
            or report.get("status") == "needs_input"
            or payload.get("code") == "missing_profile"
        ):
            return True
    return False


def _implicit_clarification(session: Session, registry: Registry, text: str) -> TurnOutcome | None:
    """Normalize a plain-text clarification into ask_user when input is demonstrably missing."""
    if session.role != "orchestrator" or "ask_user" not in registry.tools:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    needs_clarify = _pending_input_in_turn(session)
    if (
        not needs_clarify
        and not session.state.get("active_reading_id")
        and not session.profile.get("birth_local_dt")
        and session.user_messages
        and BIRTH_DIVINATION_REQUEST.search(session.user_messages[-1])
        and CLARIFYING_BIRTH_REPLY.search(stripped)
        and CLARIFYING_PROMPT_CUE.search(stripped)
    ):
        needs_clarify = True
    if not needs_clarify:
        return None
    ask_tool = registry.tools["ask_user"]
    question = stripped[:500]
    try:
        ask_args = ask_tool.input_model(question=question)
        err = ask_tool.validator(ask_args, session) if ask_tool.validator else None
    except Exception:
        err = "invalid"
    if err is not None:
        return None
    session.state["asked_this_turn"] = True
    return TurnOutcome(
        status="ask_user",
        text=question,
        data={"text": question, "question": question},
    )


async def run_turn(
    session: Session,
    user_msg: str,
    model,
    registry: Registry,
    tracer: Tracer,
    max_steps: int = 12,
    token_budget: int = 60000,
    *,
    as_evidence: bool = True,
    raw_input: str | None = None,
    memory_generation: int | None = None,
    admission: bool = False,
    repair_steps: int = 0,
    on_tool_result: Callable[[ToolCall, ToolResult], TurnOutcome | None] | None = None,
) -> TurnOutcome:
    if as_evidence:
        session.append_user(user_msg, raw_input=raw_input, memory_generation=memory_generation)
    else:
        # Another agent's text is context only, never profile or memory evidence.
        session.messages.append({"role": "user", "content": user_msg})
    guard = Guard(registry)
    budget = Budget(token_budget, parent=session.budget)
    session.turn_budget = budget
    # With admission the estimated cost of each call is held before it is made, so concurrent
    # child sessions cannot overcommit a shared budget. Without it (single mode) a call is
    # allowed while any budget is left, exactly as in weeks 1-3.

    async def execute(call: ToolCall, args) -> ToolResult:
        token = CURRENT_CALL_ID.set(call.id)
        try:
            return await registry.run(call.name, args, session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return ToolResult.failure("tool_error", f"工具执行失败（{type(exc).__name__}）")
        finally:
            CURRENT_CALL_ID.reset(token)

    def timed_out(step: int) -> TurnOutcome:
        tracer.log(session, "timeout", step=step)
        return failure(
            session, "timeout", "request_timeout", "本轮达到请求时限，请稍后继续或缩小问题范围。"
        )

    last_input, last_count = None, 0
    failed_attempts: dict[tuple, int] = {}

    def stale_context():
        return failure(
            session, "context_changed", "context_changed", "账号或记忆已变化，请刷新后重新提问。"
        )

    def rejected_text(error):
        # A rewritten claim must not reset the retry counter or become context.
        key = (getattr(error, "retry_key", "text_validation"),)
        count = failed_attempts.get(key, 0) + 1
        failed_attempts[key] = count
        tracer.log(session, "text_rejected", step=step, attempts=count)
        if count >= REPEATED_FAILURE_LIMIT:
            tracer.log(
                session,
                "repeated_failure_limit",
                step=step,
                tool="text",
                code="validation_failed",
                attempts=count,
            )
            return failure(
                session,
                "retry_limit",
                "repeated_text_failure",
                "连续三次未能核实回答中的事实，本轮已停止。请核对记录后重试。",
            )
        session.messages.append({"role": "user", "content": str(error)})
        return None

    limit_reason = "step_limit"
    step = 0
    step_limit = max_steps
    reserve_activated = False
    session.state.pop("repair_only", None)
    try:
        while step < step_limit:
            if session.context_valid and not session.context_valid(session):
                return stale_context()
            if budget.expired():
                return timed_out(step)
            if compact_context(session, registry):
                last_input, last_count = None, 0
                tracer.log(session, "context_compacted", step=step)
            tools = registry.schemas(session)
            estimate = (
                estimate_call(session.messages, tools, last_input, last_count) if admission else 0
            )
            if not budget.admit(estimate):
                limit_reason = "token_budget"
                tracer.log(
                    session,
                    "budget_denied",
                    step=step,
                    estimate=estimate,
                    remaining=budget.remaining(),
                )
                break
            try:
                left = budget.time_left()
                call = model.chat(session.messages, tools)
                response = await (call if left is None else asyncio.wait_for(call, left))
            except Exception as exc:
                budget.release(estimate)
                if isinstance(exc, TimeoutError) and budget.expired():
                    return timed_out(step)
                # API exceptions can contain request headers or credentials: never log their text.
                tracer.log(session, "model_error", error_type=type(exc).__name__, step=step)
                return model_failure(session, exc)
            except asyncio.CancelledError:
                budget.release(estimate)
                raise
            if not response.planned:
                session.model_calls += 1
            used = response.input_tokens + response.output_tokens
            budget.settle(estimate, used)
            if admission and used > estimate:
                tracer.log(session, "budget_overrun", step=step, estimate=estimate, actual=used)
            if not response.planned:
                last_input, last_count = response.input_tokens, len(session.messages)
            session.total_tokens += used
            tracer.log(
                session,
                "tool_plan" if response.planned else "model_response",
                step=step,
                input_tokens=response.input_tokens if response.usage_available else None,
                output_tokens=response.output_tokens if response.usage_available else None,
                usage_available=response.usage_available,
                cached_input_tokens=response.cached_input_tokens,
                reasoning_tokens=response.reasoning_tokens,
                finish_reason=response.finish_reason,
                requested_model=getattr(model, "model", None),
                returned_model=response.model,
                tool_names=[c.name for c in response.tool_calls],
            )
            if not response.usage_available:
                tracer.log(session, "usage_unavailable", step=step)
                return TurnOutcome(
                    status="usage_unavailable",
                    text="模型服务未返回用量，本轮暂停以避免越过预算；请稍后重试。",
                )
            if budget.expired():
                return timed_out(
                    step
                )  # A response that arrives after the deadline is not acted on.
            if budget.overdrawn():
                limit_reason = "token_budget"
                break  # Do not execute side effects from an over-budget response.
            if response.finish_reason == "length":
                tracer.log(session, "output_truncated", step=step)
                return failure(
                    session,
                    "output_truncated",
                    "output_limit",
                    "模型输出达到单次上限；请缩小问题范围或调整单次输出上限。",
                )
            if not response.tool_calls:
                if session.context_valid and not session.context_valid(session):
                    return stale_context()
                error = next(
                    (
                        err
                        for check in session.text_validators
                        if (err := check(session, response.text))
                    ),
                    None,
                )
                if error:
                    if stopped := rejected_text(error):
                        return stopped
                    step += 1
                    continue
                clarified = _implicit_clarification(session, registry, response.text)
                if clarified is not None:
                    if session.text_accepted and not session.text_accepted(session):
                        return stale_context()
                    session.messages.append(response.assistant_message())
                    return clarified
                if (
                    session.state.get("active_reading_id")
                    and not session.state.get("complete")
                    and session.history_intent != "query"
                ):
                    session.messages.append(response.assistant_message())
                    session.messages.append({"role": "user", "content": session.continue_prompt})
                    step += 1
                    continue
                if session.text_accepted and not session.text_accepted(session):
                    return stale_context()
                session.messages.append(response.assistant_message())
                return TurnOutcome(status="text", text=response.text)
            if session.context_valid and not session.context_valid(session):
                return stale_context()
            session.messages.append(response.assistant_message())
            terminal = None
            calls = response.tool_calls
            answered = 0
            failed_submission_this_step = False
            try:
                index = 0
                while index < len(calls):
                    # Consecutive parallel-safe calls form one concurrent group; everything else runs
                    # alone so that earlier calls can change the state later guard checks rely on.
                    group = [calls[index]]
                    index += 1
                    if is_parallel(registry, group[0]):
                        while index < len(calls) and is_parallel(registry, calls[index]):
                            group.append(calls[index])
                            index += 1
                    prepared = []
                    for call in group:
                        started = tracer.clock()
                        if call.arguments_repaired:
                            tracer.log(session, "arguments_repaired", step=step, tool=call.name)
                        args, pre_result, key = guard.check(call, session)
                        if terminal is not None:
                            pre_result = ToolResult.failure(
                                "turn_finished", "本轮已结束，此调用未执行"
                            )
                        prepared.append((call, args, pre_result, key, started))
                    runnable = [i for i, item in enumerate(prepared) if item[2] is None]
                    if len(runnable) == 1:
                        outputs = [
                            await execute(prepared[runnable[0]][0], prepared[runnable[0]][1])
                        ]
                    else:
                        # A task group, not gather: on cancellation it waits until every call has
                        # finished cleaning up, so no child outlives the request that started it.
                        async with asyncio.TaskGroup() as task_group:
                            tasks = [
                                task_group.create_task(execute(prepared[i][0], prepared[i][1]))
                                for i in runnable
                            ]
                        outputs = [task.result() for task in tasks]
                    executed = dict(zip(runnable, outputs, strict=True))
                    for position, (call, _args, pre_result, key, started) in enumerate(prepared):
                        tool = registry.tools.get(call.name)
                        result = pre_result if pre_result is not None else executed[position]
                        if pre_result is None and result.ok:
                            if tool.commit:
                                result = tool.commit(result, session)
                            if tool.idempotent and result.data.get("status") != "needs_input":
                                session.cache[key] = result
                            if tool.exclusive_key:
                                session.state[tool.exclusive_key] = True
                        projected = result
                        if result.ok and tool and tool.model_result:
                            projected = result.model_copy(
                                update={"data": tool.model_result(result.data)}
                            )
                        projected = projected.model_copy(
                            update={"data": transform(projected.data, session)}
                        )
                        session.messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call.id,
                                "content": projected.model_dump_json(),
                            }
                        )
                        answered += 1
                        tracer.log(
                            session,
                            "tool_result",
                            step=step,
                            **registry.trace_payload(call, result),
                            latency_ms=round((tracer.clock() - started) * 1000, 3),
                        )
                        if result.ok:
                            cleared = (
                                {"submit_reading", "patch_reading"}
                                if call.name in SUBMISSION_BUCKET
                                else {call.name}
                            )
                            failed_attempts = {
                                signature: count
                                for signature, count in failed_attempts.items()
                                if signature[0] not in cleared
                            }
                        elif terminal is None:
                            if call.name in SUBMISSION_TOOLS:
                                failed_submission_this_step = True
                            # Submission drafts may change without repairing the error. Other
                            # tools may legitimately fail for different inputs (e.g. KB keys).
                            bucket = SUBMISSION_BUCKET.get(call.name, call.name)
                            arguments = (
                                None
                                if tool and tool.terminal
                                else json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)
                            )
                            signature = (
                                bucket,
                                result.code,
                                result.retry_key or result.error,
                                arguments,
                            )
                            if result.retry_key == "history":
                                signature = (result.retry_key,)
                            count = failed_attempts.get(signature, 0) + 1
                            failed_attempts[signature] = count
                            if count >= REPEATED_FAILURE_LIMIT:
                                tracer.log(
                                    session,
                                    "repeated_failure_limit",
                                    step=step,
                                    tool=call.name,
                                    code=result.code,
                                    attempts=count,
                                )
                                terminal = failure(
                                    session,
                                    "retry_limit",
                                    "repeated_tool_failure",
                                    "同一处理错误重复出现3次，本轮已停止自动重试，尚未完成解读；可稍后继续。",
                                )
                        if terminal is None:
                            if result.ok and tool and tool.terminal:
                                status_name = (
                                    result.data.get("outcome_status")
                                    if isinstance(result.data, dict)
                                    and result.data.get("outcome_status")
                                    else call.name
                                )
                                terminal = TurnOutcome(
                                    status=status_name,
                                    text=result.data.get("text", ""),
                                    data=result.data,
                                )
                            elif on_tool_result is not None:
                                terminal = on_tool_result(call, result)
            except asyncio.CancelledError:
                # Keep the tool-call protocol complete for the next request, then propagate.
                for call in calls[answered:]:
                    session.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": ToolResult.failure(
                                "cancelled", "请求已取消或超过时限，此调用未完成"
                            ).model_dump_json(),
                        }
                    )
                raise
            if terminal:
                session.messages.append({"role": "assistant", "content": terminal.text})
                return terminal
            if (
                step + 1 == step_limit
                and not reserve_activated
                and repair_steps > 0
                and failed_submission_this_step
                and bool(session.state.get("signals"))
            ):
                reserve_activated = True
                step_limit = max_steps + repair_steps
                session.state["repair_only"] = True
                tracer.log(
                    session,
                    "repair_reserve_activated",
                    step=step,
                    extra_steps=repair_steps,
                )
            step += 1
    finally:
        session.state.pop("repair_only", None)
    tracer.log(
        session, "limit_reached", reason=limit_reason, tokens=budget.used, max_steps=max_steps
    )
    text = (
        f"本轮达到执行步数上限（{max_steps}步），尚未完成解读；可继续当前问题或缩小范围。"
        if limit_reason == "step_limit"
        else "本轮达到请求token预算，尚未完成解读；可缩小问题范围后继续，下一轮预算会重置。"
    )
    return failure(session, "limit_reached", limit_reason, text)


def is_parallel(registry: Registry, call: ToolCall) -> bool:
    tool = registry.tools.get(call.name)
    return bool(tool and tool.parallel_safe and not call.argument_error)
