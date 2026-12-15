from __future__ import annotations

import copy
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, NotRequired, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_CALENDAR_TZ = "Asia/Shanghai"


class RawInput(TypedDict):
    """One consented message, ordered even when two inputs have the same timestamp."""

    message_id: str
    text: str
    created_at: str
    sequence: int
    generation: int
    message_index: NotRequired[int]
    reading_id: NotRequired[str]


def valid_timezone(name: Any) -> bool:
    if not isinstance(name, str) or not name:
        return False
    try:
        ZoneInfo(name)
    except (ValueError, OSError, ZoneInfoNotFoundError):
        return False
    return True


def profile_timezone(profile: dict[str, Any]) -> str | None:
    """Consultation timezone first, then birth timezone; invalid stored values are skipped."""
    return next(
        (profile[f] for f in ("consultation_tz", "tz") if valid_timezone(profile.get(f))), None
    )


@dataclass
class Session:
    user_id: str
    role: str = "orchestrator"
    partition: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    parent_id: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    profile: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    cache: dict[str, Any] = field(default_factory=dict)
    total_tokens: int = 0
    user_messages: list[str] = field(default_factory=list)
    # Long-term memory evidence stays in the parent only, outside model-visible state.
    raw_inputs: list[RawInput] = field(default_factory=list, repr=False)
    # Committed record IDs under the grant at save time. Never inherited by a child.
    memory_records: list[tuple[int, str, str]] = field(default_factory=list, repr=False)
    input_sequence: int = 0
    # Defaults for this account, separate from persistent calculation settings.
    core_facts: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    # Controlled by the caller, outside reading state so restoring a draw cannot reset it.
    allow_history_recall: bool = True
    default_seed: int | None = None
    # Deck positions chosen in the browser for the next draw; start_reading consumes them.
    pending_picks: tuple[int, ...] | None = None
    calendar_anchor: str | None = None
    calendar_timezone: str = DEFAULT_CALENDAR_TZ
    calendar_instant: datetime | None = None
    safety_pending: bool = False
    policy_judge: Any = None
    # Trusted browser form snapshot for this request, independent of model-written profile.
    birth_binding: dict[str, Any] | None = None
    # Browser provenance travels separately from the model-editable profile/state.
    birth_context: dict[str, Any] | None = None
    birth_version_valid: Any = None
    pinned_reading_id: str | None = None
    output_validators: dict[str, Any] = field(default_factory=dict)
    # Application hooks belong to the parent. Neither histories nor output hooks
    # are copied into a specialist by spawn().
    text_validators: list[Any] = field(default_factory=list, repr=False)
    text_accepted: Any = field(default=None, repr=False)
    tool_gate: Any = field(default=None, repr=False)
    context_valid: Any = field(default=None, repr=False)
    history: Any = field(default=None, repr=False)
    history_system: str | None = None
    history_intent: str = ""
    history_pending: dict | None = field(default=None, repr=False)
    # Outer budget for the whole request; run_turn exposes its own as turn_budget.
    budget: Any = None
    turn_budget: Any = None
    parent_call_id: str | None = None
    model_calls: int = 0
    continue_prompt: str = (
        "本轮尚未完成。计算已完成则请使用 submit_reading 提交带有效引用的结果；"
        "资料或地点需要确认则必须使用 ask_user 追问结束本轮。"
    )

    @property
    def preferences(self) -> dict[str, str]:
        """Only settings needed by calculation tools, never the user's free text."""
        return {k: v for k, v in self.core_facts if k == "tarot.spread"}

    def spawn(
        self,
        role: str,
        partition: str | None,
        *,
        messages: list[dict[str, Any]],
        state: dict[str, Any],
        profile: dict[str, Any],
        parent_call_id: str | None,
        budget: Any,
        continue_prompt: str,
    ) -> Session:
        """Child session: own context, own state; the user's words are copied as evidence only."""
        return Session(
            user_id=self.user_id,
            role=role,
            partition=partition,
            parent_id=self.id,
            messages=messages,
            profile=profile,
            state=state,
            user_messages=list(self.user_messages),
            allow_history_recall=self.allow_history_recall,
            calendar_anchor=self.calendar_anchor,
            calendar_timezone=self.calendar_timezone,
            calendar_instant=self.calendar_instant,
            output_validators=self.output_validators,
            birth_binding=self.birth_binding if partition in ("astro", "bazi") else None,
            birth_context=self.birth_context if partition in ("astro", "bazi") else None,
            birth_version_valid=self.birth_version_valid,
            pinned_reading_id=self.pinned_reading_id,
            budget=budget,
            parent_call_id=parent_call_id,
            continue_prompt=continue_prompt,
        )

    def refresh_calendar(self, instant: datetime | None = None) -> None:
        instant = instant or self.calendar_instant
        if instant is None:
            return
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("Calendar clock must return a timezone-aware datetime")
        timezone = profile_timezone(self.profile) or DEFAULT_CALENDAR_TZ
        self.calendar_anchor = instant.astimezone(ZoneInfo(timezone)).date().isoformat()
        self.calendar_timezone = timezone
        self.calendar_instant = instant
        self.state["calendar_anchor"] = self.calendar_anchor
        self.state["calendar_timezone"] = self.calendar_timezone
        prefix = "本轮日历基准（"
        self.messages[:] = [
            m
            for m in self.messages
            if not (m["role"] == "system" and m.get("content", "").startswith(prefix))
        ]
        self.messages.insert(
            1,
            {
                "role": "system",
                "content": f"{prefix}{timezone}）：{self.calendar_anchor}；"
                "按用户指定日期范围优先，不猜系统月份。",
            },
        )

    def append_user(
        self, text: str, *, raw_input: str | None = None, memory_generation: int | None = None
    ) -> None:
        self.user_messages.append(text)
        self.messages.append({"role": "user", "content": text})
        self.state["asked_this_turn"] = False
        if source := self.capture_input(raw_input, memory_generation):
            source["message_index"] = len(self.user_messages) - 1
            if self.pinned_reading_id:
                source["reading_id"] = self.pinned_reading_id

    def capture_input(
        self, raw_input: str | None, memory_generation: int | None
    ) -> RawInput | None:
        """Capture a chat or standalone management input independently of model history."""
        self.input_sequence += 1
        # Never fall back to text: it may include application instructions, form fields,
        # safety messages or generated prompts. Only the authenticated caller opts in.
        if (
            raw_input
            and memory_generation is not None
            and self.allow_history_recall
            and self.parent_id is None
            and self.role == "orchestrator"
        ):
            created_at = self.calendar_instant or datetime.now(UTC)
            self.raw_inputs.append(
                {
                    "message_id": uuid.uuid4().hex,
                    "text": raw_input,
                    "created_at": created_at.astimezone(UTC).isoformat(),
                    "sequence": self.input_sequence,
                    "generation": memory_generation,
                }
            )
            return self.raw_inputs[-1]
        return None

    def choose_picks(self, picks: tuple[int, ...] | None) -> None:
        """Deck positions sent with this request. A new reading takes them at start_reading; a
        reading still open (the reply to a clarifying question) takes them now, so the draw
        always uses the latest choice."""
        self.pending_picks = picks
        if picks and self.state.get("active_reading_id") and not self.state.get("complete"):
            self.state["picks"] = list(picks)

    def start_reading(self, question: str) -> str:
        previous = self.state.get("active_reading_id")
        # Fixture injection controls only the first draw, never later redraws.
        seed = self.default_seed if self.default_seed is not None else secrets.randbits(64)
        self.default_seed = None
        while seed == self.state.get("seed"):
            seed = secrets.randbits(64)
        self.cache.clear()
        selection = {
            k: self.state[k] for k in ("selected_systems", "selected_spread") if k in self.state
        }
        same_turn_locations = not (
            self.birth_binding and self.birth_binding.get("location")
        ) and self.state.get("location_turn_index") == len(self.user_messages)
        preserved_locations = (
            {
                k: copy.deepcopy(self.state[k])
                for k in (
                    "locations",
                    "location_aliases",
                    "location_candidates",
                    "location_turn_index",
                )
                if k in self.state
            }
            if same_turn_locations
            else {}
        )
        self.state = {
            **selection,
            **preserved_locations,
            # Tool messages from earlier readings remain in this model conversation.
            # Never reassign their aliases to a different calculation.
            "ref_alias": self.state.get("ref_alias", {}),
            "systems": selection.get("selected_systems"),
            "active_reading_id": uuid.uuid4().hex,
            "parent_reading_id": previous,
            "question": question,
            "question_message_index": max(0, len(self.user_messages) - 1),
            "seed": seed,
            "signals": [],
            "facts": [],
            "allowed_refs": set(),
            "kb_refs": set(),
            "asked_this_turn": self.state.get("asked_this_turn", False),
            "complete": False,
        }
        if self.calendar_anchor:
            self.state["calendar_anchor"] = self.calendar_anchor
            self.state["calendar_timezone"] = self.calendar_timezone
        if self.birth_binding and self.birth_binding.get("location"):
            location = self.birth_binding["location"]
            self.state["locations"] = {location["location_id"]: dict(location)}
        if self.pending_picks:
            self.state["picks"] = list(self.pending_picks)
        self.pending_picks = None
        return self.state["active_reading_id"]
