from agency_swarm import Agent
from tests.conftest import LIVE_TEST_MODEL

report_generator = Agent(
    name="ReportGenerator",
    description=(
        "Professional report formatting specialist responsible for creating executive-ready "
        "investment reports with proper structure and clear presentation."
    ),
    instructions="./instructions.md",
    tools_folder="./tools",
    model=LIVE_TEST_MODEL,
)
