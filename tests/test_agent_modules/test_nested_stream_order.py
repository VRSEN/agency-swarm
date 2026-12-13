import asyncio
import json
from collections.abc import AsyncIterator

import pytest
from agents import ModelSettings, Tool
from agents.agent_output import AgentOutputSchemaBase
from agents.handoffs import Handoff
from agents.items import TResponseInputItem, TResponseStreamEvent
from agents.models.interface import ModelTracing
from openai.types.responses import ResponseReasoningItem
from openai.types.responses.response_prompt_param import ResponsePromptParam

from agency_swarm import Agency, Agent, function_tool
from tests.test_agent_modules.test_system_reminders_streaming import (
    _function_call,
    _message,
    _ScriptedStreamModel,
)


class _YieldingModel(_ScriptedStreamModel):
    async def stream_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> AsyncIterator[TResponseStreamEvent]:
        async for event in super().stream_response(
            system_instructions,
            input,
            model_settings,
            tools,
            output_schema,
            handoffs,
            tracing,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            prompt=prompt,
        ):
            # Give the shared history consumer time to persist each batch
            # while the nested agent is still running.
            await asyncio.sleep(0.005)
            yield event


@function_tool
def lookup(word: str) -> str:
    """Return a local test word."""
    return word


def _send(recipient: str) -> str:
    return json.dumps({"recipient_agent": recipient, "message": "go", "additional_instructions": ""})


@pytest.mark.asyncio
async def test_nested_stream_preserves_middle_agent_order() -> None:
    parent_reason = ResponseReasoningItem(id="rs_parent", summary=[], type="reasoning", encrypted_content="synthetic")
    middle_reason = ResponseReasoningItem(id="rs_middle", summary=[], type="reasoning", encrypted_content="synthetic")
    middle_intro = _message("Checking the facts")
    first = _function_call("lookup", '{"word":"alpha"}')
    second = _function_call("lookup", '{"word":"beta"}')
    router = Agent(
        name="Router",
        model=_YieldingModel(
            [
                lambda tools, handoffs: [parent_reason, _function_call("send_message", _send("Middle"))],
                lambda tools, handoffs: [_message("Router done")],
            ]
        ),
    )
    middle = Agent(
        name="Middle",
        tools=[lookup],
        model=_YieldingModel(
            [
                lambda tools, handoffs: [middle_reason, middle_intro, first, second],
                lambda tools, handoffs: [_function_call("send_message", _send("Writer"))],
                lambda tools, handoffs: [_message("Middle done")],
            ]
        ),
    )
    writer = Agent(name="Writer", model=_YieldingModel([lambda tools, handoffs: [_message("Writer done")]]))
    agency = Agency(router, communication_flows=[(router, middle), (middle, writer)])
    async for _ in agency.get_response_stream("Check the facts"):
        pass

    expected_ids = [middle_reason.id, middle_intro.id, first.id, second.id]
    messages = agency.thread_manager.get_all_messages()
    assert any(item.get("agent") == "Writer" for item in messages)
    saved_ids = [item.get("id") for item in messages]
    start = saved_ids.index(middle_reason.id)
    assert saved_ids[start : start + len(expected_ids)] == expected_ids
    assert all(saved_ids.count(item_id) == 1 for item_id in expected_ids)


@pytest.mark.asyncio
async def test_stream_persistence_never_saves_orphaned_tool_calls() -> None:
    """SDK-native session persistence only writes completed turns, never mid-turn orphaned tool calls."""
    snapshots_with_orphans = 0

    def on_save(messages: list[TResponseInputItem]) -> None:
        nonlocal snapshots_with_orphans
        calls = {m.get("call_id") for m in messages if isinstance(m, dict) and m.get("type") == "function_call"}
        outs = {m.get("call_id") for m in messages if isinstance(m, dict) and m.get("type") == "function_call_output"}
        if calls - outs:
            snapshots_with_orphans += 1

    worker = Agent(
        name="Worker",
        tools=[lookup],
        model=_YieldingModel(
            [
                lambda tools, handoffs: [_function_call("lookup", '{"word":"alpha"}')],
                lambda tools, handoffs: [_message("Worker done")],
            ]
        ),
    )
    agency = Agency(worker, save_threads_callback=on_save)
    async for _ in agency.get_response_stream("Look up alpha"):
        pass

    assert snapshots_with_orphans == 0
    stored = agency.thread_manager.get_all_messages()
    assert [m.get("type") for m in stored] == ["message", "function_call", "function_call_output", "message"]


@pytest.mark.asyncio
async def test_nested_stream_turn2_replays_intact_reasoning_pairs() -> None:
    """Turn 2 replays Middle's history with every reasoning item directly before its paired items."""
    observed_middle_inputs: list[list[TResponseInputItem]] = []

    class _RecordingModel(_YieldingModel):
        async def stream_response(
            self,
            system_instructions,
            input,
            model_settings,
            tools,
            output_schema,
            handoffs,
            tracing,
            *,
            previous_response_id,
            conversation_id,
            prompt,
        ):
            if isinstance(input, list):
                observed_middle_inputs.append(list(input))
            async for event in super().stream_response(
                system_instructions,
                input,
                model_settings,
                tools,
                output_schema,
                handoffs,
                tracing,
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
                prompt=prompt,
            ):
                yield event

    parent_reason = ResponseReasoningItem(id="rs_parent_t1", summary=[], type="reasoning", encrypted_content="enc")
    middle_reason = ResponseReasoningItem(id="rs_middle_t1", summary=[], type="reasoning", encrypted_content="enc")
    middle_intro = _message("Checking the facts")
    first = _function_call("lookup", '{"word":"alpha"}')
    second = _function_call("lookup", '{"word":"beta"}')

    router = Agent(
        name="Router",
        model=_YieldingModel(
            [
                lambda tools, handoffs: [parent_reason, _function_call("send_message", _send("Middle"))],
                lambda tools, handoffs: [_message("Router done 1")],
                lambda tools, handoffs: [_function_call("send_message", _send("Middle"))],
                lambda tools, handoffs: [_message("Router done 2")],
            ]
        ),
    )
    middle = Agent(
        name="Middle",
        tools=[lookup],
        model=_RecordingModel(
            [
                lambda tools, handoffs: [middle_reason, middle_intro, first, second],
                lambda tools, handoffs: [_function_call("send_message", _send("Writer"))],
                lambda tools, handoffs: [_message("Middle done 1")],
                lambda tools, handoffs: [_message("Middle done 2")],
            ]
        ),
    )
    writer = Agent(name="Writer", model=_YieldingModel([lambda tools, handoffs: [_message("Writer done")]]))
    agency = Agency(router, communication_flows=[(router, middle), (middle, writer)])

    async for _ in agency.get_response_stream("Turn 1"):
        pass
    async for _ in agency.get_response_stream("Turn 2"):
        pass

    assert len(observed_middle_inputs) >= 4
    turn2_replay = observed_middle_inputs[-1]
    replay_ids = [item.get("id") for item in turn2_replay if isinstance(item, dict)]
    expected_ids = [middle_reason.id, middle_intro.id, first.id, second.id]
    start = replay_ids.index(middle_reason.id)
    assert replay_ids[start : start + len(expected_ids)] == expected_ids


@pytest.mark.asyncio
async def test_stream_and_non_stream_produce_matching_history() -> None:
    """Running the same scripted flow via get_response and get_response_stream stores identical history."""

    def _build_agency() -> Agency:
        router = Agent(
            name="Router",
            model=_YieldingModel(
                [
                    lambda tools, handoffs: [_function_call("send_message", _send("Worker"))],
                    lambda tools, handoffs: [_message("Router final")],
                ]
            ),
        )
        worker = Agent(
            name="Worker",
            tools=[lookup],
            model=_YieldingModel(
                [
                    lambda tools, handoffs: [_function_call("lookup", '{"word":"alpha"}')],
                    lambda tools, handoffs: [_message("Worker final")],
                ]
            ),
        )
        return Agency(router, communication_flows=[(router, worker)])

    sync_agency = _build_agency()
    await sync_agency.get_response("Check alpha")

    stream_agency = _build_agency()
    async for _ in stream_agency.get_response_stream("Check alpha"):
        pass

    def _normalize(messages: list[TResponseInputItem]) -> list[tuple[object, ...]]:
        return [
            (
                m.get("agent"),
                m.get("callerAgent"),
                m.get("type"),
                m.get("role"),
                m.get("name"),
                m.get("content"),
            )
            for m in messages
            if isinstance(m, dict)
        ]

    assert _normalize(stream_agency.thread_manager.get_all_messages()) == _normalize(
        sync_agency.thread_manager.get_all_messages()
    )


@pytest.mark.asyncio
async def test_parallel_subagents_preserve_all_turns_and_tool_outputs() -> None:
    """Parallel send_message calls to distinct sub-agents save both sub-agents and all tool outputs whole."""
    b2_started = asyncio.Event()

    @function_tool
    async def fast_tool() -> str:
        await asyncio.wait_for(b2_started.wait(), timeout=2.0)
        return "fast_ok"

    @function_tool
    async def slow_tool() -> str:
        b2_started.set()
        await asyncio.sleep(0.05)
        return "slow_ok"

    coord = Agent(
        name="Coord",
        model=_YieldingModel(
            [
                lambda tools, handoffs: [
                    _function_call("send_message", _send("WorkerA")),
                    _function_call("send_message", _send("WorkerB")),
                ],
                lambda tools, handoffs: [_message("Coord done")],
            ]
        ),
    )
    worker_a = Agent(
        name="WorkerA",
        tools=[fast_tool],
        model=_YieldingModel(
            [
                lambda tools, handoffs: [_function_call("fast_tool", "{}")],
                lambda tools, handoffs: [_message("WorkerA done")],
            ]
        ),
    )
    worker_b = Agent(
        name="WorkerB",
        tools=[slow_tool],
        model=_YieldingModel(
            [
                lambda tools, handoffs: [
                    ResponseReasoningItem(id="rs_wb", summary=[], type="reasoning", encrypted_content="enc"),
                    _function_call("slow_tool", "{}"),
                ],
                lambda tools, handoffs: [_message("WorkerB done")],
            ]
        ),
    )
    agency = Agency(coord, communication_flows=[(coord, worker_a), (coord, worker_b)])
    async for _ in agency.get_response_stream("Run in parallel"):
        pass

    messages = agency.thread_manager.get_all_messages()
    calls = {m.get("call_id") for m in messages if isinstance(m, dict) and m.get("type") == "function_call"}
    outputs = {m.get("call_id") for m in messages if isinstance(m, dict) and m.get("type") == "function_call_output"}
    assert calls and calls == outputs
    assert (
        len(
            [
                m
                for m in messages
                if isinstance(m, dict) and m.get("agent") == "WorkerA" and m.get("role") == "assistant"
            ]
        )
        == 1
    )
    assert (
        len(
            [
                m
                for m in messages
                if isinstance(m, dict) and m.get("agent") == "WorkerB" and m.get("role") == "assistant"
            ]
        )
        == 1
    )


@pytest.mark.asyncio
async def test_immediate_cancel_mid_turn_leaves_clean_history_for_next_turn() -> None:
    """Cancelling a stream mid-tool leaves no orphaned function_call for the subsequent turn."""
    tool_entered = asyncio.Event()
    release_tool = asyncio.Event()
    replayed_inputs: list[list[TResponseInputItem]] = []

    class _CaptureModel(_YieldingModel):
        async def stream_response(
            self,
            system_instructions,
            input,
            model_settings,
            tools,
            output_schema,
            handoffs,
            tracing,
            *,
            previous_response_id,
            conversation_id,
            prompt,
        ):
            if isinstance(input, list):
                replayed_inputs.append(list(input))
            async for event in super().stream_response(
                system_instructions,
                input,
                model_settings,
                tools,
                output_schema,
                handoffs,
                tracing,
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
                prompt=prompt,
            ):
                yield event

    @function_tool
    async def blocking_tool() -> str:
        tool_entered.set()
        await release_tool.wait()
        return "done"

    agent = Agent(
        name="Cancellable",
        tools=[blocking_tool],
        model=_CaptureModel(
            [
                lambda tools, handoffs: [
                    ResponseReasoningItem(id="rs_cancel", summary=[], type="reasoning", encrypted_content="enc"),
                    _function_call("blocking_tool", "{}"),
                ],
                lambda tools, handoffs: [_message("Should not run on turn 1")],
                lambda tools, handoffs: [_message("Recovered on turn 2")],
            ]
        ),
    )
    agency = Agency(agent)
    stream = agency.get_response_stream("Start blocking tool")

    async def _drain() -> None:
        async for _ in stream:
            pass

    task = asyncio.create_task(_drain())
    await asyncio.wait_for(tool_entered.wait(), timeout=3.0)
    stream.cancel(mode="immediate")
    release_tool.set()
    await asyncio.wait_for(task, timeout=3.0)

    async for _ in agency.get_response_stream("Continue cleanly"):
        pass

    assert len(replayed_inputs) >= 2
    next_turn_input = replayed_inputs[-1]
    calls = {m.get("call_id") for m in next_turn_input if isinstance(m, dict) and m.get("type") == "function_call"}
    outputs = {
        m.get("call_id") for m in next_turn_input if isinstance(m, dict) and m.get("type") == "function_call_output"
    }
    assert calls == outputs
    assert not any(isinstance(m, dict) and m.get("id") == "rs_cancel" for m in next_turn_input)
