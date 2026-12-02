"""Unit tests for FastAPI per-request `context_management` overrides."""

import pytest
from agents import ModelSettings, OpenAIResponsesModel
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


@pytest.mark.parametrize(
    "target_model",
    [
        "gpt-4o",
        "gpt-5.4-mini",
        "anthropic/claude-sonnet-4",
    ],
)
def test_client_config_model_swap_refreshes_default_context_management(target_model: str) -> None:
    """Swapping a default agent to another model recomputes its compaction threshold."""
    agent = Agent(name="Assistant", instructions="You are helpful.")
    agency = Agency(agent)

    apply_openai_client_config(agency, ClientConfig(model=target_model))

    fresh_agent = Agent(name="Fresh", instructions="You are helpful.", model=target_model)
    assert agent.model_settings.context_management == fresh_agent.model_settings.context_management


def test_client_config_model_swap_from_non_openai_sets_target_compaction_default() -> None:
    """Swapping a non-OpenAI agent to an OpenAI model applies the target's compaction default."""
    agent = Agent(name="Assistant", instructions="You are helpful.", model="anthropic/claude-sonnet-4")
    agency = Agency(agent)

    apply_openai_client_config(agency, ClientConfig(model="gpt-4o"))

    fresh_agent = Agent(name="Fresh", instructions="You are helpful.", model="gpt-4o")
    assert agent.model_settings.context_management == fresh_agent.model_settings.context_management


@pytest.mark.parametrize(
    "explicit_value",
    [
        [],
        [{"type": "compaction", "compact_threshold": 50_000}],
    ],
)
def test_client_config_model_swap_preserves_explicit_context_management(
    explicit_value: list[dict[str, object]],
) -> None:
    """An explicit opt-out or custom compaction setting survives a per-request model swap."""
    agent = Agent(
        name="Assistant",
        instructions="You are helpful.",
        model_settings=ModelSettings(context_management=explicit_value),
    )
    agency = Agency(agent)

    apply_openai_client_config(agency, ClientConfig(model="gpt-4o"))

    assert agent.model_settings.context_management == explicit_value
