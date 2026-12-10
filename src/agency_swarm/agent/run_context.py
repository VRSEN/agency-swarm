"""Run context helpers."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agency_swarm.agent.core import AgencyContext


def resolve_latest_shared_instructions(agency_context: "AgencyContext | None") -> str | None:
    """Return the freshest shared instructions and keep the context in sync."""
    if not agency_context:
        return None

    agency_instance = getattr(agency_context, "agency_instance", None)
    if agency_instance and hasattr(agency_instance, "shared_instructions"):
        latest = getattr(agency_instance, "shared_instructions", None)
        normalized = latest if isinstance(latest, str) else None
        normalized = normalized or None
        agency_context.shared_instructions = normalized
        return normalized

    existing = agency_context.shared_instructions
    if isinstance(existing, str):
        normalized = existing or None
        agency_context.shared_instructions = normalized
        return normalized

    agency_context.shared_instructions = None
    return None
