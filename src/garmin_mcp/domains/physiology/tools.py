"""MCP tool registrations for Garmin Connect running physiology and HR zones."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .service import PhysiologyService, TrainingMethod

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


def register_physiology_tools(server: MCPServer, service: PhysiologyService) -> None:
    """Register Garmin Connect physiology and HR zone tools."""

    @server.tool(
        name="get-running-physiology",
        title="Get Garmin Running Physiology & Readiness",
        description=(
            "Fetch Garmin Connect coaching physiology metrics not exposed by the Personal API: "
            "Lactate Threshold (LTHR, pace, running power), Race Predictions (5K/10K/HM/M), "
            "Training Status & 4-Week Load Focus (Low/High Aerobic & Anaerobic balance), "
            "Morning Training Readiness, Running Tolerance, Running Economy, Hill Score, "
            "Endurance Score, and Heat/Altitude Acclimation. Set include_trends=True for historical ranges."
        ),
        annotations=_READ_ONLY,
    )
    async def get_running_physiology(
        date: str | None = None,
        include_trends: bool = False,
        trend_days: Annotated[int, Field(ge=7, le=180)] = 28,
    ) -> dict[str, Any]:
        return await service.running_physiology(
            cdate=date,
            include_trends=include_trends,
            trend_days=trend_days,
        )

    @server.tool(
        name="get-heart-rate-zones",
        title="Get Garmin Heart Rate Zones",
        description=(
            "Fetch configured per-sport heart rate zones (DEFAULT, RUNNING, CYCLING, etc.) "
            "from Garmin Connect including training method, max HR, resting HR, LTHR, and Z1-Z5 bounds."
        ),
        annotations=_READ_ONLY,
    )
    async def get_heart_rate_zones() -> dict[str, Any]:
        return await service.get_heart_rate_zones()

    @server.tool(
        name="update-heart-rate-zones",
        title="Update Garmin Heart Rate Zones",
        description=(
            "Update heart rate zones for a Garmin sport (e.g. RUNNING, CYCLING, DEFAULT). "
            "Reads current zones and shows a before/after diff when confirm=False; writes to Garmin only when confirm=True "
            "after athlete approval. Respects GARMIN_WRITE_MODE (blocked in staged_only)."
        ),
        annotations=_WRITE_GUARDED,
    )
    async def update_heart_rate_zones(
        sport: str,
        training_method: TrainingMethod | None = None,
        max_hr: Annotated[int | None, Field(ge=100, le=230)] = None,
        resting_hr: Annotated[int | None, Field(ge=25, le=120)] = None,
        lactate_threshold_hr: Annotated[int | None, Field(ge=90, le=220)] = None,
        zone1_floor: Annotated[int | None, Field(ge=40, le=210)] = None,
        zone2_floor: Annotated[int | None, Field(ge=50, le=215)] = None,
        zone3_floor: Annotated[int | None, Field(ge=60, le=220)] = None,
        zone4_floor: Annotated[int | None, Field(ge=70, le=225)] = None,
        zone5_floor: Annotated[int | None, Field(ge=80, le=229)] = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        return await service.update_heart_rate_zones(
            sport=sport,
            training_method=training_method,
            max_hr=max_hr,
            resting_hr=resting_hr,
            lactate_threshold_hr=lactate_threshold_hr,
            zone1_floor=zone1_floor,
            zone2_floor=zone2_floor,
            zone3_floor=zone3_floor,
            zone4_floor=zone4_floor,
            zone5_floor=zone5_floor,
            confirm=confirm,
            source="mcp",
        )
