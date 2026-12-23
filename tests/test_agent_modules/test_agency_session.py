"""Tests for AgencySession: the SDK Session adapter over the shared flat store."""

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from agents import GuardrailFunctionOutput, RunConfig, RunHooks, TResponseInputItem, function_tool, output_guardrail
from agents.items import ModelResponse, TResponseOutputItem, TResponseStreamEvent
from agents.models.interface import Model
from agents.usage import Usage
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseCreatedEvent,
    ResponseFunctionToolCall,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputText,
)

from agency_swarm import Agency, Agent, ThreadManager
from agency_swarm.agent.agency_session import create_agency_session
from agency_swarm.agent.context_types import AgencyContext
from agency_swarm.messages import MessageFormatter
from agency_swarm.tools.send_message import Handoff
from tests.deterministic_model import DeterministicModel


def _make_session(
    agent_name: str = "MainAgent",
    sender_name: str | None = None,
    new_input: list[TResponseInputItem] | None = None,
    thread_manager: ThreadManager | None = None,
    agency_context: AgencyContext | None = None,
):
    agent = Agent(name=agent_name, instructions="test", model=DeterministicModel())
    context = agency_context or AgencyContext(
        agency_instance=None, thread_manager=thread_manager or ThreadManager(), subagents={}
    )
    return create_agency_session(
        agent=agent,
        sender_name=sender_name,
        agency_context=context,
        new_input_items=new_input or [],
        agent_run_id="agent_run_1",
        parent_run_id=None,
        run_trace_id="trace_1",
        run_config_override=None,
    )


def _user_item(text: str) -> TResponseInputItem:
    return {"role": "user", "content": text}  # type: ignore[return-value]


def _assistant_item(text: str) -> TResponseInputItem:
    return {"role": "assistant", "content": [{"type": "output_text", "text": text}]}  # type: ignore[return-value]


@pytest.mark.asyncio
async def test_add_items_enriches_metadata_and_get_items_strips_it() -> None:
    session = _make_session(new_input=[_user_item("hi")])
    # Input is persisted at creation but stays pending until the first
    # session_input_callback consume, exactly like a real SDK run.
    stored = session._thread_manager.get_all_messages()
    assert len(stored) == 1
    assert stored[0]["callerAgent"] is None

    callback = session.session_input_callback()
    merged = callback(await session.get_items(), [_user_item("hi")])
    assert len(merged) == 1  # pending input appended once as new

    await session.add_items([_assistant_item("hello")])
    stored = session._thread_manager.get_all_messages()
    assert len(stored) == 2
    for message in stored:
        assert message["agent"] == "MainAgent"
        assert message["callerAgent"] is None
        assert message["agent_run_id"] == "agent_run_1"
        assert message["run_trace_id"] == "trace_1"
        assert message["history_protocol"] == MessageFormatter.HISTORY_PROTOCOL_RESPONSES

    items = await session.get_items()
    assert len(items) == 2
    for item in items:
        for field in MessageFormatter.metadata_fields:
            assert field not in item


@pytest.mark.asyncio
async def test_shared_store_visibility_across_agents() -> None:
    thread_manager = ThreadManager()
    context = AgencyContext(agency_instance=None, thread_manager=thread_manager, subagents={})
    user_session = _make_session(thread_manager=thread_manager, agency_context=context)
    pair_session = _make_session(sender_name="HelperAgent", thread_manager=thread_manager, agency_context=context)

    await user_session.add_items([_user_item("user msg")])
    await pair_session.add_items([_assistant_item("pair reply")])

    user_items = await user_session.get_items()
    # User thread sees shared (callerAgent=None) messages but not agent-to-agent ones.
    assert [item.get("content") for item in user_items] == ["user msg"]
    pair_items = await pair_session.get_items()
    # Pair slice sees the bidirectional exchange, not the user thread.
    assert len(pair_items) == 1


@pytest.mark.asyncio
async def test_pop_item_and_clear_session_scope_to_slice() -> None:
    thread_manager = ThreadManager()
    context = AgencyContext(agency_instance=None, thread_manager=thread_manager, subagents={})
    session = _make_session(thread_manager=thread_manager, agency_context=context)
    pair_session = _make_session(sender_name="HelperAgent", thread_manager=thread_manager, agency_context=context)

    await session.add_items([_user_item("u1"), _assistant_item("a1")])
    await pair_session.add_items([_user_item("pair q")])

    popped = await session.pop_item()
    assert popped is not None
    assert "agent" not in popped
    assert len(thread_manager.get_all_messages()) == 2

    await session.clear_session()
    remaining = thread_manager.get_all_messages()
    assert len(remaining) == 1
    assert remaining[0]["callerAgent"] == "HelperAgent"


@pytest.mark.asyncio
async def test_ephemeral_parts_never_persist() -> None:
    raw_input: TResponseInputItem = {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "real question"},
            {"type": "input_text", "text": "one-shot note", "_agency_swarm_ephemeral": True},
        ],
    }  # type: ignore[assignment]
    session = _make_session(new_input=[raw_input])

    # The SDK persists whatever the callback returned (the model-facing form);
    # the session must still store the raw item minus ephemeral parts.
    await session.add_items(session.model_new_items)
    stored = session._thread_manager.get_all_messages()
    assert len(stored) == 1
    content = stored[0]["content"]
    assert [part["text"] for part in content] == ["real question"]

    # Model view keeps the ephemeral part, marker stripped.
    model_content = session.model_new_items[0]["content"]
    assert len(model_content) == 2
    assert "_agency_swarm_ephemeral" not in model_content[1]


@pytest.mark.asyncio
async def test_persist_items_does_not_collide_with_other_slices() -> None:
    """A foreign-slice write of identical content must not suppress ours.

    Non-streamed CEO→Worker shape: the worker's session persists its answer
    mid run; when the caller relays the same text verbatim into the user
    thread, both copies must land.
    """
    thread_manager = ThreadManager()
    context = AgencyContext(agency_instance=None, thread_manager=thread_manager, subagents={})
    outer = _make_session(agent_name="CallerAgent", thread_manager=thread_manager, agency_context=context)
    inner = _make_session(
        agent_name="ResponderAgent",
        sender_name="CallerAgent",
        thread_manager=thread_manager,
        agency_context=context,
    )

    inner.persist_items([_assistant_item("Done.")])
    outer.persist_items([_assistant_item("Done.")])

    assert len(thread_manager.get_all_messages()) == 2
    assert len(thread_manager.get_conversation_history("CallerAgent", None)) == 1


@pytest.mark.asyncio
async def test_identical_items_in_one_run_all_persist() -> None:
    """Two turns emitting the same assistant text in one run must both land."""
    session = _make_session()
    session.persist_items([_assistant_item("Checking...")])
    session.persist_items([_assistant_item("Checking...")])
    assert len(session._thread_manager.get_all_messages()) == 2


@pytest.mark.asyncio
async def test_pop_then_readd_restores_item() -> None:
    """SDK rewind/restore: re-adding a popped item must not be suppressed."""
    session = _make_session()
    item = _assistant_item("turn output")
    await session.add_items([item])
    popped = await session.pop_item()
    assert popped is not None
    await session.add_items([item])
    assert len(session._thread_manager.get_all_messages()) == 1


@pytest.mark.asyncio
async def test_get_items_limit_zero_returns_empty() -> None:
    session = _make_session()
    await session.add_items([_assistant_item("x"), _assistant_item("y")])
    assert await session.get_items(limit=0) == []
    assert len(await session.get_items(limit=1)) == 1


@pytest.mark.asyncio
async def test_unverified_handoff_output_keeps_attribution() -> None:
    """Without an agency roster, {"assistant": name} tool output cannot flip attribution."""
    session = _make_session()
    session.persist_items(
        [
            {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": json.dumps({"assistant": "GhostAgent"}),
            },  # type: ignore[list-item]
            _assistant_item("after"),
        ]
    )
    stored = session._thread_manager.get_all_messages()
    assert len(stored) == 2
    assert all(message["agent"] == "MainAgent" for message in stored)


@pytest.mark.asyncio
async def test_session_input_callback_merges_sanitized_new_items() -> None:
    session = _make_session(new_input=[_user_item("new question")])
    callback = session.session_input_callback()
    history: list[TResponseInputItem] = [_user_item("earlier")]
    merged = callback(history, [_user_item("raw new")])
    assert [item.get("content") for item in merged] == ["earlier", "new question"]


@pytest.mark.asyncio
async def test_get_response_round_trip_through_sdk_session() -> None:
    """A real Runner run persists via the session; the next run replays it."""
    saved_snapshots: list[list[dict[str, Any]]] = []
    agent = Agent(
        name="RecallAgent",
        instructions="test",
        model=DeterministicModel(),
    )
    agency = Agency(
        agent,
        load_threads_callback=lambda: [],
        save_threads_callback=lambda messages: saved_snapshots.append([dict(m) for m in messages]),
    )

    first = await agency.get_response("remember secret code: zebra-7", "RecallAgent")
    assert "REMEMBERED" in str(first.final_output)

    stored = agency.thread_manager.get_all_messages()
    assert [m["role"] for m in stored] == ["user", "assistant"]
    assert all(m["callerAgent"] is None for m in stored)

    second = await agency.get_response("recall the secret", "RecallAgent")
    assert "zebra-7" in str(second.final_output)
    assert [m["role"] for m in agency.thread_manager.get_all_messages()] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert saved_snapshots, "save callback must fire through the session persistence path"


@pytest.mark.asyncio
async def test_send_message_mid_tool_call_writes_shared_store() -> None:
    """A nested agent-to-agent run must see and extend the same flat store."""
    caller = Agent(name="CallerAgent", instructions="test", model=DeterministicModel())
    responder = Agent(name="ResponderAgent", instructions="test", model=DeterministicModel())
    agency = Agency(caller, communication_flows=[(caller, responder)])

    result = await agency.get_response("send a message to ResponderAgent message: hello pair", "CallerAgent")
    assert result.final_output is not None

    stored = agency.thread_manager.get_all_messages()
    pair_messages = [m for m in stored if m.get("callerAgent") == "CallerAgent"]
    assert pair_messages, "nested run must persist pair-scoped messages into the shared store"
    assert any(m.get("agent") == "ResponderAgent" for m in pair_messages)


class _ScriptedHandoffModel(Model):
    """Minimal scripted Model for offline handoff + guardrail retry tests."""

    def __init__(self, steps: list[tuple[str, str]]) -> None:
        self._steps = list(steps)
        self._index = 0

    def _next_output(self) -> TResponseOutputItem:
        kind, value = self._steps[self._index]
        self._index += 1
        if kind in {"handoff", "tool"}:
            return ResponseFunctionToolCall(
                id=f"fc_{self._index}",
                call_id=f"call_{self._index}",
                name=value,
                arguments="{}",
                type="function_call",
                status="completed",
            )
        return ResponseOutputMessage(
            id=f"msg_{self._index}",
            role="assistant",
            status="completed",
            type="message",
            content=[ResponseOutputText(text=value, type="output_text", annotations=[])],
        )

    async def get_response(self, *args: Any, **kwargs: Any) -> ModelResponse:
        output = self._next_output()
        return ModelResponse(output=[output], usage=Usage(), response_id=f"resp_{self._index}")

    def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[TResponseStreamEvent]:
        output = self._next_output()
        response_id = f"resp_{self._index}"

        async def _events() -> AsyncIterator[TResponseStreamEvent]:
            response = Response(
                id=response_id,
                created_at=time.time(),
                model="scripted",
                object="response",
                output=[output],
                parallel_tool_calls=False,
                tool_choice="auto",
                tools=[],
                status="completed",
                usage=None,
            )
            yield ResponseCreatedEvent(response=response, sequence_number=0, type="response.created")
            yield ResponseOutputItemAddedEvent(
                item=output, output_index=0, sequence_number=1, type="response.output_item.added"
            )
            yield ResponseOutputItemDoneEvent(
                item=output, output_index=0, sequence_number=2, type="response.output_item.done"
            )
            yield ResponseCompletedEvent(response=response, sequence_number=3, type="response.completed")

        return _events()


@output_guardrail
def _reject_bad_output(ctx: Any, agent: Any, output: Any) -> GuardrailFunctionOutput:
    if "BAD" in str(output):
        return GuardrailFunctionOutput(output_info="Do not say BAD", tripwire_triggered=True)
    return GuardrailFunctionOutput(output_info="", tripwire_triggered=False)


def _build_handoff_guardrail_agency() -> tuple[Agency, Agent]:
    agent_a = Agent(
        name="AgentA",
        instructions="a",
        model=_ScriptedHandoffModel([("handoff", "transfer_to_AgentB"), ("text", "Retried answer from A")]),
        validation_attempts=1,
    )
    agent_b = Agent(
        name="AgentB",
        instructions="b",
        model=_ScriptedHandoffModel([("text", "BAD answer from B")]),
        output_guardrails=[_reject_bad_output],
    )
    return Agency(agent_a, agent_b, communication_flows=[(agent_a, agent_b, Handoff)]), agent_a


@pytest.mark.asyncio
async def test_guardrail_retry_after_handoff_attributes_retried_message_to_starting_agent() -> None:
    """Non-streaming: after B trips an output guardrail, A's retried message is stored under A."""
    agency, _ = _build_handoff_guardrail_agency()

    result = await agency.get_response("hi", recipient_agent="AgentA")
    assert result.final_output == "Retried answer from A"

    retried = [
        m for m in agency.thread_manager.get_all_messages() if "Retried answer from A" in str(m.get("content", ""))
    ]
    assert len(retried) == 1
    assert retried[0]["agent"] == "AgentA"

    # Also verify agent-to-agent slice: retried message stays in (AgentA, CallerAgent).
    pair_agency, pair_a = _build_handoff_guardrail_agency()
    ctx = pair_agency.get_agent_context("AgentA")
    pair_result = await pair_a.get_response("hi", sender_name="CallerAgent", agency_context=ctx)
    assert pair_result.final_output == "Retried answer from A"

    pair_history = pair_agency.thread_manager.get_conversation_history("AgentA", "CallerAgent")
    pair_retried = [m for m in pair_history if "Retried answer from A" in str(m.get("content", ""))]
    assert len(pair_retried) == 1
    assert pair_retried[0]["agent"] == "AgentA"
    assert pair_retried[0]["callerAgent"] == "CallerAgent"


@pytest.mark.asyncio
async def test_streaming_guardrail_retry_after_handoff_attributes_retried_message_to_starting_agent() -> None:
    """Streaming: after B trips an output guardrail, A's retried message is stored under A."""
    agency, _ = _build_handoff_guardrail_agency()
    observed_agents: list[str | None] = []

    stream = agency.get_response_stream("hi", recipient_agent="AgentA")
    async for _ in stream:
        for msg in agency.thread_manager.get_all_messages():
            if "Retried answer from A" in str(msg.get("content", "")):
                observed_agents.append(msg.get("agent"))

    assert observed_agents, "expected retried message to persist during streaming retry"
    assert set(observed_agents) == {"AgentA"}

    retried = [
        m for m in agency.thread_manager.get_all_messages() if "Retried answer from A" in str(m.get("content", ""))
    ]
    assert len(retried) == 1
    assert retried[0]["agent"] == "AgentA"


@pytest.mark.asyncio
async def test_guardrail_retry_input_after_handoff_is_stored_under_starting_agent() -> None:
    """The SDK saves retry input before ``on_agent_start``; it must not land under the previous handoff agent."""
    agency, agent_a = _build_handoff_guardrail_agency()
    await agent_a.get_response(
        "hi",
        sender_name="CallerAgent",
        agency_context=agency.get_agent_context("AgentA"),
        run_config_override=RunConfig(session_input_callback=lambda history, new: [*history, *new, _user_item("note")]),
    )
    notes = [m for m in agency.thread_manager.get_all_messages() if m.get("content") == "note"]
    assert [m["agent"] for m in notes] == ["AgentA", "AgentA"]


async def _run_agency(
    agency: Agency, message: str | list[TResponseInputItem], *, stream: bool, hooks_override: RunHooks | None = None
) -> None:
    if stream:
        async for _ in agency.get_response_stream(message, recipient_agent="AgentA", hooks_override=hooks_override):
            pass
    else:
        await agency.get_response(message, recipient_agent="AgentA", hooks_override=hooks_override)


@function_tool
def _return_assistant_json() -> str:
    return json.dumps({"assistant": "AgentB"})


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_regular_tool_assistant_json_keeps_attribution_while_real_handoff_switches(stream: bool) -> None:
    """Regular tool returning {"assistant": "AgentB"} stays under AgentA; a real handoff switches to AgentB."""
    steps = [("tool", "_return_assistant_json"), ("handoff", "transfer_to_AgentB")]
    agent_a = Agent(name="AgentA", instructions="a", tools=[_return_assistant_json], model=_ScriptedHandoffModel(steps))
    agent_b = Agent(name="AgentB", instructions="b", model=_ScriptedHandoffModel([("text", "Reply from B")]))
    agency = Agency(agent_a, agent_b, communication_flows=[(agent_a, agent_b, Handoff)])
    await _run_agency(agency, "check tool, then transfer", stream=stream)
    messages = agency.thread_manager.get_all_messages()
    tool_msgs = [m for m in messages if m.get("type") in {"function_call", "function_call_output"}]
    assert [m["agent"] for m in tool_msgs] == ["AgentA"] * 4
    reply_b = [m for m in messages if "Reply from B" in str(m.get("content", ""))]
    assert len(reply_b) == 1 and reply_b[0]["agent"] == "AgentB"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_supplied_history_handoff_output_does_not_switch_agent_attribution(stream: bool) -> None:
    """Past handoff output in supplied list history must not attribute AgentA's new reply to AgentB."""
    agent_a = Agent(name="AgentA", instructions="a", model=_ScriptedHandoffModel([("text", "Fresh reply from A")]))
    agent_b = Agent(name="AgentB", instructions="b", model=DeterministicModel())
    agency = Agency(agent_a, agent_b, communication_flows=[(agent_a, agent_b, Handoff)])
    supplied_input: list[TResponseInputItem] = [
        {"role": "user", "content": "earlier"},
        {"type": "function_call", "call_id": "past_1", "name": "transfer_to_AgentB", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "past_1", "output": json.dumps({"assistant": "AgentB"})},
        {"role": "user", "content": "follow-up"},
    ]
    await _run_agency(agency, supplied_input, stream=stream)
    reply = [m for m in agency.thread_manager.get_all_messages() if "Fresh reply from A" in str(m.get("content", ""))]
    assert len(reply) == 1 and reply[0]["agent"] == "AgentA"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_caller_hooks_override_runs_alongside_session_agent_tracking(stream: bool) -> None:
    """Caller hooks_override still receives on_agent_start while session tracks active handoff agent."""
    started_agents: list[str] = []

    class _RecordingHooks(RunHooks):
        async def on_agent_start(self, context: Any, agent: Any) -> None:
            started_agents.append(agent.name)

    agent_a = Agent(name="AgentA", instructions="a", model=_ScriptedHandoffModel([("handoff", "transfer_to_AgentB")]))
    agent_b = Agent(name="AgentB", instructions="b", model=_ScriptedHandoffModel([("text", "Handled by B")]))
    agency = Agency(agent_a, agent_b, communication_flows=[(agent_a, agent_b, Handoff)])
    await _run_agency(agency, "route", stream=stream, hooks_override=_RecordingHooks())
    assert started_agents == ["AgentA", "AgentB"]
    reply = [m for m in agency.thread_manager.get_all_messages() if "Handled by B" in str(m.get("content", ""))]
    assert len(reply) == 1 and reply[0]["agent"] == "AgentB"
