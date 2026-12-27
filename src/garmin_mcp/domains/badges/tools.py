"""MCP tool registrations for Garmin Connect badge challenges."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .schemas import BadgeChallengeFilter
from .service import BadgeService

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
_WRITE_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)


def register_badge_tools(server: MCPServer, service: BadgeService) -> None:
    """Register Garmin badge challenge tools on the MCP server."""

    @server.tool(
        name="list-badge-challenges",
        title="List Garmin Badge Challenges",
        description=(
            "List Garmin Connect badge challenges (available to join, currently joined with live progress, "
            "or completed). Filters out Connect+ paid-only challenges by default. Returns clean fields: "
            "uuid, name, start_date, end_date, sport, category, target_value, unit, current_progress, "
            "progress_pct, remaining_value, points, user_joined, status, and requires_connect_plus."
        ),
        annotations=_READ_ONLY,
    )
    async def list_badge_challenges(
        status: BadgeChallengeFilter = "all",
        sport: str | None = None,
        include_connect_plus: bool = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> dict[str, Any]:
        return await service.list_challenges(
            status=status,
            sport=sport,
            include_connect_plus=include_connect_plus,
            limit=limit,
        )

    @server.tool(
        name="get-badge-challenge",
        title="Get Garmin Badge Challenge Detail",
        description="Fetch full normalized details for a single Garmin Connect badge challenge by uuid.",
        annotations=_READ_ONLY,
    )
    async def get_badge_challenge(uuid: str) -> dict[str, Any]:
        return await service.get_challenge(uuid)

    @server.tool(
        name="join-badge-challenge",
        title="Join Garmin Badge Challenge(s)",
        description=(
            "Opt in to one or more Garmin Connect badge challenges by uuid. "
            "Call with confirm=False first to preview the shortlist and warnings, then re-call with confirm=True "
            "only after athlete approval. Respects GARMIN_WRITE_MODE (blocked in staged_only)."
        ),
        annotations=_WRITE_GUARDED,
    )
    async def join_badge_challenge(
        uuids: Annotated[list[str], Field(min_length=1, max_length=25)],
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.join_challenges(uuids, confirm=confirm, source="mcp")

    @server.tool(
        name="leave-badge-challenge",
        title="Leave Garmin Badge Challenge",
        description=(
            "Leave a joined Garmin Connect badge challenge by uuid. "
            "Call with confirm=False first to preview, then confirm=True after athlete approval."
        ),
        annotations=_WRITE_DESTRUCTIVE,
    )
    async def leave_badge_challenge(
        uuid: str,
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.leave_challenge(uuid, confirm=confirm, source="mcp")
