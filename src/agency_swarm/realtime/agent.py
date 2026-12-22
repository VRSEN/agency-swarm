import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any, cast

from agents import RunContextWrapper
from agents.agent import MCPConfig
from agents.realtime import RealtimeAgent as SDKRealtimeAgent

from agency_swarm.agent.core import Agent
from agency_swarm.context import MasterContext

logger = logging.getLogger(__name__)


class RealtimeAgent(SDKRealtimeAgent[MasterContext]):
    """RealtimeAgent wrapper that preserves the interface of agency_swarm.agent.core.Agent.

    Mirrors `agents.realtime.RealtimeAgent`. Input guardrails on the source agent are not
    carried over: the SDK realtime agent has no `input_guardrails` field and its session never
    runs them, so a warning is logged for each agent that has some.
    """

    def __init__(self, source: Agent) -> None:
        self._source = source
        instructions = _wrap_instructions(source)
        super().__init__(
            name=source.name,
            instructions=instructions,
            handoff_description=source.handoff_description,
            tools=list(source.tools),
            mcp_servers=list(source.mcp_servers),
            mcp_config=cast(MCPConfig, dict(source.mcp_config or {})),
            prompt=source.prompt if (source.prompt is None or not callable(source.prompt)) else None,
            output_guardrails=list(source.output_guardrails),
        )
        if source.input_guardrails:
            names = ", ".join(guardrail.get_name() for guardrail in source.input_guardrails)
            logger.warning(
                "Agent '%s' has input guardrails (%s) that will not run in realtime sessions: "
                "the Agents SDK realtime session does not run them.",
                source.name,
                names,
            )
        # Read only for the entry agent: a realtime session keeps one voice for the whole call.
        self.voice = source.voice

    @property
    def source(self) -> Agent:
        """Return the originating agency-swarm Agent."""
        return self._source


def _wrap_instructions(
    agent: Agent,
) -> str | Callable[[RunContextWrapper[Any], SDKRealtimeAgent[MasterContext]], Awaitable[str]] | None:
    instructions = agent.instructions
    if instructions is None or isinstance(instructions, str):
        return instructions

    typed = cast(Callable[[RunContextWrapper[Any], Agent], Awaitable[str] | str], instructions)

    async def _wrapped(ctx: RunContextWrapper[Any], _: SDKRealtimeAgent[MasterContext]) -> str:
        result = typed(ctx, agent)
        if inspect.isawaitable(result):
            return await result
        return result

    return _wrapped
