import asyncio
from collections.abc import AsyncIterator, Callable
from typing import cast

import pytest
from agents import GuardrailFunctionOutput, InputGuardrail, ModelSettings, RunContextWrapper, Tool
from agents.agent_output import AgentOutputSchemaBase
from agents.handoffs import Handoff as SdkHandoff
from agents.items import TResponseInputItem, TResponseStreamEvent
from agents.models.interface import ModelTracing
from openai.types.responses import ResponseReasoningItem
from openai.types.responses.response_prompt_param import ResponsePromptParam

from agency_swarm import Agency, Agent, function_tool
from agency_swarm.tools import Handoff
from tests.test_agent_modules.test_nested_stream_order import _send, _YieldingModel
from tests.test_agent_modules.test_system_reminders_streaming import _function_call, _message

_StepFn = Callable[[list[Tool], list[SdkHandoff]], list[object]]


class _RecordingYieldingModel(_YieldingModel):
    def __init__(self, steps: list[_StepFn], sink: list[list[TResponseInputItem]]) -> None:
        super().__init__(steps)
        self._sink = sink

    async def stream_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[SdkHandoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> AsyncIterator[TResponseStreamEvent]:
        if isinstance(input, list):
            self._sink.append(list(input))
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


def _build_nested_guardrail_agency(handoff_seen: asyncio.Event) -> Agency:
    async def parallel_trip(
        ctx: RunContextWrapper[object], agent: object, input_data: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        await asyncio.wait_for(handoff_seen.wait(), timeout=2.0)
        return GuardrailFunctionOutput(output_info="Guarded rejected input", tripwire_triggered=True)

    leaf = Agent(name="Leaf", model=_YieldingModel([lambda t, h: [_message("Leaf reply")]]))
    target = Agent(name="HandoffTarget", model=_YieldingModel([lambda t, h: [_message("Target reply")]]))
    sibling = Agent(name="Sibling", model=_YieldingModel([lambda t, h: [_message("Sibling reply")]]))
    guarded = Agent(
        name="Guarded",
        input_guardrails=[InputGuardrail(guardrail_function=parallel_trip, run_in_parallel=True)],
        model=_YieldingModel(
            [
                lambda t, h: [
                    _function_call("send_message", _send("Leaf")),
                    _function_call(h[0].tool_name, '{"recipient_agent": "HandoffTarget"}'),
                ]
            ]
        ),
    )
    parent = Agent(
        name="Parent",
        model=_YieldingModel(
            [
                lambda t, h: [_function_call("send_message", _send("Sibling"))],
                lambda t, h: [_function_call("send_message", _send("Guarded"))],
                lambda t, h: [_message("Parent final")],
            ]
        ),
    )
    flows = [(parent, sibling), (parent, guarded), (guarded, leaf), (guarded > target, Handoff)]
    return Agency(parent, communication_flows=flows)


def _assert_balanced_calls(items: list[TResponseInputItem]) -> None:
    dicts = [cast(dict[str, object], m) for m in items if isinstance(m, dict)]
    calls = {m.get("call_id") for m in dicts if m.get("type") == "function_call"}
    outputs = {m.get("call_id") for m in dicts if m.get("type") == "function_call_output"}
    assert calls == outputs


@pytest.mark.asyncio
async def test_nested_stream_input_guardrail_prunes_descendants_after_handoff() -> None:
    """Tripping a child input guardrail after handoff prunes its descendants but keeps parent and sibling items."""
    handoff_seen = asyncio.Event()
    agency = _build_nested_guardrail_agency(handoff_seen)

    async for event in agency.get_response_stream("Run parent"):
        if (
            getattr(event, "type", None) == "run_item_stream_event"
            and getattr(event, "name", None) == "handoff_occured"
        ):
            handoff_seen.set()

    assert handoff_seen.is_set()
    messages = [cast(dict[str, object], m) for m in agency.thread_manager.get_all_messages()]
    agents = [m.get("agent") for m in messages]
    assert "Leaf" not in agents
    assert "HandoffTarget" not in agents
    assert not any(m.get("message_origin") == "handoff_reminder" for m in messages)

    sibling_msgs = [m for m in messages if m.get("agent") == "Sibling"]
    assert [m.get("role") for m in sibling_msgs] == ["user", "assistant"]

    guarded_msgs = [m for m in messages if m.get("agent") == "Guarded"]
    assert [(m.get("role"), m.get("message_origin")) for m in guarded_msgs] == [
        ("user", None),
        ("assistant", "input_guardrail_message"),
    ]

    parent_msgs = [m for m in messages if m.get("agent") == "Parent"]
    _assert_balanced_calls(cast(list[TResponseInputItem], parent_msgs))
    parent_outputs = [m.get("output") for m in parent_msgs if m.get("type") == "function_call_output"]
    assert parent_outputs == ["Sibling reply", "Guarded rejected input"]
    assert any(m.get("role") == "assistant" for m in parent_msgs)


def _reasoning(item_id: str, encrypted: str) -> ResponseReasoningItem:
    return ResponseReasoningItem(id=item_id, summary=[], type="reasoning", encrypted_content=encrypted)


def _build_nested_cancel_agency(
    sub_blocked: asyncio.Event,
    sub_cancelled: asyncio.Event,
    parent_inputs: list[list[TResponseInputItem]],
    sub_inputs: list[list[TResponseInputItem]],
) -> Agency:
    @function_tool
    async def fast_sub_tool() -> str:
        return "fast_ok"

    @function_tool
    async def blocking_sub_tool() -> str:
        sub_blocked.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            sub_cancelled.set()
            raise
        return "unreachable"

    sub_steps: list[_StepFn] = [
        lambda t, h: [_reasoning("rs_sub_ok", "e1"), _function_call("fast_sub_tool", "{}")],
        lambda t, h: [_reasoning("rs_sub_cancel", "e2"), _function_call("blocking_sub_tool", "{}")],
        lambda t, h: [_message("SubAgent turn 2 clean")],
    ]
    parent_steps: list[_StepFn] = [
        lambda t, h: [_reasoning("rs_parent_cancel", "e0"), _function_call("send_message", _send("SubAgent"))],
        lambda t, h: [_function_call("send_message", _send("SubAgent"))],
        lambda t, h: [_message("Parent turn 2 clean")],
    ]
    sub = Agent(
        name="SubAgent", tools=[fast_sub_tool, blocking_sub_tool], model=_RecordingYieldingModel(sub_steps, sub_inputs)
    )
    parent = Agent(name="Parent", model=_RecordingYieldingModel(parent_steps, parent_inputs))
    return Agency(parent, communication_flows=[(parent, sub)])


@pytest.mark.asyncio
async def test_nested_stream_cancel_mid_subagent_turn_allows_clean_next_turn() -> None:
    """Canceling immediately during a sub-agent tool call leaves clean history for the next streamed turn."""
    sub_blocked = asyncio.Event()
    sub_cancelled = asyncio.Event()
    parent_inputs: list[list[TResponseInputItem]] = []
    sub_inputs: list[list[TResponseInputItem]] = []
    agency = _build_nested_cancel_agency(sub_blocked, sub_cancelled, parent_inputs, sub_inputs)

    stream = agency.get_response_stream("Turn 1")

    async def _drain() -> None:
        async for _ in stream:
            pass

    task = asyncio.create_task(_drain())
    await asyncio.wait_for(sub_blocked.wait(), timeout=3.0)
    stream.cancel(mode="immediate")
    await asyncio.wait_for(task, timeout=3.0)
    await asyncio.wait_for(sub_cancelled.wait(), timeout=1.0)

    after_cancel = agency.thread_manager.get_all_messages()
    _assert_balanced_calls(after_cancel)
    after_cancel_ids = {m.get("id") for m in after_cancel if isinstance(m, dict)}
    assert "rs_parent_cancel" not in after_cancel_ids
    assert "rs_sub_cancel" not in after_cancel_ids
    assert "rs_sub_ok" in after_cancel_ids

    turn2 = agency.get_response_stream("Turn 2")
    async for _ in turn2:
        pass
    assert turn2.final_output == "Parent turn 2 clean"

    for replayed in (parent_inputs[-1], sub_inputs[-1]):
        _assert_balanced_calls(replayed)
        replayed_ids = {m.get("id") for m in replayed if isinstance(m, dict)}
        assert "rs_parent_cancel" not in replayed_ids
        assert "rs_sub_cancel" not in replayed_ids
