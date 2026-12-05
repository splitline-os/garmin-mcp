"""In-memory fake Garmin Connect gateway for deterministic, credential-free tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from garmin_mcp.auth.manager import AuthStatus
from garmin_mcp.garmin.client import GarminApiError, GarminNotFoundError


@dataclass
class FakeGarminGateway:
    """In-memory implementation of GarminGateway with optional fault injection."""

    authenticated: bool = True
    display_name: str = "test-athlete"
    full_name: str = "Test Athlete"
    profile_id: int = 424242
    is_cn: bool = False
    today_iso: str = field(default_factory=lambda: date.today().isoformat())
    base_library_count: int = 0
    workouts: dict[int, dict[str, Any]] = field(default_factory=dict)
    schedules: dict[int, dict[str, Any]] = field(default_factory=dict)
    _next_workout_id: int = 1000
    _next_schedule_id: int = 5000
    calls: list[tuple[str, Any]] = field(default_factory=list)
    fail_next_schedule: Exception | None = None
    fail_next_delete: Exception | None = None
    fail_next_upload: Exception | None = None

    def auth_status(self) -> AuthStatus:
        region = "cn" if self.is_cn else "com"
        return AuthStatus(
            authenticated=self.authenticated,
            has_token_file=self.authenticated,
            display_name=self.display_name if self.authenticated else None,
            full_name=self.full_name if self.authenticated else None,
            profile_id=self.profile_id if self.authenticated else None,
            owner_key=f"{region}:{self.profile_id}" if self.authenticated else None,
            is_cn=self.is_cn,
            last_verified_at="2026-12-06T00:00:00+00:00" if self.authenticated else None,
        )

    async def today_date(self) -> str:
        return self.today_iso

    async def list_workouts(
        self,
        *,
        start: int = 0,
        limit: int = 50,
        sport: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_workouts", {"start": start, "limit": limit, "sport": sport}))
        items = list(self.workouts.values())
        if sport:
            wanted = "strength_training" if sport == "strength" else sport
            items = [
                w for w in items if (w.get("sportType") or {}).get("sportTypeKey") == wanted
            ]
        return items[start : start + limit]

    async def get_workout(self, workout_id: int) -> dict[str, Any]:
        self.calls.append(("get_workout", workout_id))
        if workout_id not in self.workouts:
            raise GarminNotFoundError(f"Workout {workout_id} not found")
        return dict(self.workouts[workout_id])

    async def get_workout_count(self) -> dict[str, Any]:
        self.calls.append(("get_workout_count", None))
        return {"totalCount": self.base_library_count + len(self.workouts)}

    async def list_scheduled_workouts(self, start_date: str, end_date: str) -> list[dict[str, Any]]:
        self.calls.append(("list_scheduled_workouts", (start_date, end_date)))
        return [
            dict(item)
            for item in self.schedules.values()
            if start_date <= str(item.get("calendarDate", "")) <= end_date
        ]

    async def upload_workout(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.fail_next_upload is not None:
            exc = self.fail_next_upload
            self.fail_next_upload = None
            raise exc
        self._next_workout_id += 1
        wid = self._next_workout_id
        stored = dict(payload) | {"workoutId": wid}
        self.workouts[wid] = stored
        self.calls.append(("upload_workout", wid))
        return stored

    async def update_workout(self, workout_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        if workout_id not in self.workouts:
            raise GarminNotFoundError(f"Workout {workout_id} not found")
        stored = dict(payload) | {"workoutId": workout_id}
        self.workouts[workout_id] = stored
        for sched in self.schedules.values():
            if (sched.get("workout") or {}).get("workoutId") == workout_id:
                sched["workout"] = stored
        self.calls.append(("update_workout", workout_id))
        return stored

    async def schedule_workout(self, workout_id: int, date_str: str) -> dict[str, Any]:
        if self.fail_next_schedule is not None:
            exc = self.fail_next_schedule
            self.fail_next_schedule = None
            raise exc
        self._next_schedule_id += 1
        sid = self._next_schedule_id
        entry = {
            "workoutScheduleId": sid,
            "calendarDate": date_str,
            "workout": dict(self.workouts.get(workout_id, {"workoutId": workout_id})),
        }
        self.schedules[sid] = entry
        self.calls.append(("schedule_workout", (workout_id, date_str)))
        return entry

    async def reschedule_workout(self, scheduled_workout_id: int, date_str: str) -> dict[str, Any]:
        if scheduled_workout_id not in self.schedules:
            raise GarminNotFoundError(f"Schedule {scheduled_workout_id} not found")
        self.schedules[scheduled_workout_id]["calendarDate"] = date_str
        self.calls.append(("reschedule_workout", (scheduled_workout_id, date_str)))
        return dict(self.schedules[scheduled_workout_id])

    async def unschedule_workout(self, scheduled_workout_id: int) -> None:
        self.schedules.pop(scheduled_workout_id, None)
        self.calls.append(("unschedule_workout", scheduled_workout_id))

    async def delete_workout(self, workout_id: int) -> None:
        if self.fail_next_delete is not None:
            exc = self.fail_next_delete
            self.fail_next_delete = None
            raise exc
        if workout_id not in self.workouts:
            raise GarminNotFoundError(f"Workout {workout_id} not found")
        self.workouts.pop(workout_id, None)
        to_drop = [
            sid
            for sid, item in self.schedules.items()
            if (item.get("workout") or {}).get("workoutId") == workout_id
        ]
        for sid in to_drop:
            self.schedules.pop(sid, None)
        self.calls.append(("delete_workout", workout_id))


def make_api_error(msg: str = "Upstream Garmin error") -> GarminApiError:
    return GarminApiError(msg)
