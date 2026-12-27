"""Factory for the Splitline Garmin MCP server."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from .. import __version__
from ..domains.badges.service import BadgeService
from ..domains.badges.tools import register_badge_tools
from ..domains.events.service import EventsService
from ..domains.events.tools import register_event_tools
from ..domains.gear.service import GearService
from ..domains.gear.tools import register_gear_tools
from ..domains.physiology.service import PhysiologyService
from ..domains.physiology.tools import register_physiology_tools
from ..domains.workouts.service import WorkoutService
from ..domains.workouts.tools import register_workout_tools

_INSTRUCTIONS = """Splitline Garmin MCP manages Garmin Connect structured workouts, training plans, badge challenges, coaching physiology, gear mileage, and race/calendar operations.

- Use the companion Splitline MCP server for historical activities, health trends, HRV/sleep, matched routes, segments, and PMC training load.
- Use this server for Garmin Connect workouts & plans, strength activity exercise sets, badge challenges, Garmin-only physiology (lactate threshold, race predictions, 4-week load focus, morning readiness, running tolerance, hill/endurance score, heat/altitude acclimation), HR zones, shoe/gear mileage, race events, calendar notes, courses/PacePro, and Jet Lag Adviser trips.
- Workflow for training plans:
  1. Check `list-scheduled-workouts` for conflicts (and `search-strength-exercises` for strength movements).
  2. Call `stage-plan` (or `update-staged-plan`) and show the returned schedule, targets, diff, conflicts, and warnings to the athlete.
  3. Call `push-plan(plan_id)` only after the athlete approves the preview.
- Workflow for all other write tools (joining/leaving badge challenges, assigning gear, updating HR zones, creating/deleting race events, calendar notes, courses, or Jet Lag trips):
  1. Always call with `confirm=False` first and present the dry-run preview and warnings to the athlete.
  2. Re-call with `confirm=True` only after explicit approval. All writes respect `GARMIN_WRITE_MODE` (blocked in `staged_only`).
- Use metric/SI units: running pace in `MM:SS` min/km, swimming pace in `MM:SS` min/100m, distance in meters, power in watts, weight in kg.
"""


def create_mcp_server(
    workout_service: WorkoutService,
    *,
    badges: BadgeService | None = None,
    physiology: PhysiologyService | None = None,
    gear: GearService | None = None,
    events: EventsService | None = None,
) -> MCPServer:
    """Create and configure the MCPServer instance with all enabled domain tools."""
    server = MCPServer(
        name="Splitline Garmin",
        title="Splitline Garmin Connect MCP",
        version=__version__,
        instructions=_INSTRUCTIONS,
    )
    register_workout_tools(server, workout_service)
    if badges is not None:
        register_badge_tools(server, badges)
    if physiology is not None:
        register_physiology_tools(server, physiology)
    if gear is not None:
        register_gear_tools(server, gear)
    if events is not None:
        register_event_tools(server, events)
    return server
