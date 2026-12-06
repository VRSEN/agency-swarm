"""RunHooks that bind the per-user OAuth token contextvar for a run.

This is the first link of the OAuth storage chain: the hooks set the user contextvar
that :class:`agency_swarm.mcp.oauth.FileTokenStorage` reads on every operation to pick
the per-user token bucket.
"""

import logging
from typing import Any

from agents import Agent, RunHooks
from agents.lifecycle import AgentHookContext

from .oauth import _user_id_context

logger = logging.getLogger(__name__)


class OAuthStorageHooks(RunHooks[Any]):
    """RunHooks implementation for OAuth token storage.

    Sets the user_id contextvar from MasterContext at the start of each run,
    enabling per-user token isolation in FileTokenStorage.

    Agency installs this hook automatically when an agent has an OAuth MCP server:

        from agency_swarm import Agency, Agent
        from agency_swarm.mcp import MCPServerOAuth

        agent = Agent(
            name="OAuth Agent",
            instructions="Use the MCP tools.",
            mcp_servers=[
                MCPServerOAuth(
                    url="https://example.com/mcp",
                    name="example",
                )
            ],
        )
        agency = Agency(
            agent,
            oauth_token_path="./data",
        )
        response = await agency.get_response(
            "List my repositories.",
            context_override={"user_id": "user_123"},
        )
    """

    async def on_agent_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
        """Set user_id contextvar from MasterContext when an agent starts."""
        run_context = context.context
        user_id = run_context.user_context.get("user_id") if hasattr(run_context, "user_context") else None
        _user_id_context.set(user_id)
        logger.debug(f"OAuth user_id context set to: {user_id}")

    async def on_agent_end(self, context: AgentHookContext[Any], agent: Agent[Any], output: Any) -> None:
        """Clear user_id contextvar when an agent finishes."""
        _user_id_context.set(None)
        logger.debug("OAuth user_id context cleared")
