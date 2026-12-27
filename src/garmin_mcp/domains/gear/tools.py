"""MCP tool registrations for Garmin Connect gear and shoe mileage tracking."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .service import GearLinkAction, GearService

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
_WRITE_GUARDED = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


def register_gear_tools(server: MCPServer, service: GearService) -> None:
    """Register Garmin gear/shoe inventory and activity-linking tools."""

    @server.tool(
        name="list-gear",
        title="List Garmin Gear & Shoe Mileage",
        description=(
            "List Garmin Connect gear (running shoes, bikes, etc.) with exact accumulated distance (km), "
            "max distance, wear percentage, activity count, status, and default activity types."
        ),
        annotations=_READ_ONLY,
    )
    async def list_gear(
        include_retired: bool = False,
        gear_type: str | None = None,
        include_stats: bool = True,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> dict[str, Any]:
        return await service.list_gear(
            include_retired=include_retired,
            gear_type=gear_type,
            include_stats=include_stats,
            limit=limit,
        )

    @server.tool(
        name="get-activity-gear",
        title="Get Gear Linked to Garmin Activity",
        description="List gear (e.g. which running shoe or bike) linked to a Garmin Connect activity_id.",
        annotations=_READ_ONLY,
    )
    async def get_activity_gear(
        activity_id: Annotated[int, Field(ge=1)],
    ) -> dict[str, Any]:
        return await service.get_activity_gear(activity_id)

    @server.tool(
        name="assign-activity-gear",
        title="Link or Unlink Gear on Garmin Activity",
        description=(
            "Link ('link') or unlink ('unlink') a gear item (by gear_uuid from list-gear) on a Garmin Connect activity. "
            "Call with confirm=False first to preview current gear, then confirm=True after athlete approval. "
            "Respects GARMIN_WRITE_MODE (blocked in staged_only)."
        ),
        annotations=_WRITE_GUARDED,
    )
    async def assign_activity_gear(
        activity_id: Annotated[int, Field(ge=1)],
        gear_uuid: str,
        action: GearLinkAction = "link",
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.assign_activity_gear(
            activity_id=activity_id,
            gear_uuid=gear_uuid,
            action=action,
            confirm=confirm,
            source="mcp",
        )
