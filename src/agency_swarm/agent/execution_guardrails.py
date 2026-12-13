from typing import TYPE_CHECKING, Any, cast

from agents import (
    InputGuardrailTripwireTriggered,
    OutputGuardrailTripwireTriggered,
    TResponseInputItem,
)

from agency_swarm.messages import MessageFormatter

if TYPE_CHECKING:
    from .context_types import AgencyContext
    from .core import Agent


def extract_guardrail_texts(e: BaseException) -> tuple[list[TResponseInputItem], str]:
    """Return (assistant_output, guidance_text) from a guardrail exception."""
    assistant_output: list[TResponseInputItem] = []
    guidance_text: str = ""
    try:
        guardrail_result = getattr(e, "guardrail_result", None)
        if guardrail_result is not None:
            run_data = getattr(e, "run_data", None)
            if run_data is not None:
                assistant_output = [item.to_input_item() for item in run_data.new_items]

            if not assistant_output:
                agent_output = getattr(guardrail_result, "agent_output", None)
                if isinstance(agent_output, list):
                    assistant_output = [
                        cast(TResponseInputItem, item)
                        if isinstance(item, dict)
                        else cast(
                            TResponseInputItem,
                            {
                                "role": "assistant",
                                "content": str(item),
                            },
                        )
                        for item in agent_output
                    ]
                elif isinstance(agent_output, dict):
                    assistant_output = [cast(TResponseInputItem, agent_output)]
                elif agent_output is not None:
                    assistant_output = [
                        cast(
                            TResponseInputItem,
                            {
                                "role": "assistant",
                                "content": str(agent_output),
                            },
                        )
                    ]

            output_obj = getattr(guardrail_result, "output", None)
            if output_obj is not None:
                guidance_text = str(getattr(output_obj, "output_info", ""))
    except Exception:
        pass
    if not assistant_output:
        assistant_output = [
            {
                "role": "assistant",
                "content": str(e),
            }
        ]
    if not guidance_text:
        guidance_text = str(e)
    return assistant_output, guidance_text


def append_guardrail_feedback(
    *,
    agent: "Agent",
    agency_context: "AgencyContext | None",
    sender_name: str | None,
    parent_run_id: str | None,
    run_trace_id: str,
    current_agent_run_id: str,
    exception: BaseException,
    include_assistant: bool,
) -> None:
    """Persist guardrail feedback messages to the shared store.

    Restores message_origin metadata consistent with previous behavior while
    keeping refactored structure. This enables downstream consumers to
    differentiate guidance provenance. Retries replay the persisted store via
    the session, so no rebuilt history is returned.
    """
    assistant_output, guidance_text = extract_guardrail_texts(exception)
    history_protocol = MessageFormatter.resolve_history_protocol(agent)

    if agency_context and agency_context.thread_manager:
        to_persist: list[TResponseInputItem] = []
        if include_assistant:
            for item in assistant_output:
                to_persist.append(
                    MessageFormatter.add_agency_metadata(
                        item,
                        agent=agent.name,
                        caller_agent=sender_name,
                        agent_run_id=current_agent_run_id,
                        parent_run_id=parent_run_id,
                        run_trace_id=run_trace_id,
                        history_protocol=history_protocol,
                    )
                )

        # Preserve prior metadata: classify the guidance message origin
        if isinstance(exception, OutputGuardrailTripwireTriggered):
            origin = "output_guardrail_error"
            message_role = "system"
        elif isinstance(exception, InputGuardrailTripwireTriggered) and getattr(
            agent, "raise_input_guardrail_error", False
        ):
            origin = "input_guardrail_error"
            message_role = "system"
        else:
            origin = "input_guardrail_message"
            message_role = "assistant"

        guidance_msg: TResponseInputItem = {  # type: ignore[assignment, typeddict-item, typeddict-unknown-key]
            "role": message_role,
            "content": guidance_text,
            "message_origin": origin,  # type: ignore[typeddict-unknown-key]
        }
        to_persist.append(
            MessageFormatter.add_agency_metadata(
                guidance_msg,
                agent=agent.name,
                caller_agent=sender_name,
                agent_run_id=current_agent_run_id,
                parent_run_id=parent_run_id,
                run_trace_id=run_trace_id,
                history_protocol=history_protocol,
            )
        )

        agency_context.thread_manager.add_messages(to_persist)  # type: ignore[arg-type]


GUARDRAIL_ORIGINS = {"input_guardrail_message", "input_guardrail_error"}
SENTINEL_TRACE_IDS = {"no-op", "", None}


def prune_guardrail_messages(
    all_messages: list[TResponseInputItem],
    *,
    run_trace_id: str,
    agent_run_id: str | None = None,
    collapse_to_root: bool = False,
) -> list[TResponseInputItem]:
    """Remove descendant message branches owned by a run that tripped an input guardrail.

    Identifies the guarded run and its descendants by run ownership (``run_trace_id`` and
    ``agent_run_id``) rather than by a list position, so concurrent sibling runs and earlier
    turns in the shared store are never affected.
    """
    drop_agent_run_ids, drop_callers = _collect_guardrail_branch_sets(
        all_messages,
        run_trace_id=run_trace_id,
        agent_run_id=agent_run_id,
    )
    if collapse_to_root:
        return _collapse_guardrail_history_to_root(
            all_messages,
            run_trace_id=run_trace_id,
            drop_agent_run_ids=drop_agent_run_ids,
            drop_callers=drop_callers,
        )

    return _filter_guardrail_tail_messages(
        all_messages,
        run_trace_id=run_trace_id,
        drop_agent_run_ids=drop_agent_run_ids,
        drop_callers=drop_callers,
    )


def _is_in_trace(msg_trace_id: Any, run_trace_id: str) -> bool:
    return msg_trace_id == run_trace_id or msg_trace_id in SENTINEL_TRACE_IDS


def _first_owned_index(
    messages: list[TResponseInputItem],
    *,
    run_trace_id: str,
    drop_agent_run_ids: set[str],
) -> int:
    if not drop_agent_run_ids:
        return len(messages)
    for idx, msg in enumerate(messages):
        msg_dict = cast(dict[str, Any], msg)
        if (
            _is_in_trace(msg_dict.get("run_trace_id"), run_trace_id)
            and msg_dict.get("agent_run_id") in drop_agent_run_ids
        ):
            return idx
    return len(messages)


def _collapse_guardrail_history_to_root(
    all_messages: list[TResponseInputItem],
    *,
    run_trace_id: str,
    drop_agent_run_ids: set[str],
    drop_callers: set[str],
) -> list[TResponseInputItem]:
    start_idx = _first_owned_index(all_messages, run_trace_id=run_trace_id, drop_agent_run_ids=drop_agent_run_ids)
    kept: list[TResponseInputItem] = list(all_messages[:start_idx])
    for msg in all_messages[start_idx:]:
        msg_dict = cast(dict[str, Any], msg)
        if not _is_in_trace(msg_dict.get("run_trace_id"), run_trace_id):
            kept.append(msg)
            continue
        if msg_dict.get("callerAgent") is None:
            origin = msg_dict.get("message_origin")
            role = msg_dict.get("role")
            msg_run_id = msg_dict.get("agent_run_id")
            if msg_run_id in drop_agent_run_ids and role != "user" and origin not in GUARDRAIL_ORIGINS:
                continue
            kept.append(msg)
            continue
        caller_agent = msg_dict.get("callerAgent")
        agent_name = msg_dict.get("agent")
        msg_run_id = msg_dict.get("agent_run_id")
        if (
            (isinstance(msg_run_id, str) and msg_run_id in drop_agent_run_ids)
            or (isinstance(caller_agent, str) and caller_agent in drop_callers)
            or not drop_callers
        ):
            if isinstance(agent_name, str):
                drop_callers.add(agent_name)
            if isinstance(msg_run_id, str):
                drop_agent_run_ids.add(msg_run_id)
            continue
        kept.append(msg)
    return kept


def _collect_guardrail_branch_sets(
    all_messages: list[TResponseInputItem],
    *,
    run_trace_id: str,
    agent_run_id: str | None = None,
) -> tuple[set[str], set[str]]:
    drop_agent_run_ids: set[str] = set()
    drop_callers: set[str] = set()
    if isinstance(agent_run_id, str) and agent_run_id:
        drop_agent_run_ids.add(agent_run_id)
    for msg in all_messages:
        msg_dict = cast(dict[str, Any], msg)
        if not _is_in_trace(msg_dict.get("run_trace_id"), run_trace_id):
            continue
        msg_run_id = msg_dict.get("agent_run_id")
        agent_name = msg_dict.get("agent")
        if isinstance(agent_run_id, str) and agent_run_id:
            if msg_run_id == agent_run_id and isinstance(agent_name, str):
                drop_callers.add(agent_name)
            continue
        if msg_dict.get("message_origin") not in GUARDRAIL_ORIGINS:
            continue
        if isinstance(msg_run_id, str):
            drop_agent_run_ids.add(msg_run_id)
        if isinstance(agent_name, str):
            drop_callers.add(agent_name)
    return drop_agent_run_ids, drop_callers


def _filter_guardrail_tail_messages(
    all_messages: list[TResponseInputItem],
    *,
    run_trace_id: str,
    drop_agent_run_ids: set[str],
    drop_callers: set[str],
) -> list[TResponseInputItem]:
    start_idx = _first_owned_index(all_messages, run_trace_id=run_trace_id, drop_agent_run_ids=drop_agent_run_ids)
    cleaned: list[TResponseInputItem] = list(all_messages[:start_idx])
    for msg in all_messages[start_idx:]:
        msg_dict = cast(dict[str, Any], msg)
        msg_trace_id = msg_dict.get("run_trace_id")
        msg_run_id = msg_dict.get("agent_run_id")
        caller_agent = msg_dict.get("callerAgent")
        agent_name = msg_dict.get("agent")
        origin = msg_dict.get("message_origin")
        role = msg_dict.get("role")

        if not _is_in_trace(msg_trace_id, run_trace_id):
            cleaned.append(msg)
            continue

        if isinstance(origin, str) and origin in GUARDRAIL_ORIGINS:
            cleaned.append(msg)
            continue

        if role == "user" and caller_agent is None:
            cleaned.append(msg)
            continue

        if isinstance(msg_run_id, str) and msg_run_id in drop_agent_run_ids:
            if role == "user":
                cleaned.append(msg)
                continue
            continue

        if isinstance(caller_agent, str) and caller_agent in drop_callers:
            if isinstance(agent_name, str):
                drop_callers.add(agent_name)
            if isinstance(msg_run_id, str):
                drop_agent_run_ids.add(msg_run_id)
            continue

        cleaned.append(msg)

    return cleaned
