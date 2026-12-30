"""sanitize_tool_calls_in_history must not leave tool results without their call."""

from agency_swarm.messages.message_formatter import MessageFormatter


def _call(call_id: str, name: str = "lookup") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}


def test_drops_the_tool_result_of_a_removed_call() -> None:
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [_call("call_1")]},
        {"role": "tool", "tool_call_id": "call_1", "content": "result"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "next"},
    ]

    sanitized = MessageFormatter.sanitize_tool_calls_in_history(history)

    assert "tool_calls" not in sanitized[1]
    assert [message for message in sanitized if message.get("role") == "tool"] == []
    assert [message.get("content") for message in sanitized] == ["hi", None, "done", "next"]


def test_keeps_the_tool_result_of_the_last_assistant_call() -> None:
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [_call("call_old")]},
        {"role": "tool", "tool_call_id": "call_old", "content": "old result"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": None, "tool_calls": [_call("call_new")]},
        {"role": "tool", "tool_call_id": "call_new", "content": "new result"},
    ]

    sanitized = MessageFormatter.sanitize_tool_calls_in_history(history)

    tool_messages = [message for message in sanitized if message.get("role") == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == ["call_new"]
    assert sanitized[-2]["tool_calls"] == [_call("call_new")]


def test_a_reused_call_id_keeps_its_tool_result() -> None:
    history = [
        {"role": "assistant", "content": None, "tool_calls": [_call("call_1")]},
        {"role": "assistant", "content": "done"},
        {"role": "assistant", "content": None, "tool_calls": [_call("call_1")]},
        {"role": "tool", "tool_call_id": "call_1", "content": "result"},
    ]

    sanitized = MessageFormatter.sanitize_tool_calls_in_history(history)

    assert [message.get("role") for message in sanitized] == ["assistant", "assistant", "assistant", "tool"]


def test_reused_id_with_two_completed_lookups() -> None:
    history = [
        {"role": "user", "content": "Check"},
        {"role": "assistant", "content": None, "tool_calls": [_call("A")]},
        {"role": "tool", "tool_call_id": "A", "content": "old"},
        {"role": "assistant", "content": "Done"},
        {"role": "user", "content": "Check again"},
        {"role": "assistant", "content": None, "tool_calls": [_call("A")]},
        {"role": "tool", "tool_call_id": "A", "content": "new"},
    ]

    out = MessageFormatter.sanitize_tool_calls_in_history(history)

    assert [m["content"] for m in out if m["role"] == "tool"] == ["new"]


def test_drops_a_tool_result_that_has_no_call_before_it() -> None:
    history = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "tool_call_id": "ghost", "content": "orphan"},
        {"role": "assistant", "content": "done"},
    ]

    sanitized = MessageFormatter.sanitize_tool_calls_in_history(history)

    assert [message.get("role") for message in sanitized] == ["user", "assistant"]


def test_drops_a_tool_result_that_arrives_before_its_call_batch() -> None:
    history = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "tool_call_id": "A", "content": "early"},
        {"role": "assistant", "content": "thinking"},
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [_call("A")]},
        {"role": "tool", "tool_call_id": "A", "content": "real"},
    ]

    sanitized = MessageFormatter.sanitize_tool_calls_in_history(history)

    assert [m["content"] for m in sanitized if m.get("role") == "tool"] == ["real"]
