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
