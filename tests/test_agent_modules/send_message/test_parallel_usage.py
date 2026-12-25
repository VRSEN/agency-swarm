"""Exercise concurrent send_message calls through the SDK runner without network access."""

import asyncio
import json

import pytest
from agents import AgentHookContext, AgentHooks
from agents.items import TResponseOutputItem

from agency_swarm import Agency, Agent, MasterContext
from agency_swarm.utils.usage_tracking import calculate_usage_with_cost, extract_usage_from_run_result
from tests.deterministic_model import DeterministicModel
from tests.test_agent_modules.test_system_reminders_streaming import _function_call, _message, _ScriptedStreamModel


class _WaitForBothWorkers(AgentHooks[MasterContext]):
    def __init__(self) -> None:
        self.barrier = asyncio.Barrier(2)

    async def on_start(self, context: AgentHookContext[MasterContext], agent: Agent) -> None:
        # Neither recipient can return before both invocations have selected their agent.
        await self.barrier.wait()


def _parallel_agency() -> Agency:
    calls: list[TResponseOutputItem] = [
        _function_call(
            "send_message", json.dumps({"recipient_agent": name, "message": "Review", "additional_instructions": ""})
        )
        for name in ("Writer", "Reviewer")
    ]
    router = Agent(
        name="Router",
        model=_ScriptedStreamModel([lambda tools, handoffs: calls, lambda tools, handoffs: [_message("Done")]]),
    )
    hooks = _WaitForBothWorkers()
    writer = Agent(name="Writer", model=DeterministicModel("writer-model", "Draft"), hooks=hooks)
    reviewer = Agent(name="Reviewer", model=DeterministicModel("review-model", "Looks good"), hooks=hooks)
    return Agency(router, communication_flows=[(router, writer), (router, reviewer)])


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_parallel_send_message_prices_each_recipient_model(streaming: bool) -> None:
    agency = _parallel_agency()
    async with asyncio.timeout(10):
        if streaming:
            stream = agency.get_response_stream("Review the draft")
            async for _ in stream:
                pass
            result = stream.final_result
        else:
            result = await agency.get_response("Review the draft")

    assert result is not None and result.final_output == "Done"
    usage = extract_usage_from_run_result(result)
    assert usage is not None
    prices = {"writer-model": {"output_cost_per_token": 1.0}, "review-model": {"output_cost_per_token": 10.0}}
    # DeterministicModel bills one token per word. The router is unpriced.
    assert calculate_usage_with_cost(usage, pricing_data=prices, run_result=result).total_cost == 1 + 2 * 10
