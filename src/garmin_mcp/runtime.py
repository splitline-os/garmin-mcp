"""Application dependency container shared across Web UI, HTTP MCP, Stdio MCP, and CLI."""

from __future__ import annotations

from dataclasses import dataclass

from mcp.server.mcpserver import MCPServer

from .auth.manager import GarminAuthManager
from .config import Settings
from .db import StateStore
from .domains.badges.service import BadgeService
from .domains.events.service import EventsService
from .domains.gear.service import GearService
from .domains.physiology.service import PhysiologyService
from .domains.workouts.service import WorkoutService
from .garmin.client import GarminGateway, LiveGarminGateway
from .mcp.server import create_mcp_server


@dataclass(slots=True)
class AppContainer:
    """Wired runtime services."""

    settings: Settings
    store: StateStore
    auth: GarminAuthManager
    gateway: GarminGateway
    workouts: WorkoutService
    badges: BadgeService
    physiology: PhysiologyService
    gear: GearService
    events: EventsService
    mcp_server: MCPServer


def build_container(
    *,
    settings: Settings | None = None,
    gateway: GarminGateway | None = None,
) -> AppContainer:
    """Construct all wired services (accepting an optional fake gateway for tests)."""
    resolved_settings = settings or Settings.from_env()
    store = StateStore(resolved_settings)
    auth = GarminAuthManager(resolved_settings, store)
    resolved_gateway: GarminGateway = gateway or LiveGarminGateway(auth, resolved_settings)
    workouts = WorkoutService(resolved_settings, store, resolved_gateway)
    badges = BadgeService(resolved_settings, store, resolved_gateway)
    physiology = PhysiologyService(resolved_settings, store, resolved_gateway)
    gear = GearService(resolved_settings, store, resolved_gateway)
    events = EventsService(resolved_settings, store, resolved_gateway)
    mcp_server = create_mcp_server(
        workouts,
        badges=badges,
        physiology=physiology,
        gear=gear,
        events=events,
    )
    return AppContainer(
        settings=resolved_settings,
        store=store,
        auth=auth,
        gateway=resolved_gateway,
        workouts=workouts,
        badges=badges,
        physiology=physiology,
        gear=gear,
        events=events,
        mcp_server=mcp_server,
    )
