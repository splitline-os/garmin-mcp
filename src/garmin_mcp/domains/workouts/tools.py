"""MCP tool registrations for Garmin workouts and training plans (kebab-case matching Splitline)."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .builder import exercise_catalog_counts, search_exercises
from .schemas import PlanSpec, WorkoutSpec
from .service import WorkoutService

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
_READ_LOCAL = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_LOCAL_STAGE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_WRITE_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)


def register_workout_tools(server: MCPServer, service: WorkoutService) -> None:
    """Register workout and training-plan tools on the MCP server."""
    ex_count, cat_count = exercise_catalog_counts()

    @server.tool(
        name="get-connection-status",
        title="Garmin Connection Status",
        description=(
            "Check Garmin Connect authentication state, connected account, write mode, "
            "Garmin workout library usage (vs 500 ceiling), and locally tracked training plans."
        ),
        annotations=_READ_ONLY,
    )
    async def get_connection_status() -> dict[str, Any]:
        return await service.connection_status(live_library_count=True)

    @server.tool(
        name="list-workouts",
        title="List Garmin Workouts",
        description=(
            "List saved workout templates in Garmin Connect. Optional sport filter: "
            "running, cycling, swimming, strength."
        ),
        annotations=_READ_ONLY,
    )
    async def list_workouts(
        start: Annotated[int, Field(ge=0, le=500)] = 0,
        limit: Annotated[int, Field(ge=1, le=100)] = 30,
        sport: str | None = None,
    ) -> dict[str, Any]:
        workouts = await service.list_garmin_workouts(start=start, limit=limit, sport=sport)
        return {"count": len(workouts), "workouts": workouts}

    @server.tool(
        name="get-workout",
        title="Get Garmin Workout Detail",
        description="Fetch the full structured definition of one Garmin Connect workout by numeric workout_id.",
        annotations=_READ_ONLY,
    )
    async def get_workout(workout_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
        return await service.get_garmin_workout(workout_id)

    @server.tool(
        name="list-scheduled-workouts",
        title="List Scheduled Garmin Workouts",
        description=(
            "List workouts scheduled on the Garmin Connect calendar between start_date and end_date "
            "(YYYY-MM-DD), including adaptive Garmin Coach workouts. Call this before staging a plan to check for conflicts."
        ),
        annotations=_READ_ONLY,
    )
    async def list_scheduled_workouts(start_date: str, end_date: str) -> dict[str, Any]:
        items = await service.list_scheduled_workouts(start_date, end_date)
        return {"start_date": start_date, "end_date": end_date, "count": len(items), "scheduled": items}

    @server.tool(
        name="search-strength-exercises",
        title="Search Garmin Strength Exercises",
        description=(
            f"Search Garmin Connect's catalog of {ex_count:,} strength exercises across {cat_count} categories. "
            "Use this when building strength workouts to verify valid exercise names or category/exercise pairs."
        ),
        annotations=_READ_LOCAL,
    )
    async def search_strength_exercises(
        query: str,
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
    ) -> dict[str, Any]:
        matches = search_exercises(query, limit=limit)
        return {"query": query, "count": len(matches), "exercises": matches}

    @server.tool(
        name="get-activity-exercise-sets",
        title="Get Strength Activity Exercise Sets",
        description=(
            "Fetch the detailed exercise sets (movements, set type, reps, weight in kg, duration) "
            "recorded on the watch for a Garmin Connect strength activity_id."
        ),
        annotations=_READ_ONLY,
    )
    async def get_activity_exercise_sets(
        activity_id: Annotated[int, Field(ge=1)],
    ) -> dict[str, Any]:
        return await service.get_activity_exercise_sets(activity_id)

    @server.tool(
        name="stage-plan",
        title="Stage & Preview Training Plan",
        description=(
            "Validate, compile, and stage a new 1-workout or multi-week training plan (running, cycling, swimming, strength) "
            "locally without writing to Garmin Connect. Checks calendar conflicts, workout library limits, and returns a "
            "readable preview, diff, and review URL. Present the preview to the athlete before calling push-plan. "
            "Give each workout a stable 'key' (e.g. 'w1-tue-tempo') so later revisions update or reschedule cleanly."
        ),
        annotations=_LOCAL_STAGE,
    )
    async def stage_plan(
        name: str,
        workouts: list[WorkoutSpec],
        description: str | None = None,
        slug: str | None = None,
    ) -> dict[str, Any]:
        spec = PlanSpec(
            slug=slug,
            name=name,
            description=description,
            workouts=workouts,
        )
        return await service.stage_plan(spec, source="mcp", require_existing=False)

    @server.tool(
        name="update-staged-plan",
        title="Revise Staged or Synced Plan",
        description=(
            "Revise an existing plan by plan_id with an updated workout list and regenerate its preview and diff locally. "
            "Reuse each workout's 'key' to update in place or reschedule without creating duplicates. "
            "Does not push to Garmin Connect until push-plan(plan_id) is called."
        ),
        annotations=_LOCAL_STAGE,
    )
    async def update_staged_plan(
        plan_id: Annotated[int, Field(ge=1)],
        name: str,
        workouts: list[WorkoutSpec],
        description: str | None = None,
        slug: str | None = None,
    ) -> dict[str, Any]:
        spec = PlanSpec(
            plan_id=plan_id,
            slug=slug,
            name=name,
            description=description,
            workouts=workouts,
        )
        return await service.stage_plan(spec, source="mcp", require_existing=True)

    @server.tool(
        name="push-plan",
        title="Push Staged Plan to Garmin Connect",
        description=(
            "Sync a staged training plan to Garmin Connect: creates new templates, updates modified workouts in place, "
            "reschedules moved dates, and deletes sessions removed from the plan. "
            "Optionally set send_to_devices=True to immediately queue scheduled workouts to synced watches. "
            "Call this only after showing the stage-plan preview and diff to the athlete and receiving approval."
        ),
        annotations=_WRITE_DESTRUCTIVE,
    )
    async def push_plan(
        plan_id: Annotated[int, Field(ge=1)],
        send_to_devices: bool = False,
    ) -> dict[str, Any]:
        return await service.push_plan(plan_id, source="mcp", send_to_devices=send_to_devices)

    @server.tool(
        name="unschedule-workout",
        title="Unschedule Single Garmin Workout",
        description=(
            "Remove one scheduled workout entry from the Garmin Connect calendar using its scheduled_workout_id "
            "(does not delete the template from the library). Call with confirm=False first to preview, then confirm=True after approval."
        ),
        annotations=_WRITE_DESTRUCTIVE,
    )
    async def unschedule_workout(
        scheduled_workout_id: Annotated[int, Field(ge=1)],
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.unschedule_workout(scheduled_workout_id, confirm=confirm, source="mcp")

    @server.tool(
        name="delete-plan",
        title="Delete Managed Training Plan from Garmin",
        description=(
            "Unschedule and delete Garmin Connect workouts managed by a tracked plan_id. "
            "Call with confirm=False first to preview what will be removed and kept, then confirm=True after approval."
        ),
        annotations=_WRITE_DESTRUCTIVE,
    )
    async def delete_plan(
        plan_id: Annotated[int, Field(ge=1)],
        keep_past: bool = True,
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.delete_plan(plan_id, keep_past=keep_past, confirm=confirm, source="mcp")
