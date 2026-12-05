"""Compatibility helpers for agency flow parsing."""

from agency_swarm.agent.agent_flow import AgentFlow
from agency_swarm.agent.core import Agent

CommunicationFlowEntry = (
    tuple[Agent, Agent]  # Basic (sender, receiver) pair
    | tuple[AgentFlow, type]  # Agent flow with tool class
    | tuple[Agent, Agent, type]  # Individual (sender, receiver, tool_class)
    | tuple[Agent, Agent, list[type] | tuple[type, ...]]  # Individual pair with multiple tool classes
    | AgentFlow  # Standalone agent flow (uses default tool)
)

ParseAgentFlowsResult = tuple[
    list[tuple[Agent, Agent]],
    dict[tuple[str, str], list[type]],
    set[tuple[str, str]],
]
