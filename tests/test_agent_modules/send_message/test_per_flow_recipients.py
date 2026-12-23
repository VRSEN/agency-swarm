"""Per-flow recipient isolation for SendMessage tools.

A recipient registered through a gated SendMessage subclass
(``needs_approval=True``) must not become reachable through the sender's
default ``send_message`` tool just because both tools share one runtime
state.
"""

from agency_swarm import Agent
from agency_swarm.agent.context_types import AgentRuntimeState
from agency_swarm.agent.subagents import register_subagent
from agency_swarm.tools.send_message import SendMessage


class GatedSendMessage(SendMessage):
    tool_name = "send_message_ops"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.needs_approval = True


def _recipient_enum(tool: SendMessage) -> list[str]:
    return tool.params_json_schema["properties"]["recipient_agent"]["enum"]


def test_gated_recipient_is_not_reachable_through_default_tool() -> None:
    sender = Agent(name="CEO", instructions="Coordinate.")
    ops = Agent(name="Ops", instructions="Operations.")
    helper = Agent(name="Helper", instructions="Help.")
    runtime_state = AgentRuntimeState()

    register_subagent(sender, ops, send_message_tool_class=GatedSendMessage, runtime_state=runtime_state)
    register_subagent(sender, helper, runtime_state=runtime_state)

    gated_tool = runtime_state.send_message_tools["GatedSendMessage"]
    default_tool = runtime_state.send_message_tools["SendMessage"]

    assert gated_tool.needs_approval is True
    assert set(gated_tool.recipients) == {"ops"}
    assert _recipient_enum(gated_tool) == ["Ops"]

    # The default tool must only expose its own flow's recipient, even
    # though the runtime state tracks both subagents.
    assert set(default_tool.recipients) == {"helper"}
    assert _recipient_enum(default_tool) == ["Helper"]
    assert set(runtime_state.subagents) == {"ops", "helper"}


def test_add_recipient_stays_scoped_to_one_tool() -> None:
    sender = Agent(name="CEO", instructions="Coordinate.")
    ops = Agent(name="Ops", instructions="Operations.")
    helper = Agent(name="Helper", instructions="Help.")
    runtime_state = AgentRuntimeState()

    register_subagent(sender, ops, send_message_tool_class=GatedSendMessage, runtime_state=runtime_state)
    register_subagent(sender, helper, runtime_state=runtime_state)

    extra = Agent(name="Extra", instructions="Extra help.")
    default_tool = runtime_state.send_message_tools["SendMessage"]
    default_tool.add_recipient(extra)

    gated_tool = runtime_state.send_message_tools["GatedSendMessage"]
    assert set(default_tool.recipients) == {"helper", "extra"}
    assert set(gated_tool.recipients) == {"ops"}
    # The runtime registry still learns about the new subagent.
    assert runtime_state.subagents["extra"] is extra
