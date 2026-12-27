"""MCP tool registrations for race events, calendar notes, courses, PacePro, and Jet Lag."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .service import EventsService, JetLagFlightSpec

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
_WRITE_GUARDED = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)
_WRITE_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)


def register_event_tools(server: MCPServer, service: EventsService) -> None:
    """Register Garmin Connect events, notes, courses, PacePro, and Jet Lag tools."""

    @server.tool(
        name="list-race-events",
        title="List Garmin Race & Calendar Events",
        description=(
            "Fetch the athlete's primary focus race event and upcoming calendar race/goal events from Garmin Connect."
        ),
        annotations=_READ_ONLY,
    )
    async def list_race_events(
        days_forward: Annotated[int, Field(ge=1, le=730)] = 180,
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
    ) -> dict[str, Any]:
        return await service.list_race_events(days_forward=days_forward, limit=limit)

    @server.tool(
        name="create-race-event",
        title="Create Garmin Race Event",
        description=(
            "Add a target race/goal event to Garmin Connect (drives watch Race Widget and countdown). "
            "Call with confirm=False first to preview, then confirm=True after athlete approval."
        ),
        annotations=_WRITE_GUARDED,
    )
    async def create_race_event(
        name: str,
        date: str,
        sport: str = "running",
        distance_m: Annotated[float | None, Field(gt=0)] = None,
        goal_time_seconds: Annotated[int | None, Field(ge=1)] = None,
        location: str | None = None,
        is_primary: bool = False,
        course_id: Annotated[int | None, Field(ge=1)] = None,
        note: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.create_race_event(
            name=name,
            event_date=date,
            sport=sport,
            distance_m=distance_m,
            goal_time_seconds=goal_time_seconds,
            location=location,
            is_primary=is_primary,
            course_id=course_id,
            note=note,
            confirm=confirm,
            source="mcp",
        )

    @server.tool(
        name="delete-race-event",
        title="Delete Garmin Race Event",
        description=(
            "Delete a Garmin Connect calendar race event by event_id. "
            "Call with confirm=False first to preview, then confirm=True after athlete approval."
        ),
        annotations=_WRITE_DESTRUCTIVE,
    )
    async def delete_race_event(
        event_id: Annotated[int, Field(ge=1)],
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.delete_race_event(event_id, confirm=confirm, source="mcp")

    @server.tool(
        name="create-calendar-note",
        title="Create Garmin Calendar Note",
        description=(
            "Add a note to a Garmin Connect calendar day (e.g. rest day, travel, fueling cue, illness). "
            "Call with confirm=False first to preview, then confirm=True after athlete approval."
        ),
        annotations=_WRITE_GUARDED,
    )
    async def create_calendar_note(
        date: str,
        name: str,
        content: str = "",
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.create_calendar_note(
            note_date=date,
            name=name,
            content=content,
            confirm=confirm,
            source="mcp",
        )

    @server.tool(
        name="delete-calendar-note",
        title="Delete Garmin Calendar Note",
        description=(
            "Delete a Garmin Connect calendar note by note_id. "
            "Call with confirm=False first to preview, then confirm=True after athlete approval."
        ),
        annotations=_WRITE_DESTRUCTIVE,
    )
    async def delete_calendar_note(
        note_id: Annotated[int, Field(ge=1)],
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.delete_calendar_note(note_id, confirm=confirm, source="mcp")

    @server.tool(
        name="list-courses-and-pacepro",
        title="List Garmin Courses & PacePro Bands",
        description=(
            "List saved Garmin Connect courses (with distance and elevation) alongside configured PacePro pace bands."
        ),
        annotations=_READ_ONLY,
    )
    async def list_courses_and_pacepro() -> dict[str, Any]:
        return await service.list_courses_and_pacepro()

    @server.tool(
        name="import-course",
        title="Import Course File to Garmin Connect",
        description=(
            "Import a local .fit, .gpx, or .tcx course file to Garmin Connect. "
            "Call with confirm=False first to validate and preview, then confirm=True after athlete approval."
        ),
        annotations=_WRITE_GUARDED,
    )
    async def import_course(
        file_path: str,
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.import_course(file_path, confirm=confirm, source="mcp")

    @server.tool(
        name="list-jetlag-trips",
        title="List Garmin Jet Lag Adviser Trips",
        description=(
            "List Garmin Jet Lag Adviser trips and optionally daily guidance status for a date (YYYY-MM-DD)."
        ),
        annotations=_READ_ONLY,
    )
    async def list_jetlag_trips(date: str | None = None) -> dict[str, Any]:
        return await service.list_jetlag_trips(cdate=date)

    @server.tool(
        name="create-jetlag-trip",
        title="Create Garmin Jet Lag Adviser Trip",
        description=(
            "Create a Jet Lag Adviser trip with flight legs (each with origin/destination location, UTC offset, "
            "and local timestamp). Call with confirm=False first to preview, then confirm=True after approval."
        ),
        annotations=_WRITE_GUARDED,
    )
    async def create_jetlag_trip(
        start_date: str,
        end_date: str,
        flights: Annotated[list[JetLagFlightSpec], Field(min_length=1, max_length=12)],
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.create_jetlag_trip(
            start_date=start_date,
            end_date=end_date,
            flights=flights,
            confirm=confirm,
            source="mcp",
        )

    @server.tool(
        name="delete-jetlag-trip",
        title="Delete Garmin Jet Lag Adviser Trip",
        description=(
            "Delete a Garmin Jet Lag Adviser trip by trip_id. "
            "Call with confirm=False first to preview, then confirm=True after athlete approval."
        ),
        annotations=_WRITE_DESTRUCTIVE,
    )
    async def delete_jetlag_trip(
        trip_id: Annotated[int, Field(ge=1)],
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.delete_jetlag_trip(trip_id, confirm=confirm, source="mcp")
