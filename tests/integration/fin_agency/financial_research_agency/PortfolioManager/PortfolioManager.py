from agency_swarm import Agent
from tests.conftest import LIVE_TEST_MODEL

portfolio_manager = Agent(
    name="PortfolioManager",
    description=(
        "Lead orchestrator responsible for coordinating the entire investment research process, "
        "from initial data gathering to final report delivery."
    ),
    instructions="./instructions.md",
    tools_folder="./tools",
    model=LIVE_TEST_MODEL,
)
