"""Factory for the Splitline Garmin MCP server."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from .. import __version__
from ..domains.workouts.service import WorkoutService
from ..domains.workouts.tools import register_workout_tools

_INSTRUCTIONS = """Splitline Garmin MCP manages structured Garmin Connect workouts and training plans.

- Use the companion Splitline MCP server for historical activities, health trends, HRV/sleep, HR zones, and PMC training load.
- Use this server to inspect scheduled Garmin workouts and to stage, review, push, update, and remove structured workouts (running, cycling, swimming, strength).
- Workflow for training plans:
  1. Check `list-scheduled-workouts` for conflicts (and `search-strength-exercises` for strength movements).
  2. Call `stage-plan` (or `update-staged-plan`) and show the returned schedule, targets, diff, conflicts, and warnings to the athlete.
  3. Call `push-plan(plan_id)` only after the athlete approves the preview.
- Use metric/SI units: running pace in `MM:SS` min/km, swimming pace in `MM:SS` min/100m, distance in meters, power in watts, weight in kg.
"""


def create_mcp_server(workout_service: WorkoutService) -> MCPServer:
    """Create and configure the MCPServer instance with all enabled domain tools."""
    server = MCPServer(
        name="Splitline Garmin",
        title="Splitline Garmin Connect MCP",
        version=__version__,
        instructions=_INSTRUCTIONS,
    )
    register_workout_tools(server, workout_service)
    return server
