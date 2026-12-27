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
    exercise_sets: dict[int, dict[str, Any]] = field(default_factory=dict)

    # Badges
    available_challenges: list[dict[str, Any]] = field(default_factory=list)
    joined_challenges: list[dict[str, Any]] = field(default_factory=list)
    completed_challenges: list[dict[str, Any]] = field(default_factory=list)

    # Physiology & HR zones
    lactate_threshold: dict[str, Any] = field(default_factory=dict)
    race_predictions: Any = field(default_factory=dict)
    training_status: dict[str, Any] = field(default_factory=dict)
    load_balance: dict[str, Any] = field(default_factory=dict)
    morning_readiness: dict[str, Any] | None = None
    running_tolerance: list[dict[str, Any]] = field(default_factory=list)
    running_economy: dict[str, Any] = field(default_factory=dict)
    hill_score: dict[str, Any] = field(default_factory=dict)
    endurance_score: dict[str, Any] = field(default_factory=dict)
    heat_altitude_acclimation: dict[str, Any] = field(default_factory=dict)
    hr_zones: list[dict[str, Any]] = field(default_factory=list)

    # Gear
    gear_items: list[dict[str, Any]] = field(default_factory=list)
    gear_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    gear_defaults: list[dict[str, Any]] = field(default_factory=list)
    activity_gear: dict[int, list[dict[str, Any]]] = field(default_factory=dict)

    # Events, courses, PacePro, notes, Jet Lag
    primary_event: dict[str, Any] | None = None
    upcoming_events: list[dict[str, Any]] = field(default_factory=list)
    calendar_notes: dict[int, dict[str, Any]] = field(default_factory=dict)
    courses: list[dict[str, Any]] = field(default_factory=list)
    pace_bands: list[dict[str, Any]] = field(default_factory=list)
    jetlag_trips: list[dict[str, Any]] = field(default_factory=list)
    jetlag_status: dict[str, Any] = field(default_factory=dict)

    _next_workout_id: int = 1000
    _next_schedule_id: int = 5000
    _next_event_id: int = 7000
    _next_note_id: int = 8000
    _next_trip_id: int = 9000
    calls: list[tuple[str, Any]] = field(default_factory=list)
    fail_next_schedule: Exception | None = None
    fail_next_delete: Exception | None = None
    fail_next_upload: Exception | None = None
    fail_sections: set[str] = field(default_factory=set)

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

    # ── Workouts ─────────────────────────────────────────────────────────────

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

    async def send_scheduled_workouts_to_devices(self) -> Any:
        self.calls.append(("send_scheduled_workouts_to_devices", None))
        return None

    async def get_activity_exercise_sets(self, activity_id: int) -> dict[str, Any]:
        self.calls.append(("get_activity_exercise_sets", activity_id))
        return dict(self.exercise_sets.get(activity_id, {"activityId": activity_id, "exerciseSets": []}))

    # ── Badges ───────────────────────────────────────────────────────────────

    async def list_available_badge_challenges(self, *, start: int = 1, limit: int = 50) -> Any:
        self.calls.append(("list_available_badge_challenges", (start, limit)))
        return {"badgeChallengeList": list(self.available_challenges[:limit])}

    async def list_non_completed_badge_challenges(self, *, start: int = 1, limit: int = 50) -> Any:
        self.calls.append(("list_non_completed_badge_challenges", (start, limit)))
        return {"badgeChallengeList": list(self.joined_challenges[:limit])}

    async def list_completed_badge_challenges(self, *, start: int = 1, limit: int = 50) -> Any:
        self.calls.append(("list_completed_badge_challenges", (start, limit)))
        return {"badgeChallengeList": list(self.completed_challenges[:limit])}

    async def get_badge_challenge(self, challenge_uuid: str) -> dict[str, Any]:
        self.calls.append(("get_badge_challenge", challenge_uuid))
        for pool in (self.joined_challenges, self.available_challenges, self.completed_challenges):
            for item in pool:
                if item.get("uuid") == challenge_uuid:
                    return dict(item)
        raise GarminNotFoundError(f"Challenge {challenge_uuid} not found")

    async def join_badge_challenge(self, challenge_uuid: str, opt_in_date: str) -> Any:
        self.calls.append(("join_badge_challenge", (challenge_uuid, opt_in_date)))
        for idx, item in enumerate(self.available_challenges):
            if item.get("uuid") == challenge_uuid:
                moved = dict(item) | {"userJoined": True}
                self.available_challenges.pop(idx)
                self.joined_challenges.append(moved)
                return moved
        raise GarminNotFoundError(f"Challenge {challenge_uuid} not found")

    async def leave_badge_challenge(self, challenge_uuid: str) -> Any:
        self.calls.append(("leave_badge_challenge", challenge_uuid))
        for idx, item in enumerate(self.joined_challenges):
            if item.get("uuid") == challenge_uuid:
                moved = dict(item) | {"userJoined": False}
                self.joined_challenges.pop(idx)
                self.available_challenges.append(moved)
                return None
        raise GarminNotFoundError(f"Joined challenge {challenge_uuid} not found")

    # ── Physiology & HR zones ────────────────────────────────────────────────

    def _maybe_fail(self, section: str) -> None:
        if section in self.fail_sections:
            raise GarminNotFoundError(f"{section} unavailable")

    async def get_lactate_threshold(
        self,
        *,
        latest: bool = True,
        start_date: str | None = None,
        end_date: str | None = None,
        aggregation: str = "daily",
    ) -> dict[str, Any]:
        self._maybe_fail("lactate_threshold")
        self.calls.append(("get_lactate_threshold", (latest, start_date, end_date, aggregation)))
        return dict(self.lactate_threshold)

    async def get_race_predictions(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        period_type: str | None = None,
    ) -> Any:
        self._maybe_fail("race_predictions")
        self.calls.append(("get_race_predictions", (start_date, end_date, period_type)))
        return self.race_predictions

    async def get_training_status(self, cdate: str) -> dict[str, Any]:
        self._maybe_fail("training_status")
        self.calls.append(("get_training_status", cdate))
        return dict(self.training_status)

    async def get_training_load_balance(self, cdate: str) -> dict[str, Any]:
        self._maybe_fail("load_balance_4w")
        self.calls.append(("get_training_load_balance", cdate))
        return dict(self.load_balance)

    async def get_morning_training_readiness(self, cdate: str) -> dict[str, Any] | None:
        self._maybe_fail("morning_readiness")
        self.calls.append(("get_morning_training_readiness", cdate))
        return dict(self.morning_readiness) if self.morning_readiness is not None else None

    async def get_running_tolerance(
        self,
        start_date: str,
        end_date: str,
        *,
        aggregation: str = "weekly",
    ) -> list[dict[str, Any]]:
        self._maybe_fail("running_tolerance")
        self.calls.append(("get_running_tolerance", (start_date, end_date, aggregation)))
        return list(self.running_tolerance)

    async def get_running_economy(self, cdate: str) -> dict[str, Any]:
        self._maybe_fail("running_economy")
        self.calls.append(("get_running_economy", cdate))
        return dict(self.running_economy)

    async def get_hill_score(self, start_date: str, end_date: str | None = None) -> dict[str, Any]:
        self._maybe_fail("hill_score")
        self.calls.append(("get_hill_score", (start_date, end_date)))
        return dict(self.hill_score)

    async def get_endurance_score(
        self,
        start_date: str,
        end_date: str | None = None,
        *,
        aggregation: str = "weekly",
    ) -> dict[str, Any]:
        self._maybe_fail("endurance_score")
        self.calls.append(("get_endurance_score", (start_date, end_date, aggregation)))
        return dict(self.endurance_score)

    async def get_heat_altitude_acclimation(self, cdate: str) -> dict[str, Any]:
        self._maybe_fail("heat_altitude_acclimation")
        self.calls.append(("get_heat_altitude_acclimation", cdate))
        return dict(self.heat_altitude_acclimation)

    async def get_heart_rate_zones(self) -> list[dict[str, Any]]:
        self.calls.append(("get_heart_rate_zones", None))
        return [dict(z) for z in self.hr_zones]

    async def update_heart_rate_zones(self, zones: list[dict[str, Any]]) -> Any:
        self.calls.append(("update_heart_rate_zones", zones))
        by_sport = {str(z["sport"]).upper(): dict(z) for z in self.hr_zones}
        for z in zones:
            by_sport[str(z["sport"]).upper()] = dict(z)
        self.hr_zones = list(by_sport.values())
        return None

    # ── Gear ─────────────────────────────────────────────────────────────────

    async def list_gear(
        self,
        *,
        start: int = 0,
        limit: int = 50,
        statuses: list[str] | None = None,
        gear_type: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_gear", {"start": start, "limit": limit, "statuses": statuses, "gear_type": gear_type}))
        wanted_statuses = {s.upper() for s in statuses} if statuses else None
        out: list[dict[str, Any]] = []
        for g in self.gear_items:
            st = str(g.get("gearStatusName") or "ACTIVE").upper()
            if wanted_statuses and st not in wanted_statuses:
                continue
            if gear_type and str(g.get("gearTypeName") or "").upper() != gear_type.upper():
                continue
            out.append(dict(g))
        return out[start : start + limit]

    async def get_gear_stats(self, gear_uuid: str) -> dict[str, Any]:
        self.calls.append(("get_gear_stats", gear_uuid))
        return dict(self.gear_stats.get(gear_uuid, {}))

    async def get_gear_defaults(self, user_profile_number: str) -> Any:
        self.calls.append(("get_gear_defaults", user_profile_number))
        return list(self.gear_defaults)

    async def get_activity_gear(self, activity_id: int) -> list[dict[str, Any]]:
        self.calls.append(("get_activity_gear", activity_id))
        return [dict(g) for g in self.activity_gear.get(activity_id, [])]

    async def add_gear_to_activity(self, gear_uuid: str, activity_id: int) -> dict[str, Any]:
        self.calls.append(("add_gear_to_activity", (gear_uuid, activity_id)))
        match = next((dict(g) for g in self.gear_items if g.get("uuid") == gear_uuid), {"uuid": gear_uuid})
        self.activity_gear.setdefault(activity_id, []).append(match)
        return match

    async def remove_gear_from_activity(self, gear_uuid: str, activity_id: int) -> dict[str, Any]:
        self.calls.append(("remove_gear_from_activity", (gear_uuid, activity_id)))
        existing = self.activity_gear.get(activity_id, [])
        self.activity_gear[activity_id] = [g for g in existing if g.get("uuid") != gear_uuid]
        return {"uuid": gear_uuid}

    # ── Events, courses, PacePro, Jet Lag ────────────────────────────────────

    async def get_primary_event(self) -> dict[str, Any] | None:
        self.calls.append(("get_primary_event", None))
        return dict(self.primary_event) if self.primary_event is not None else None

    async def get_upcoming_events(self, *, days_forward: int = 180, limit: int = 20) -> list[dict[str, Any]]:
        self.calls.append(("get_upcoming_events", (days_forward, limit)))
        return [dict(e) for e in self.upcoming_events[:limit]]

    async def create_calendar_event(self, event: dict[str, Any]) -> Any:
        self._next_event_id += 1
        created = dict(event) | {"id": self._next_event_id}
        self.upcoming_events.append(created)
        if created.get("primaryEvent"):
            self.primary_event = created
        self.calls.append(("create_calendar_event", created["id"]))
        return created

    async def delete_calendar_event(self, event_id: int) -> Any:
        self.upcoming_events = [e for e in self.upcoming_events if e.get("id") != event_id]
        if self.primary_event and self.primary_event.get("id") == event_id:
            self.primary_event = None
        self.calls.append(("delete_calendar_event", event_id))
        return None

    async def create_calendar_note(self, cdate: str, name: str, content: str = "") -> dict[str, Any]:
        self._next_note_id += 1
        note = {"id": self._next_note_id, "date": cdate, "noteName": name, "content": content}
        self.calendar_notes[self._next_note_id] = note
        self.calls.append(("create_calendar_note", self._next_note_id))
        return note

    async def delete_calendar_note(self, note_id: int) -> Any:
        self.calendar_notes.pop(note_id, None)
        self.calls.append(("delete_calendar_note", note_id))
        return None

    async def list_courses(self) -> list[dict[str, Any]]:
        self.calls.append(("list_courses", None))
        return [dict(c) for c in self.courses]

    async def import_course(self, file_path: str) -> Any:
        imported = {"courseId": 533005181, "courseName": file_path.rsplit("/", 1)[-1], "distanceInMeters": 21150}
        self.courses.append(imported)
        self.calls.append(("import_course", file_path))
        return imported

    async def list_pace_bands(self) -> list[dict[str, Any]]:
        self.calls.append(("list_pace_bands", None))
        return [dict(p) for p in self.pace_bands]

    async def list_jetlag_trips(self) -> list[dict[str, Any]]:
        self.calls.append(("list_jetlag_trips", None))
        return [dict(t) for t in self.jetlag_trips]

    async def get_jetlag_status(self, cdate: str) -> dict[str, Any]:
        self.calls.append(("get_jetlag_status", cdate))
        return dict(self.jetlag_status)

    async def add_jetlag_trip(
        self,
        start_date: str,
        end_date: str,
        flights: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self._next_trip_id += 1
        trip = {
            "tripId": self._next_trip_id,
            "startDate": start_date,
            "endDate": end_date,
            "flights": flights,
        }
        self.jetlag_trips.append(trip)
        self.calls.append(("add_jetlag_trip", self._next_trip_id))
        return trip

    async def delete_jetlag_trip(self, trip_id: int) -> Any:
        self.jetlag_trips = [t for t in self.jetlag_trips if t.get("tripId") != trip_id]
        self.calls.append(("delete_jetlag_trip", trip_id))
        return None


def make_api_error(msg: str = "Upstream Garmin error") -> GarminApiError:
    return GarminApiError(msg)
