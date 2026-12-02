"""Unit tests for FastAPI per-request `context_management` overrides."""

import pytest
from agents import OpenAIResponsesModel
from openai import AsyncOpenAI

from agency_swarm import Agency, Agent
from agency_swarm.integrations.fastapi_utils.endpoint_handlers import apply_openai_client_config
from agency_swarm.integrations.fastapi_utils.request_models import ClientConfig


def _build_responses_kwargs(agent: Agent) -> dict[str, object]:
    model_name = agent.model if isinstance(agent.model, str) else getattr(agent.model, "model", "")
    model = OpenAIResponsesModel(
        model=str(model_name),
        openai_client=AsyncOpenAI(api_key="sk-test-unused", base_url="http://127.0.0.1:9"),
    )
    return model._build_response_create_kwargs("sys", "hi", agent.model_settings, [], None, [])


@pytest.mark.parametrize(
    "requested_value",
    [
        [],
        [{"type": "compaction", "compact_threshold": 150_000}],
    ],
)
def test_client_config_extra_args_context_management_overrides_default_without_collision(
    requested_value: list[dict[str, object]],
) -> None:
    """Sending `context_management` in `model_settings_extra_args` replaces the default once."""
    agent = Agent(name="Assistant", instructions="You are helpful.")
    agency = Agency(agent)

    apply_openai_client_config(
        agency,
        ClientConfig(model_settings_extra_args={"context_management": requested_value}),
    )

    assert agent.model_settings.context_management == requested_value
    assert agent.model_settings.extra_args is None

    kwargs = _build_responses_kwargs(agent)
    assert kwargs["context_management"] == requested_value


def test_client_config_extra_args_context_management_none_clears_default_without_collision() -> None:
    """Sending `context_management: None` in `model_settings_extra_args` clears the default."""
    agent = Agent(name="Assistant", instructions="You are helpful.")
    agency = Agency(agent)

    apply_openai_client_config(
        agency,
        ClientConfig(model_settings_extra_args={"context_management": None}),
    )

    assert agent.model_settings.context_management is None
    assert agent.model_settings.extra_args is None

    kwargs = _build_responses_kwargs(agent)
    assert not isinstance(kwargs["context_management"], list)
