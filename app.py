from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml
from dotenv import load_dotenv

from agents.consult import ConsultService
from agents.demo import DemoModel
from agents.orchestrator import MULTI_SYSTEM_PROMPT, SYSTEM_PROMPT
from agents.reviewer import ReviewerService
from agents.specialists import build_specialists
from common.location import default_gazetteer, location_tool
from common.safety import (
    AMBIGUOUS_DISTRESS,
    CRISIS,
    SAFETY_PROMPT,
    confirms_safety,
    contact_region,
    support_text,
)
from common.stages import install
from common.tools import common_tools
from harness.budget import Budget
from harness.context import compact_context
from harness.failures import failure
from harness.llm import AnthropicModel, OpenAIModel
from harness.loop import run_turn
from harness.models import TurnOutcome
from harness.registry import Registry
from harness.session import Session
from harness.trace import Tracer
from knowledge.kb import KnowledgeBase
from memory.claims import parse_claim
from memory.consolidate import finish_session
from memory.recall import DISABLED, History, trace_history
from memory.render import MEMORY_NOTE, core_note
from memory.store import Store
from memory.tools import MemoryTools
from plugins.astro import AstroPlugin
from plugins.bazi import BaziPlugin
from plugins.daily import DailyPlugin
from plugins.dream import DreamPlugin
from plugins.name import NamePlugin
from plugins.tarot import TarotPlugin

ROOT = Path(__file__).resolve().parent


@dataclass
class Runtime:
    session: Session
    registry: Registry
    model: object
    tracer: Tracer
    store: Store
    kb: KnowledgeBase
    max_steps: int
    token_budget: int
    safety_config: dict
    memory_tools: MemoryTools | None = None
    mode: str = "single"
    specialist_model: object | None = None
    request_timeout_s: float | None = None
    system_prompt: str = SYSTEM_PROMPT
    reviewer_model: object | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def compact_history(self) -> None:
        if self.session.state.get("complete"):
            stable = [m for m in self.session.messages if m["role"] == "system"]
            conversation = [
                m
                for m in self.session.messages
                if m["role"] in ("user", "assistant")
                and not m.get("tool_calls")
                and m.get("content")
            ]
            self.session.messages = stable + conversation[-6:]
        elif compact_context(self.session, self.registry):
            self.tracer.log(self.session, "context_compacted")

    async def safety_response(
        self, message: str, profile: dict | None = None
    ) -> TurnOutcome | None:
        if self.session.safety_pending and confirms_safety(message):
            self.session.safety_pending = False
            self.session.append_user(message)
            text = "谢谢你确认此刻安全。如果危险或自伤想法再次出现，请及时联系紧急服务或信任的人。你可以继续聊刚才的感受，也可以在下一条消息提出想讨论的问题。"
            self.session.messages.append({"role": "assistant", "content": text})
            self.tracer.log(self.session, "safety_confirmed", safety_flag=True)
            return TurnOutcome(status="crisis_support", text=text, data={"safety": {"flag": True}})
        crisis = bool(CRISIS.search(message))
        if not crisis and not self.session.safety_pending and AMBIGUOUS_DISTRESS.search(message):
            try:
                result = await self.model.chat(
                    [
                        {"role": "system", "content": SAFETY_PROMPT},
                        {
                            "role": "user",
                            "content": json.dumps(
                                {
                                    "recent_user_messages": self.session.user_messages[-2:],
                                    "message": message,
                                },
                                ensure_ascii=False,
                            ),
                        },
                    ],
                    [],
                )
                self.session.total_tokens += result.input_tokens + result.output_tokens
                self.tracer.log(
                    self.session,
                    "model_response",
                    purpose="safety_classifier",
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    cached_input_tokens=result.cached_input_tokens,
                    reasoning_tokens=result.reasoning_tokens,
                    finish_reason=result.finish_reason,
                    requested_model=getattr(self.model, "model", None),
                    returned_model=result.model,
                    tool_names=[],
                )
                decision = json.loads(result.text)
                if type(decision.get("crisis")) is not bool or result.tool_calls:
                    raise ValueError("invalid safety classification")
                crisis = decision["crisis"]
            except Exception as exc:
                self.tracer.log(
                    self.session, "safety_classifier_error", error_type=type(exc).__name__
                )
                crisis = True  # Pause and check safety when classification is unavailable.
        if crisis or self.session.safety_pending:
            self.session.safety_pending = True
            self.session.append_user(message)
            region = contact_region(self.safety_config, {**self.session.profile, **(profile or {})})
            text = support_text(self.safety_config, region)
            self.session.messages.append({"role": "assistant", "content": text})
            self.tracer.log(self.session, "crisis_support", safety_flag=True)
            return TurnOutcome(status="crisis_support", text=text, data={"safety": {"flag": True}})
        return None

    async def memory_command(
        self, raw_input: str | None, generation: int | None, *, correction_id: str | None = None
    ) -> TurnOutcome | None:
        """Resolve explicit requests before composing a reading, including in offline mode."""
        if not raw_input or self.memory_tools is None:
            return None
        claim = parse_claim(raw_input)
        if claim is None:
            return None
        if generation is None or not self.session.allow_history_recall:
            return TurnOutcome(
                status="memory",
                text="长期记忆未开启。你可以在「我的记忆」中查看设置。",
                data={"op": "REJECT", "reason": "disabled"},
            )
        self.session.refresh_calendar(self.clock())
        outcome = await self.memory_tools.execute(
            self.session,
            self.registry,
            self.tracer,
            raw_input,
            generation,
            claim,
            correction_id=correction_id,
        )
        if outcome.data["op"] != "REJECT":
            self.refresh_memory(include_recent=True)
        return outcome

    async def turn(
        self,
        message: str,
        *,
        safety_checked: bool = False,
        raw_input: str | None = None,
        memory_generation: int | None = None,
    ) -> TurnOutcome:
        """Receive an optional original input and the server-verified generation at capture."""
        if (
            self.session.raw_inputs
            and self.session.raw_inputs[-1]["generation"] != memory_generation
        ):
            self.session.raw_inputs.clear()
        self.compact_history()
        # Safety first: nothing about the calendar or profile may delay a crisis response.
        safety = None if safety_checked else await self.safety_response(raw_input or message)
        if safety is not None:
            return safety
        if not safety_checked:
            command = await self.memory_command(raw_input, memory_generation)
            if command is not None:
                return command
        pending = self.session.history_pending
        if self.memory_tools:
            self.refresh_memory(
                include_recent=memory_generation is not None
                and self.store.memory.enabled(self.session.user_id)
            )
        else:
            self.session.history.clear(self.session)
        self.session.history.begin(
            self.session,
            raw_input or message.split("\n我选择的牌阵为：")[0],
            memory_generation,
            pending,
        )
        if self.session.history_intent and not self.session.history.enabled(self.session):
            return TurnOutcome(status="text", text=DISABLED)
        self.session.refresh_calendar(self.clock())
        # One budget per user request, shared by the orchestrator and every specialist. The
        # wall-clock deadline guards multi-agent fan-out only; single mode keeps week 1-3 limits.
        deadline = (
            time.monotonic() + self.request_timeout_s
            if self.mode == "multi" and self.request_timeout_s
            else None
        )
        self.session.budget = Budget(self.token_budget, deadline=deadline)
        turn = run_turn(
            self.session,
            message,
            self.model,
            self.registry,
            self.tracer,
            self.max_steps,
            self.token_budget,
            raw_input=raw_input,
            memory_generation=memory_generation,
            admission=self.mode == "multi",
            repair_steps=2 if self.max_steps >= 6 else 0,
        )
        if deadline is None:
            return await turn
        try:
            # Hard wall clock for the whole request: cancels running specialists too. The loop
            # already stops at the deadline between and during model calls; this also bounds
            # tool execution such as waiting on specialists.
            return await asyncio.wait_for(turn, self.request_timeout_s)
        except TimeoutError:
            self.tracer.log(self.session, "request_timeout", timeout_s=self.request_timeout_s)
            return failure(
                self.session,
                "timeout",
                "request_timeout",
                "本轮达到请求时限，请稍后继续或缩小问题范围。",
            )

    def refresh_memory(self, *, include_recent: bool) -> None:
        """Refresh core preferences. Only a new reading may trigger automatic retrieval."""
        session = self.session
        session.history.clear(session)
        session.allow_history_recall = include_recent
        if not include_recent:
            session.raw_inputs.clear()
            session.memory_records.clear()
        facts = (
            self.store.memory.active_facts(session.user_id)
            if include_recent and self.memory_tools
            else []
        )
        session.messages[:] = [
            message
            for message in session.messages
            if not (
                message["role"] == "system"
                and str(message.get("content", "")).startswith(MEMORY_NOTE)
            )
        ]
        note, session.core_facts = core_note(session.profile, [], facts)
        session.messages.insert(2, {"role": "system", "content": note})

    def finish_conversation(self, *, online: bool = False) -> bool:
        """Normal end only. An unbound local CLI or a guest has no account grant."""
        if not self.memory_tools:
            return False
        queued = finish_session(self.store.memory, self.session, online=online)
        self.session.raw_inputs.clear()
        self.session.memory_records.clear()
        return queued

    def forget(self, compact: bool = True) -> None:
        # Traces first: if they cannot be removed, the records are still there to retry.
        directory = self.tracer.user_dir(self.session.user_id).resolve()
        if directory.is_relative_to(self.tracer.root.resolve()) and directory.exists():
            shutil.rmtree(directory)
        self.store.forget(self.session.user_id, compact=compact)
        self.session.history.clear(self.session)
        self.session.profile = {"version": 0}
        self.session.messages = [{"role": "system", "content": self.system_prompt}]
        self.session.state.clear()
        self.session.cache.clear()
        self.session.user_messages.clear()
        self.session.raw_inputs.clear()
        self.session.memory_records.clear()
        self.session.core_facts = ()
        if self.session.user_id.startswith("acct-"):
            self.session.allow_history_recall = False
        self.session.total_tokens = 0
        self.session.birth_binding = None
        self.session.pinned_reading_id = None

    def close(self):
        self.session.history.clear(self.session)
        self.session.raw_inputs.clear()
        self.session.memory_records.clear()
        self.kb.close()
        self.store.close()

    async def close_model(self) -> None:
        models = [self.model]
        for extra in (self.specialist_model, self.reviewer_model):
            if extra is not None and all(extra is not m for m in models):
                models.append(extra)
        for model in models:
            close = getattr(model, "close", None)
            if close is not None:
                await close()


def build_model(
    provider: str,
    model_name: str | None,
    config: dict,
    spread: str | None,
    role: str = "orchestrator",
):
    if provider == "demo":
        return DemoModel(spread)
    if provider in ("openai", "deepseek", "anthropic"):
        if not model_name:
            raise ValueError("真实模型接入必须通过 --model 或 config.yaml 指定模型名")
        adapter = AnthropicModel if provider == "anthropic" else OpenAIModel
        options = (
            {"system_role": config["llm"].get("system_role", "system")}
            if provider in ("openai", "deepseek")
            else {}
        )
        if provider == "deepseek":
            settings = dict(config["llm"].get("deepseek") or {})
            settings.update((config.get("model_options") or {}).get(role) or {})
            options.update(provider=provider, **settings)
        return adapter(model_name, config["llm"].get("timeout_s", 30), **options)
    raise ValueError("provider 必须是 demo、deepseek、openai 或 anthropic")


def build_memory_writer(root: Path, config: dict):
    """A separate client without the orchestrator's messages, tools or callbacks."""
    load_dotenv(root / ".env")
    models = config.get("models") or {}
    name = models.get("memory_writer") or models.get("orchestrator") or config["llm"].get("model")
    return build_model(config["llm"]["provider"], name, config, None, "memory_writer")


def create_runtime(
    root: Path = ROOT,
    user_id: str = "local",
    provider: str | None = None,
    model_name: str | None = None,
    seed: int | None = None,
    spread: str | None = None,
    model=None,
    mode: str | None = None,
    specialist_model=None,
    reviewer_model=None,
    strictness: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> Runtime:
    load_dotenv(root / ".env")
    config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    mode = mode or config.get("mode", "single")
    if mode not in ("single", "multi"):
        raise ValueError("mode 必须是 single 或 multi")
    review_config = dict(config.get("reviewer") or {})
    if strictness is not None:
        review_config["strictness"] = strictness
    if review_config.get("strictness", "lenient") not in ("lenient", "strict", "off"):
        raise ValueError("reviewer.strictness 必须是 lenient、strict 或 off")
    # The reviewer belongs to multi-agent mode; single mode stays the week 1-3 baseline.
    reviewing = (
        mode == "multi"
        and bool(review_config.get("enabled"))
        and review_config.get("strictness", "lenient") != "off"
    )
    if seed is not None and not 0 <= seed < 2**64:
        raise ValueError("seed 必须是 0 到 2^64-1 之间的整数")
    if spread is not None and spread not in ("single", "three_card", "decision"):
        raise ValueError("不支持的牌阵")
    provider = provider or config["llm"]["provider"]
    models = config.get("models") or {}
    model_name = model_name or models.get("orchestrator") or config["llm"].get("model")
    specialist_name = model_name if not models.get("specialist") else models["specialist"]
    reviewer_name = models.get("reviewer") or specialist_name
    injected = model is not None
    if model is None:
        model = build_model(provider, model_name, config, spread)
    if mode == "multi" and specialist_model is None:
        # An injected (scripted) or demo model also serves the specialists; it can route by
        # the session's role and tool table.
        if injected or provider == "demo":
            specialist_model = model
        else:
            specialist_model = build_model(provider, specialist_name, config, spread, "specialist")
    if reviewing and reviewer_model is None:
        if injected or provider == "demo":
            reviewer_model = model
        else:
            reviewer_model = build_model(provider, reviewer_name, config, spread, "reviewer")
    kb = KnowledgeBase(root / config["kb"]["path"])
    store = Store(root / config["paths"]["app_db"])
    session = Session(user_id=user_id, default_seed=seed, profile=store.get_profile(user_id))
    session.history = History(store, session)
    session.text_validators.append(session.history.check_text)
    session.text_accepted = session.history.accepted
    session.context_valid = session.history.valid
    session.tool_gate = session.history.gate
    system_prompt = MULTI_SYSTEM_PROMPT if mode == "multi" else SYSTEM_PROMPT
    session.messages.append({"role": "system", "content": system_prompt})
    clock = clock or (lambda: datetime.now(UTC))
    session.refresh_calendar(clock())
    registry = Registry()
    plugins = [
        TarotPlugin(kb),
        AstroPlugin(kb, store),
        BaziPlugin(kb, store),
        NamePlugin(kb, store),
        DreamPlugin(kb, config["kb"].get("dream_match_threshold")),
    ]
    # Daily fortune is a deterministic composition the orchestrator calls directly; its facts
    # are checked by the astro, bazi and tarot validators.
    daily = DailyPlugin(kb, store)
    session.output_validators = {plugin.name: plugin.validate_output for plugin in plugins}
    tracer = Tracer(root / config["paths"]["runs"])
    if config.get("policy_judge", {}).get("enabled"):
        from common.policy_judge import PolicyJudge

        session.policy_judge = PolicyJudge(
            model, tracer, config["policy_judge"].get("timeout_s", 30)
        )
    reviewer = (
        ReviewerService(reviewer_model, tracer, review_config, config["limits"])
        if reviewing
        else None
    )
    shared = common_tools(store, kb, mode, reviewer)
    tools = [*shared, location_tool(default_gazetteer(), store), *daily.tools]
    if mode == "single":
        tools.extend(tool for plugin in plugins for tool in plugin.tools)
    else:
        # Computation tools exist only in the specialists' own registries.
        lookup = next(tool for tool in shared if tool.name == "lookup_meaning")
        specialists = build_specialists(plugins, lookup)
        tools.append(ConsultService(specialists, specialist_model, tracer, config["limits"]).tool())
    if user_id.startswith("acct-"):
        tools.extend(session.history.tools())
        # A rejected call can repeat the recalled text in arbitrary arguments.
        for tool in tools:
            if tool.trace_view is None:
                tool.trace_view = trace_history
    for tool in tools:
        registry.register(tool)
    install(registry)
    memory_tools = MemoryTools(store.memory) if user_id.startswith("acct-") else None
    if memory_tools:
        for tool in memory_tools.tools():
            registry.register(tool)
    runtime = Runtime(
        session,
        registry,
        model,
        tracer,
        store,
        kb,
        config["limits"]["orchestrator_max_steps"],
        config["limits"]["request_token_budget"],
        config.get("safety", {}),
        memory_tools=memory_tools,
        mode=mode,
        specialist_model=specialist_model,
        request_timeout_s=config["limits"].get("request_timeout_s"),
        system_prompt=system_prompt,
        reviewer_model=reviewer_model if reviewing else None,
        clock=clock,
    )
    # The web layer checks account consent. CLI and guests retain read_reading.
    runtime.refresh_memory(include_recent=not user_id.startswith("acct-"))
    return runtime
