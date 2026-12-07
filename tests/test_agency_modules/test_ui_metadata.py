"""
Tests for UI metadata payloads and demo launcher configuration.
"""

import inspect

import pytest
from openai import AsyncOpenAI

from agency_swarm import Agency, Agent


class TestMetadataDetails:
    def test_get_metadata_rich_metadata(self):
        """Ensure metadata includes tool details and agency info."""
        from agents import function_tool

        @function_tool
        def sample_tool(text: str) -> str:
            """Echo text."""
            return text

        agent = Agent(name="ToolAgent", instructions="Use the tool", tools=[sample_tool])
        agency = Agency(agent, name="ToolAgency", shared_instructions="shared.md")

        payload = agency.get_metadata()

        agent_node = next(n for n in payload["nodes"] if n["id"] == "ToolAgent")
        data = agent_node["data"]
        assert data["toolCount"] == 1
        assert data["tools"][0]["name"] == "sample_tool"
        assert "inputSchema" in data["tools"][0]
        assert "text" in data["tools"][0]["inputSchema"].get("properties", {})
        data["tools"][0]["inputSchema"]["properties"]["injected"] = {"type": "string"}
        assert "injected" not in sample_tool.params_json_schema.get("properties", {})
        assert data["instructions"].startswith("shared.md")

        meta = payload["metadata"]
        assert meta["agencyName"] == "ToolAgency"
        assert meta["layoutAlgorithm"] == "hierarchical"
        assert meta["agents"] == ["ToolAgent"]

    def test_get_metadata_includes_quick_replies(self):
        agent = Agent(
            name="QuickRepliesAgent",
            instructions="Use quick replies",
            conversation_starters=["I need help with billing"],
            quick_replies=["hi", "hello"],
        )
        agency = Agency(agent)

        payload = agency.get_metadata()
        agent_node = next(n for n in payload["nodes"] if n["id"] == "QuickRepliesAgent")

        data = agent_node["data"]
        assert data["conversationStarters"] == ["I need help with billing"]
        assert data["quickReplies"] == ["hi", "hello"]

    def test_get_metadata_uses_openrouter_model_alias(self):
        from agency_swarm.utils.openrouter import build_openrouter_chat_model

        model = build_openrouter_chat_model(
            "openrouter/anthropic/claude-sonnet-4.5",
            openai_client=AsyncOpenAI(api_key="sk-openrouter", base_url="https://openrouter.ai/api/v1"),
        )
        agent = Agent(name="OpenRouterAgent", instructions="Use OpenRouter", model=model)
        agency = Agency(agent)

        payload = agency.get_metadata()
        agent_node = next(n for n in payload["nodes"] if n["id"] == "OpenRouterAgent")

        assert agent_node["data"]["model"] == "openrouter/anthropic/claude-sonnet-4.5"

    def test_hosted_mcp_tools_unique_ids(self):
        """HostedMCPTool instances should produce unique tool nodes and server labels."""
        from agents import HostedMCPTool

        agent = Agent(
            name="SearchCoordinator",
            instructions="Handle searches",
            tools=[
                HostedMCPTool(
                    tool_config={
                        "type": "mcp",
                        "server_label": "tavily-server",
                        "server_url": "https://example.com/tavily",
                        "require_approval": "never",
                    }
                ),
                HostedMCPTool(
                    tool_config={
                        "type": "mcp",
                        "server_label": "youtube-server",
                        "server_url": "https://example.com/youtube",
                        "require_approval": "never",
                    }
                ),
            ],
        )

        agency = Agency(agent)
        structure = agency.get_agency_graph()

        tool_nodes = [n for n in structure["nodes"] if n["type"] == "tool"]
        ids = [n["id"] for n in tool_nodes]
        assert len(ids) == len(set(ids))
        labels = [n["data"]["label"] for n in tool_nodes]
        assert "tavily-server" in labels and "youtube-server" in labels

    def test_get_agency_structure_deprecated_alias(self):
        agency = Agency(Agent(name="CEO", instructions="test"))

        with pytest.warns(DeprecationWarning, match="get_agency_structure"):
            structure = agency.get_agency_structure()

        assert structure == agency.get_agency_graph()


def test_server_and_local_demo_default_hosts():
    """Servers bind all interfaces so Docker and sandboxes reach them; local browser demos bind loopback."""
    from agency_swarm.agency.helpers import run_fastapi as run_fastapi_helper
    from agency_swarm.integrations.fastapi import run_fastapi
    from agency_swarm.integrations.mcp_server import run_mcp
    from agency_swarm.integrations.realtime import run_realtime
    from agency_swarm.ui.demos.realtime import RealtimeDemoLauncher

    agency = Agency(Agent(name="CEO", instructions="test"))

    servers = [run_fastapi, run_fastapi_helper, run_mcp, run_realtime, agency.run_fastapi]
    local_demos = [RealtimeDemoLauncher.start]
    for fn in servers:
        assert inspect.signature(fn).parameters["host"].default == "0.0.0.0", f"{fn} must default host to 0.0.0.0"
    for fn in local_demos:
        assert inspect.signature(fn).parameters["host"].default == "127.0.0.1", f"{fn} must default host to 127.0.0.1"
