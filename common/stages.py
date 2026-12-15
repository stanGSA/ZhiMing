"""Model tool visibility; Guard continues to validate calls independently."""

from dataclasses import replace


def available(tool, session):
    state = session.state
    name = tool.name
    if session.role == "reviewer":
        return True
    if session.history_intent == "query":
        return name in {"recall", "peek_reading", "ask_user"}
    if session.history_intent == "compare":
        # The profile says nothing about past readings. Open the new reading
        # first so the model gets an authoritative history status.
        if state.get("complete") or not state.get("compare_history"):
            return name == "start_reading"
        if session.history_pending:
            return name == "ask_user"
        if name == "read_reading":
            return False
        if name in {"recall", "peek_reading"}:
            return bool(state.get("signals"))
    if name in {"recall", "peek_reading"}:
        return not session.pinned_reading_id and (
            state.get("response_mode") != "followup" or state.get("complete")
        )
    if state.get("repair_only") and not state.get("complete"):
        if session.role == "orchestrator":
            return name == "submit_reading" or (
                name == "patch_reading" and bool(state.get("last_reading_draft"))
            )
        return name == "submit_report"
    if name == "patch_reading":
        return (
            session.role == "orchestrator"
            and bool(state.get("last_reading_draft"))
            and not state.get("complete")
        )
    if state.get("response_mode") == "followup" and not state.get("complete"):
        return name in {"read_reading", "lookup_meaning", "submit_reading"}
    if name in {
        "get_profile",
        "update_profile",
        "start_reading",
        "read_reading",
        "resolve_location",
        "ask_user",
    }:
        return True
    if not state.get("active_reading_id"):
        return False
    if tool.dependency and not state.get(tool.dependency):
        return False
    systems = state.get("systems")
    if tool.partition and systems and tool.partition not in systems:
        return False
    if name in {"submit_reading", "submit_report", "lookup_meaning"}:
        if name == "lookup_meaning":
            if state.get("lookup_misses", 0) >= 2:
                return False
            signal_systems = {s["system"] for s in state.get("signals", [])}
            if signal_systems == {"daily"}:
                return False
            if state.get("bazi_result"):
                from plugins.bazi.intent import dayun_overview_state

                if dayun_overview_state(state) and signal_systems == {"bazi"}:
                    # All cycle facts and their meanings are already present. Free-form
                    # lookup caused the production request to spend four rounds guessing keys.
                    return False
        return bool(state.get("signals"))
    if name == "merge_signals":
        return len({s["system"] for s in state.get("signals", [])}) >= 2
    return True


def install(registry):
    for name, tool in list(registry.tools.items()):
        previous = tool.available

        def predicate(session, tool=tool, previous=previous):
            return (previous is None or previous(session)) and available(tool, session)

        # Lookup/report tools can be shared across specialist registries.
        registry.tools[name] = replace(tool, available=predicate)
