"""Garmin Connect race events, calendar notes, courses, PacePro pace bands, and Jet Lag trips."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ...config import Settings
from ...db import StateStore
from ...garmin.client import GarminApiError, GarminGateway, GarminNotFoundError
from .. import WriteBlockedError

_COURSE_EXTENSIONS = {".fit", ".gpx", ".tcx"}
_MAX_COURSE_BYTES = 25 * 1024 * 1024  # 25 MB safety guard


class JetLagFlightSpec(BaseModel):
    """Single flight leg for Garmin Jet Lag Adviser."""

    origin_location: str = Field(min_length=1, max_length=120)
    origin_timezone: str = Field(
        pattern=r"^[+-](?:0\d|1[0-4]):[0-5]\d$",
        description="UTC offset at origin on departure date, e.g. '+13:00' or '-07:00'.",
    )
    origin_timestamp: str = Field(
        pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$",
        description="Local departure time without offset, e.g. '2027-01-31T17:05:00.00'.",
    )
    destination_location: str = Field(min_length=1, max_length=120)
    destination_timezone: str = Field(
        pattern=r"^[+-](?:0\d|1[0-4]):[0-5]\d$",
        description="UTC offset at destination on arrival date, e.g. '-07:00'.",
    )
    destination_timestamp: str = Field(
        pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$",
        description="Local arrival time without offset, e.g. '2027-01-31T15:30:00.00'.",
    )

    @field_validator("origin_location", "destination_location")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Location must not be empty.")
        return cleaned

    def to_garmin(self) -> dict[str, str]:
        return {
            "originLocation": self.origin_location,
            "originTimezone": self.origin_timezone,
            "originTimestamp": self.origin_timestamp,
            "destinationLocation": self.destination_location,
            "destinationTimezone": self.destination_timezone,
            "destinationTimestamp": self.destination_timestamp,
        }


def _validate_iso_date(value: str, label: str = "date") -> str:
    cleaned = value.strip()
    try:
        return date.fromisoformat(cleaned).isoformat()
    except ValueError as exc:
        raise ValueError(f"{label} must be YYYY-MM-DD, got {value!r}.") from exc


def _as_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int | float):
        return float(val)
    return None


def _normalize_event(raw: dict[str, Any]) -> dict[str, Any]:
    completion = raw.get("completionTarget")
    comp_dict = completion if isinstance(completion, dict) else {}
    goal = raw.get("eventTime")
    goal_dict = goal if isinstance(goal, dict) else {}
    return {
        "event_id": raw.get("id") or raw.get("eventId"),
        "name": raw.get("eventName") or raw.get("name") or raw.get("title"),
        "date": str(raw.get("date") or raw.get("eventDate") or "")[:10] or None,
        "sport": raw.get("eventType") or raw.get("sportTypeKey"),
        "location": raw.get("location"),
        "is_primary": bool(raw.get("primaryEvent") or raw.get("isPrimary") or raw.get("eventPriority") == 1),
        "distance_m": _as_float(comp_dict.get("value") if comp_dict.get("unit") == "meter" else raw.get("distance")),
        "completion_target": comp_dict or None,
        "goal_time": goal_dict or raw.get("goalTime"),
        "course_id": raw.get("courseId"),
        "note": raw.get("note") or raw.get("description"),
    }


def _normalize_course(raw: dict[str, Any]) -> dict[str, Any]:
    dist_m = _as_float(raw.get("distanceInMeters") or raw.get("distance"))
    elev_gain = _as_float(raw.get("elevationGainInMeters") or raw.get("elevationGain"))
    elev_loss = _as_float(raw.get("elevationLossInMeters") or raw.get("elevationLoss"))
    return {
        "course_id": raw.get("courseId") or raw.get("id"),
        "name": raw.get("courseName") or raw.get("name"),
        "sport": (
            (raw.get("activityType") or {}).get("typeKey")
            if isinstance(raw.get("activityType"), dict)
            else raw.get("activityType")
        ),
        "distance_km": round(dist_m / 1000.0, 2) if dist_m is not None else None,
        "elevation_gain_m": round(elev_gain, 1) if elev_gain is not None else None,
        "elevation_loss_m": round(elev_loss, 1) if elev_loss is not None else None,
        "created_date": raw.get("createDate"),
        "updated_date": raw.get("updateDate"),
        "favorite": bool(raw.get("favorite")),
    }


class EventsService:
    """Manages Garmin Connect race events, calendar notes, courses, PacePro bands, and Jet Lag trips."""

    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        gateway: GarminGateway,
    ) -> None:
        self._settings = settings
        self._store = store
        self._gateway = gateway

    async def list_race_events(
        self,
        *,
        days_forward: int = 180,
        limit: int = 20,
    ) -> dict[str, Any]:
        primary_raw: dict[str, Any] | None = None
        try:
            primary_raw = await self._gateway.get_primary_event()
        except (GarminNotFoundError, GarminApiError):
            primary_raw = None

        upcoming_raw = await self._gateway.get_upcoming_events(
            days_forward=max(1, min(days_forward, 730)),
            limit=max(1, min(limit, 50)),
        )
        upcoming = [_normalize_event(e) for e in upcoming_raw if isinstance(e, dict)]
        upcoming.sort(key=lambda e: str(e.get("date") or "9999-12-31"))

        return {
            "primary_event": _normalize_event(primary_raw) if isinstance(primary_raw, dict) else None,
            "days_forward": days_forward,
            "count": len(upcoming),
            "upcoming_events": upcoming,
        }

    async def create_race_event(
        self,
        *,
        name: str,
        event_date: str,
        sport: str = "running",
        distance_m: float | None = None,
        goal_time_seconds: int | None = None,
        location: str | None = None,
        is_primary: bool = False,
        course_id: int | None = None,
        note: str | None = None,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Event name must not be empty.")
        iso_date = _validate_iso_date(event_date, "date")

        payload: dict[str, Any] = {
            "eventName": cleaned_name,
            "date": iso_date,
            "eventType": sport.strip().lower(),
            "race": True,
            "primaryEvent": is_primary,
        }
        if location and location.strip():
            payload["location"] = location.strip()
        if distance_m is not None:
            payload["completionTarget"] = {"value": round(distance_m, 1), "unit": "meter"}
        if goal_time_seconds is not None:
            payload["goalTime"] = goal_time_seconds
        if course_id is not None:
            payload["courseId"] = course_id
        if note and note.strip():
            payload["note"] = note.strip()

        if not confirm:
            return {
                "dry_run": True,
                "would_create": payload,
                "next_step": (
                    f"Re-call create-race-event(name={cleaned_name!r}, date={iso_date!r}, ..., confirm=True) "
                    "after athlete approval."
                ),
            }

        created = await self._gateway.create_calendar_event(payload)
        self._store.log_audit(
            source=source,
            action="create_race_event",
            summary=f"Created race event '{cleaned_name}' on {iso_date}",
            details={"payload": payload, "response": created},
        )
        return {
            "dry_run": False,
            "created": True,
            "event": _normalize_event(created) if isinstance(created, dict) else created,
        }

    async def delete_race_event(
        self,
        event_id: int,
        *,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        if not confirm:
            return {
                "dry_run": True,
                "event_id": event_id,
                "next_step": f"Re-call delete-race-event(event_id={event_id}, confirm=True) after athlete approval.",
            }

        await self._gateway.delete_calendar_event(event_id)
        self._store.log_audit(
            source=source,
            action="delete_race_event",
            summary=f"Deleted Garmin calendar event {event_id}",
            details={"event_id": event_id},
        )
        return {
            "dry_run": False,
            "deleted": True,
            "event_id": event_id,
        }

    async def create_calendar_note(
        self,
        *,
        note_date: str,
        name: str,
        content: str = "",
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        iso_date = _validate_iso_date(note_date, "date")
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Calendar note name must not be empty.")

        if not confirm:
            return {
                "dry_run": True,
                "would_create": {"date": iso_date, "name": cleaned_name, "content": content},
                "next_step": (
                    f"Re-call create-calendar-note(date={iso_date!r}, name={cleaned_name!r}, ..., confirm=True) "
                    "after athlete approval."
                ),
            }

        created = await self._gateway.create_calendar_note(iso_date, cleaned_name, content)
        self._store.log_audit(
            source=source,
            action="create_calendar_note",
            summary=f"Added calendar note '{cleaned_name}' on {iso_date}",
            details={"date": iso_date, "name": cleaned_name, "response": created},
        )
        return {
            "dry_run": False,
            "created": True,
            "note": created,
        }

    async def delete_calendar_note(
        self,
        note_id: int,
        *,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        if not confirm:
            return {
                "dry_run": True,
                "note_id": note_id,
                "next_step": f"Re-call delete-calendar-note(note_id={note_id}, confirm=True) after athlete approval.",
            }

        await self._gateway.delete_calendar_note(note_id)
        self._store.log_audit(
            source=source,
            action="delete_calendar_note",
            summary=f"Deleted Garmin calendar note {note_id}",
            details={"note_id": note_id},
        )
        return {
            "dry_run": False,
            "deleted": True,
            "note_id": note_id,
        }

    async def list_courses_and_pacepro(self) -> dict[str, Any]:
        courses_raw = await self._gateway.list_courses()
        courses = [_normalize_course(c) for c in courses_raw if isinstance(c, dict)]

        pace_bands: list[dict[str, Any]] = []
        pace_bands_error: str | None = None
        try:
            pb_raw = await self._gateway.list_pace_bands()
            if isinstance(pb_raw, list):
                pace_bands = [p for p in pb_raw if isinstance(p, dict)]
        except GarminApiError as exc:
            pace_bands_error = str(exc)

        return {
            "course_count": len(courses),
            "courses": courses,
            "pace_band_count": len(pace_bands),
            "pace_bands": pace_bands,
            "pace_bands_error": pace_bands_error,
        }

    async def import_course(
        self,
        file_path: str,
        *,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        path = Path(file_path).expanduser()
        if path.suffix.lower() not in _COURSE_EXTENSIONS:
            raise ValueError("Course file must be a .fit, .gpx, or .tcx file.")
        if not path.is_file():
            raise FileNotFoundError(f"Course file does not exist: {path}")
        size_bytes = path.stat().st_size
        if size_bytes <= 0 or size_bytes > _MAX_COURSE_BYTES:
            raise ValueError(f"Course file size ({size_bytes} bytes) is out of allowed range (1..{_MAX_COURSE_BYTES}).")

        if not confirm:
            return {
                "dry_run": True,
                "file_path": str(path),
                "file_name": path.name,
                "size_bytes": size_bytes,
                "next_step": f"Re-call import-course(file_path={str(path)!r}, confirm=True) after athlete approval.",
            }

        imported = await self._gateway.import_course(str(path))
        self._store.log_audit(
            source=source,
            action="import_course",
            summary=f"Imported Garmin course '{path.name}'",
            details={"file_name": path.name, "size_bytes": size_bytes, "response": imported},
        )
        return {
            "dry_run": False,
            "imported": True,
            "file_name": path.name,
            "course": _normalize_course(imported) if isinstance(imported, dict) else imported,
        }

    async def list_jetlag_trips(self, *, cdate: str | None = None) -> dict[str, Any]:
        trips = await self._gateway.list_jetlag_trips()
        daily_status: dict[str, Any] | None = None
        if cdate is not None:
            iso = _validate_iso_date(cdate, "date")
            try:
                daily_status = await self._gateway.get_jetlag_status(iso)
            except (GarminNotFoundError, GarminApiError):
                daily_status = None
        return {
            "count": len(trips),
            "trips": trips,
            "daily_status": daily_status or None,
        }

    async def create_jetlag_trip(
        self,
        *,
        start_date: str,
        end_date: str,
        flights: list[JetLagFlightSpec],
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        start_iso = _validate_iso_date(start_date, "start_date")
        end_iso = _validate_iso_date(end_date, "end_date")
        if end_iso < start_iso:
            raise ValueError("end_date must be on or after start_date.")
        if not flights:
            raise ValueError("Provide at least one flight leg.")

        garmin_flights = [f.to_garmin() for f in flights]
        if not confirm:
            return {
                "dry_run": True,
                "start_date": start_iso,
                "end_date": end_iso,
                "flight_count": len(garmin_flights),
                "flights": garmin_flights,
                "next_step": "Re-call create-jetlag-trip with confirm=True after athlete approval.",
            }

        created = await self._gateway.add_jetlag_trip(start_iso, end_iso, garmin_flights)
        self._store.log_audit(
            source=source,
            action="create_jetlag_trip",
            summary=f"Created Jet Lag trip {start_iso}..{end_iso} ({len(garmin_flights)} leg(s))",
            details={"start_date": start_iso, "end_date": end_iso, "flights": garmin_flights},
        )
        return {
            "dry_run": False,
            "created": True,
            "trip": created,
        }

    async def delete_jetlag_trip(
        self,
        trip_id: int,
        *,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        if not confirm:
            return {
                "dry_run": True,
                "trip_id": trip_id,
                "next_step": f"Re-call delete-jetlag-trip(trip_id={trip_id}, confirm=True) after athlete approval.",
            }

        await self._gateway.delete_jetlag_trip(trip_id)
        self._store.log_audit(
            source=source,
            action="delete_jetlag_trip",
            summary=f"Deleted Jet Lag trip {trip_id}",
            details={"trip_id": trip_id},
        )
        return {
            "dry_run": False,
            "deleted": True,
            "trip_id": trip_id,
        }
