import logging

import pytest
from agents import GuardrailFunctionOutput, RunContextWrapper, input_guardrail

from agency_swarm import Agency, Agent, Handoff
from agency_swarm.realtime.agent import RealtimeAgent


@input_guardrail
def block_bulk_refunds(
    ctx: RunContextWrapper[None], agent: Agent, user_input: str | list[object]
) -> GuardrailFunctionOutput:
    return GuardrailFunctionOutput(output_info=None, tripwire_triggered="bulk refund" in str(user_input))


def test_realtime_agent_warns_when_input_guardrails_are_dropped(caplog: pytest.LogCaptureFixture) -> None:
    support = Agent(name="Support", instructions="Handle refunds.", input_guardrails=[block_bulk_refunds])

    with caplog.at_level(logging.WARNING, logger="agency_swarm.realtime.agent"):
        realtime_agent = RealtimeAgent(support)

    assert not hasattr(realtime_agent, "input_guardrails")
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "Support" in message
    assert "block_bulk_refunds" in message


def test_to_realtime_warns_for_each_agent_with_input_guardrails(caplog: pytest.LogCaptureFixture) -> None:
    support = Agent(name="Support", instructions="Handle refunds.", input_guardrails=[block_bulk_refunds])
    billing = Agent(name="Billing", instructions="Handle billing.")
    agency = Agency(support, communication_flows=[(support > billing, Handoff)])

    with caplog.at_level(logging.WARNING, logger="agency_swarm.realtime.agent"):
        agency.to_realtime()

    messages = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(messages) == 1
    assert "Support" in messages[0]


def test_realtime_agent_does_not_warn_without_input_guardrails(caplog: pytest.LogCaptureFixture) -> None:
    billing = Agent(name="Billing", instructions="Handle billing.")

    with caplog.at_level(logging.WARNING, logger="agency_swarm.realtime.agent"):
        RealtimeAgent(billing)

    assert [record for record in caplog.records if record.levelno == logging.WARNING] == []
