"""Garmin Connect gear/shoe inventory, mileage stats, and guarded activity assignment."""

from __future__ import annotations

from typing import Any, Literal

from ...config import Settings
from ...db import StateStore
from ...garmin.client import GarminApiError, GarminGateway
from .. import WriteBlockedError

GearLinkAction = Literal["link", "unlink"]


def _as_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int | float):
        return float(val)
    return None


def _as_int(val: Any) -> int | None:
    num = _as_float(val)
    return round(num) if num is not None else None


def _normalize_gear_item(
    raw: dict[str, Any],
    stats: dict[str, Any] | None = None,
    defaults: list[str] | None = None,
) -> dict[str, Any]:
    uuid = str(raw.get("uuid") or raw.get("gearPk") or "").strip()
    display_name = str(
        raw.get("displayName")
        or raw.get("customMakeModel")
        or " ".join(p for p in (raw.get("gearMakeName"), raw.get("gearModelName")) if p)
        or "Unnamed Gear"
    ).strip()

    max_meters = _as_float(raw.get("maximumMeters") or raw.get("maxMeters"))
    total_meters = _as_float(
        (stats or {}).get("totalDistance")
        if stats is not None
        else raw.get("totalDistance")
    )
    if total_meters is None:
        total_meters = _as_float(raw.get("totalDistance"))

    total_km = round(total_meters / 1000.0, 2) if total_meters is not None else None
    max_km = round(max_meters / 1000.0, 1) if (max_meters is not None and max_meters > 0) else None
    wear_pct = (
        round((total_km / max_km) * 100.0, 1)
        if (total_km is not None and max_km is not None and max_km > 0)
        else None
    )

    total_activities = _as_int(
        (stats or {}).get("totalActivities")
        if stats is not None
        else raw.get("totalActivities")
    )
    if total_activities is None:
        total_activities = _as_int(raw.get("totalActivities"))

    assoc = raw.get("associatedActivityTypes")
    activity_types = (
        [str(a) for a in assoc if a]
        if isinstance(assoc, list)
        else (defaults or [])
    )

    return {
        "uuid": uuid,
        "name": display_name,
        "make": raw.get("gearMakeName"),
        "model": raw.get("gearModelName"),
        "gear_type": raw.get("gearTypeName") or raw.get("gearType"),
        "status": str(raw.get("gearStatusName") or raw.get("status") or "active").lower(),
        "date_begin": str(raw.get("dateBegin"))[:10] if raw.get("dateBegin") else None,
        "date_end": str(raw.get("dateEnd"))[:10] if raw.get("dateEnd") else None,
        "total_distance_km": total_km,
        "max_distance_km": max_km,
        "wear_pct": wear_pct,
        "total_activities": total_activities,
        "default_activity_types": activity_types,
        "notes": raw.get("notes"),
    }


class GearService:
    """Manages shoe/bike mileage reads and guarded activity gear assignment."""

    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        gateway: GarminGateway,
    ) -> None:
        self._settings = settings
        self._store = store
        self._gateway = gateway

    async def list_gear(
        self,
        *,
        include_retired: bool = False,
        gear_type: str | None = None,
        include_stats: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]:
        statuses = ["ACTIVE", "RETIRED"] if include_retired else ["ACTIVE"]
        raw_items = await self._gateway.list_gear(
            start=0,
            limit=max(1, min(limit, 100)),
            statuses=statuses,
            gear_type=gear_type,
        )

        defaults_by_uuid: dict[str, list[str]] = {}
        profile_id = self._gateway.auth_status().profile_id
        if profile_id is not None:
            try:
                raw_defaults = await self._gateway.get_gear_defaults(str(profile_id))
                if isinstance(raw_defaults, list):
                    for entry in raw_defaults:
                        if not isinstance(entry, dict):
                            continue
                        guuid = str(entry.get("uuid") or "").strip()
                        atype = entry.get("activityTypePk") or entry.get("activityTypeKey")
                        if guuid and atype is not None:
                            defaults_by_uuid.setdefault(guuid, []).append(str(atype))
            except GarminApiError:
                pass

        items: list[dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            uuid = str(raw.get("uuid") or "").strip()
            stats: dict[str, Any] | None = None
            if include_stats and uuid:
                try:
                    stats = await self._gateway.get_gear_stats(uuid)
                except GarminApiError:
                    stats = None
            items.append(
                _normalize_gear_item(raw, stats=stats, defaults=defaults_by_uuid.get(uuid))
            )

        items.sort(
            key=lambda g: (
                0 if g["status"] == "active" else 1,
                -(g["total_distance_km"] or 0.0),
                str(g["name"]),
            )
        )
        return {
            "include_retired": include_retired,
            "gear_type_filter": gear_type,
            "count": len(items),
            "gear": items,
        }

    async def get_activity_gear(self, activity_id: int) -> dict[str, Any]:
        raw_items = await self._gateway.get_activity_gear(activity_id)
        items = [_normalize_gear_item(item) for item in raw_items if isinstance(item, dict)]
        return {
            "activity_id": activity_id,
            "count": len(items),
            "gear": items,
        }

    async def assign_activity_gear(
        self,
        *,
        activity_id: int,
        gear_uuid: str,
        action: GearLinkAction = "link",
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        cleaned_uuid = gear_uuid.strip()
        if not cleaned_uuid:
            raise ValueError("gear_uuid must not be empty.")

        current_gear = await self.get_activity_gear(activity_id)
        if not confirm:
            return {
                "dry_run": True,
                "action": action,
                "activity_id": activity_id,
                "gear_uuid": cleaned_uuid,
                "current_activity_gear": current_gear["gear"],
                "next_step": (
                    f"Re-call assign-activity-gear(activity_id={activity_id}, gear_uuid={cleaned_uuid!r}, "
                    f"action={action!r}, confirm=True) after athlete approval."
                ),
            }

        if action == "link":
            result = await self._gateway.add_gear_to_activity(cleaned_uuid, activity_id)
        else:
            result = await self._gateway.remove_gear_from_activity(cleaned_uuid, activity_id)

        self._store.log_audit(
            source=source,
            action=f"{action}_activity_gear",
            summary=f"{action.title()}ed gear {cleaned_uuid} on activity {activity_id}",
            details={"activity_id": activity_id, "gear_uuid": cleaned_uuid, "action": action},
        )
        return {
            "dry_run": False,
            "action": action,
            "activity_id": activity_id,
            "gear_uuid": cleaned_uuid,
            "garmin_response": result,
        }
