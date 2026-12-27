"""Typed protocol and async gateway over python-garminconnect."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol, TypeVar
from zoneinfo import ZoneInfo

import anyio
from garminconnect.exceptions import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectNotFoundError,
    GarminConnectTooManyRequestsError,
)

from ..auth.manager import (
    AuthStatus,
    GarminAuthManager,
    GarminNotAuthenticatedError,
    _token_fingerprint,
)
from ..config import Settings
from ..domains.workouts.schemas import normalize_sport

T = TypeVar("T")


class GarminApiError(RuntimeError):
    """Domain-level error wrapping upstream python-garminconnect failures."""


class GarminNotFoundError(GarminApiError):
    """Raised when Garmin Connect reports a resource no longer exists (HTTP 404)."""


class GarminRateLimitError(GarminApiError):
    """Raised when Garmin Connect rate-limits a request (HTTP 429)."""


class GarminGateway(Protocol):
    """Abstract async gateway for Garmin Connect operations."""

    def auth_status(self) -> AuthStatus: ...

    async def today_date(self) -> str: ...

    # Workouts & training plans
    async def list_workouts(
        self,
        *,
        start: int = 0,
        limit: int = 50,
        sport: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def get_workout(self, workout_id: int) -> dict[str, Any]: ...

    async def get_workout_count(self) -> dict[str, Any]: ...

    async def list_scheduled_workouts(self, start_date: str, end_date: str) -> list[dict[str, Any]]: ...

    async def upload_workout(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    async def update_workout(self, workout_id: int, payload: dict[str, Any]) -> dict[str, Any]: ...

    async def schedule_workout(self, workout_id: int, date_str: str) -> dict[str, Any]: ...

    async def reschedule_workout(self, scheduled_workout_id: int, date_str: str) -> dict[str, Any]: ...

    async def unschedule_workout(self, scheduled_workout_id: int) -> None: ...

    async def delete_workout(self, workout_id: int) -> None: ...

    async def send_scheduled_workouts_to_devices(self) -> Any: ...

    async def get_activity_exercise_sets(self, activity_id: int) -> dict[str, Any]: ...

    # Badge challenges
    async def list_available_badge_challenges(self, *, start: int = 1, limit: int = 50) -> Any: ...

    async def list_non_completed_badge_challenges(self, *, start: int = 1, limit: int = 50) -> Any: ...

    async def list_completed_badge_challenges(self, *, start: int = 1, limit: int = 50) -> Any: ...

    async def get_badge_challenge(self, challenge_uuid: str) -> dict[str, Any]: ...

    async def join_badge_challenge(self, challenge_uuid: str, opt_in_date: str) -> Any: ...

    async def leave_badge_challenge(self, challenge_uuid: str) -> Any: ...

    # Physiology & HR zones
    async def get_lactate_threshold(
        self,
        *,
        latest: bool = True,
        start_date: str | None = None,
        end_date: str | None = None,
        aggregation: str = "daily",
    ) -> dict[str, Any]: ...

    async def get_race_predictions(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        period_type: str | None = None,
    ) -> Any: ...

    async def get_training_status(self, cdate: str) -> dict[str, Any]: ...

    async def get_training_load_balance(self, cdate: str) -> dict[str, Any]: ...

    async def get_morning_training_readiness(self, cdate: str) -> dict[str, Any] | None: ...

    async def get_running_tolerance(
        self,
        start_date: str,
        end_date: str,
        *,
        aggregation: str = "weekly",
    ) -> list[dict[str, Any]]: ...

    async def get_running_economy(self, cdate: str) -> dict[str, Any]: ...

    async def get_hill_score(self, start_date: str, end_date: str | None = None) -> dict[str, Any]: ...

    async def get_endurance_score(
        self,
        start_date: str,
        end_date: str | None = None,
        *,
        aggregation: str = "weekly",
    ) -> dict[str, Any]: ...

    async def get_heat_altitude_acclimation(self, cdate: str) -> dict[str, Any]: ...

    async def get_heart_rate_zones(self) -> list[dict[str, Any]]: ...

    async def update_heart_rate_zones(self, zones: list[dict[str, Any]]) -> Any: ...

    # Gear & shoes
    async def list_gear(
        self,
        *,
        start: int = 0,
        limit: int = 50,
        statuses: list[str] | None = None,
        gear_type: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def get_gear_stats(self, gear_uuid: str) -> dict[str, Any]: ...

    async def get_gear_defaults(self, user_profile_number: str) -> Any: ...

    async def get_activity_gear(self, activity_id: int) -> list[dict[str, Any]]: ...

    async def add_gear_to_activity(self, gear_uuid: str, activity_id: int) -> dict[str, Any]: ...

    async def remove_gear_from_activity(self, gear_uuid: str, activity_id: int) -> dict[str, Any]: ...

    # Events, calendar notes, courses, PacePro, Jet Lag Adviser
    async def get_primary_event(self) -> dict[str, Any] | None: ...

    async def get_upcoming_events(self, *, days_forward: int = 180, limit: int = 20) -> list[dict[str, Any]]: ...

    async def create_calendar_event(self, event: dict[str, Any]) -> Any: ...

    async def delete_calendar_event(self, event_id: int) -> Any: ...

    async def create_calendar_note(self, cdate: str, name: str, content: str = "") -> dict[str, Any]: ...

    async def delete_calendar_note(self, note_id: int) -> Any: ...

    async def list_courses(self) -> list[dict[str, Any]]: ...

    async def import_course(self, file_path: str) -> Any: ...

    async def list_pace_bands(self) -> list[dict[str, Any]]: ...

    async def list_jetlag_trips(self) -> list[dict[str, Any]]: ...

    async def get_jetlag_status(self, cdate: str) -> dict[str, Any]: ...

    async def add_jetlag_trip(
        self,
        start_date: str,
        end_date: str,
        flights: list[dict[str, Any]],
    ) -> dict[str, Any]: ...

    async def delete_jetlag_trip(self, trip_id: int) -> Any: ...


class LiveGarminGateway:
    """Thread-safe, async-paced adapter around python-garminconnect."""

    def __init__(self, auth: GarminAuthManager, settings: Settings) -> None:
        self._auth = auth
        self._settings = settings
        self._write_pace_lock = anyio.Lock()
        self._last_write_monotonic: float = 0.0

    def auth_status(self) -> AuthStatus:
        return self._auth.status()

    def _run_locked(self, fn: Callable[[Any], T]) -> T:
        with self._auth.client_lock:
            client = self._auth.get_client()
            before = _token_fingerprint(client)
            try:
                result = fn(client)
            except GarminConnectNotFoundError as exc:
                raise GarminNotFoundError(str(exc)) from exc
            except GarminConnectTooManyRequestsError as exc:
                raise GarminRateLimitError(str(exc)) from exc
            except GarminConnectAuthenticationError as exc:
                self._auth.invalidate_cached_client()
                raise GarminNotAuthenticatedError(str(exc)) from exc
            except GarminConnectConnectionError as exc:
                raise GarminApiError(str(exc)) from exc
            except GarminNotAuthenticatedError:
                raise
            except Exception as exc:
                raise GarminApiError(str(exc)) from exc
            finally:
                self._auth.persist_if_tokens_rotated(client, before)
            return result

    async def _call(self, fn: Callable[[Any], T], *, is_write: bool = False) -> T:
        if is_write and self._settings.write_pacing_ms > 0:
            async with self._write_pace_lock:
                min_gap = self._settings.write_pacing_ms / 1000.0
                elapsed = time.monotonic() - self._last_write_monotonic
                if self._last_write_monotonic > 0 and elapsed < min_gap:
                    await anyio.sleep(min_gap - elapsed)
                try:
                    return await anyio.to_thread.run_sync(lambda: self._run_locked(fn))
                finally:
                    self._last_write_monotonic = time.monotonic()
        return await anyio.to_thread.run_sync(lambda: self._run_locked(fn))

    async def today_date(self) -> str:
        """Return today's date in the athlete's Garmin profile timezone or configured TIMEZONE."""
        if self._auth.status().authenticated:
            try:
                garmin_today = await self._call(lambda c: c.today().isoformat())
                if isinstance(garmin_today, str) and len(garmin_today) == 10:
                    return garmin_today
            except Exception:
                pass
        return datetime.now(ZoneInfo(self._settings.timezone)).date().isoformat()

    # ── Workouts & training plans ────────────────────────────────────────────

    async def list_workouts(
        self,
        *,
        start: int = 0,
        limit: int = 50,
        sport: str | None = None,
    ) -> list[dict[str, Any]]:
        sport_keys = [_garmin_sport_key(sport)] if sport else None
        result = await self._call(
            lambda c: c.get_workouts(
                start=start,
                limit=limit,
                sport_type_keys=sport_keys,
            )
        )
        if not isinstance(result, list):
            raise GarminApiError("Garmin returned an unexpected workout list payload.")
        return result

    async def get_workout(self, workout_id: int) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_workout_by_id(workout_id))
        if not isinstance(result, dict):
            raise GarminApiError("Garmin returned an unexpected workout detail payload.")
        return result

    async def get_workout_count(self) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_workout_count(include_atp=False))
        if not isinstance(result, dict) or not isinstance(result.get("totalCount"), int):
            raise GarminApiError("Garmin returned an unexpected workout count payload.")
        return result

    async def list_scheduled_workouts(self, start_date: str, end_date: str) -> list[dict[str, Any]]:
        result = await self._call(lambda c: c.get_scheduled_workouts_by_period(start_date, end_date))
        if not isinstance(result, list):
            raise GarminApiError("Garmin returned an unexpected scheduled workouts payload.")
        return result

    async def upload_workout(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = await self._call(lambda c: c.upload_workout(payload), is_write=True)
        if not isinstance(result, dict):
            raise GarminApiError("Garmin returned an unexpected upload response.")
        return result

    async def update_workout(self, workout_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        result = await self._call(lambda c: c.update_workout(workout_id, payload), is_write=True)
        if not isinstance(result, dict):
            raise GarminApiError("Garmin returned an unexpected update response.")
        return result

    async def schedule_workout(self, workout_id: int, date_str: str) -> dict[str, Any]:
        result = await self._call(lambda c: c.schedule_workout(workout_id, date_str), is_write=True)
        if not isinstance(result, dict):
            raise GarminApiError("Garmin returned an unexpected schedule response.")
        return result

    async def reschedule_workout(self, scheduled_workout_id: int, date_str: str) -> dict[str, Any]:
        result = await self._call(
            lambda c: c.reschedule_workout(scheduled_workout_id, date_str),
            is_write=True,
        )
        return result if isinstance(result, dict) else {}

    async def unschedule_workout(self, scheduled_workout_id: int) -> None:
        await self._call(lambda c: c.unschedule_workout(scheduled_workout_id), is_write=True)

    async def delete_workout(self, workout_id: int) -> None:
        await self._call(lambda c: c.delete_workout(workout_id), is_write=True)

    async def send_scheduled_workouts_to_devices(self) -> Any:
        return await self._call(lambda c: c.send_scheduled_workouts_to_devices(), is_write=True)

    async def get_activity_exercise_sets(self, activity_id: int) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_activity_exercise_sets(activity_id))
        return result if isinstance(result, dict) else {}

    # ── Badge challenges ─────────────────────────────────────────────────────

    async def list_available_badge_challenges(self, *, start: int = 1, limit: int = 50) -> Any:
        return await self._call(lambda c: c.get_available_badge_challenges(start, limit))

    async def list_non_completed_badge_challenges(self, *, start: int = 1, limit: int = 50) -> Any:
        return await self._call(lambda c: c.get_non_completed_badge_challenges(start, limit))

    async def list_completed_badge_challenges(self, *, start: int = 1, limit: int = 50) -> Any:
        return await self._call(lambda c: c.get_badge_challenges(start, limit))

    async def get_badge_challenge(self, challenge_uuid: str) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_badge_challenge(challenge_uuid))
        if not isinstance(result, dict):
            raise GarminApiError("Garmin returned an unexpected badge challenge payload.")
        return result

    async def join_badge_challenge(self, challenge_uuid: str, opt_in_date: str) -> Any:
        url = f"/badgechallenge-service/badgeChallenge/{challenge_uuid}/optIn/{opt_in_date}"
        return await self._call(
            lambda c: _decode_connect_response(c.client.post("connectapi", url, api=True)),
            is_write=True,
        )

    async def leave_badge_challenge(self, challenge_uuid: str) -> Any:
        def _leave(c: Any) -> Any:
            opt_out_url = f"/badgechallenge-service/badgeChallenge/{challenge_uuid}/optOut"
            try:
                return _decode_connect_response(c.client.post("connectapi", opt_out_url, api=True))
            except GarminConnectNotFoundError:
                fallback_url = f"/badgechallenge-service/badgeChallenge/{challenge_uuid}/optIn"
                return _decode_connect_response(c.client.delete("connectapi", fallback_url, api=True))

        return await self._call(_leave, is_write=True)

    # ── Physiology & HR zones ────────────────────────────────────────────────

    async def get_lactate_threshold(
        self,
        *,
        latest: bool = True,
        start_date: str | None = None,
        end_date: str | None = None,
        aggregation: str = "daily",
    ) -> dict[str, Any]:
        result = await self._call(
            lambda c: c.get_lactate_threshold(
                latest=latest,
                start_date=start_date,
                end_date=end_date,
                aggregation=aggregation,
            )
        )
        return result if isinstance(result, dict) else {}

    async def get_race_predictions(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        period_type: str | None = None,
    ) -> Any:
        return await self._call(
            lambda c: c.get_race_predictions(
                startdate=start_date,
                enddate=end_date,
                _type=period_type,
            )
        )

    async def get_training_status(self, cdate: str) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_training_status(cdate))
        return result if isinstance(result, dict) else {}

    async def get_training_load_balance(self, cdate: str) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_training_four_week_load_balance(cdate))
        return result if isinstance(result, dict) else {}

    async def get_morning_training_readiness(self, cdate: str) -> dict[str, Any] | None:
        result = await self._call(lambda c: c.get_morning_training_readiness(cdate))
        return result if isinstance(result, dict) else None

    async def get_running_tolerance(
        self,
        start_date: str,
        end_date: str,
        *,
        aggregation: str = "weekly",
    ) -> list[dict[str, Any]]:
        result = await self._call(
            lambda c: c.get_running_tolerance(start_date, end_date, aggregation=aggregation)
        )
        return result if isinstance(result, list) else []

    async def get_running_economy(self, cdate: str) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_running_economy(cdate))
        return result if isinstance(result, dict) else {}

    async def get_hill_score(self, start_date: str, end_date: str | None = None) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_hill_score(start_date, end_date))
        return result if isinstance(result, dict) else {}

    async def get_endurance_score(
        self,
        start_date: str,
        end_date: str | None = None,
        *,
        aggregation: str = "weekly",
    ) -> dict[str, Any]:
        result = await self._call(
            lambda c: c.get_endurance_score(start_date, end_date, aggregation=aggregation)
        )
        return result if isinstance(result, dict) else {}

    async def get_heat_altitude_acclimation(self, cdate: str) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_heat_altitude_acclimation(cdate))
        return result if isinstance(result, dict) else {}

    async def get_heart_rate_zones(self) -> list[dict[str, Any]]:
        result = await self._call(lambda c: c.get_heart_rate_zones_v2())
        return result if isinstance(result, list) else []

    async def update_heart_rate_zones(self, zones: list[dict[str, Any]]) -> Any:
        return await self._call(lambda c: c.update_heart_rate_zones(zones), is_write=True)

    # ── Gear & shoes ─────────────────────────────────────────────────────────

    async def list_gear(
        self,
        *,
        start: int = 0,
        limit: int = 50,
        statuses: list[str] | None = None,
        gear_type: str | None = None,
    ) -> list[dict[str, Any]]:
        result = await self._call(
            lambda c: c.get_gear_list(
                start=start,
                limit=limit,
                gear_statuses=statuses,
                gear_type=gear_type,
            )
        )
        return result if isinstance(result, list) else []

    async def get_gear_stats(self, gear_uuid: str) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_gear_stats(gear_uuid))
        return result if isinstance(result, dict) else {}

    async def get_gear_defaults(self, user_profile_number: str) -> Any:
        return await self._call(lambda c: c.get_gear_defaults(user_profile_number))

    async def get_activity_gear(self, activity_id: int) -> list[dict[str, Any]]:
        def _fetch(c: Any) -> list[dict[str, Any]]:
            try:
                res = c.get_activity_gear_v2(activity_id)
                if isinstance(res, list):
                    return res
            except GarminConnectNotFoundError:
                return []
            except Exception:
                pass
            legacy = c.get_activity_gear(activity_id)
            if isinstance(legacy, list):
                return legacy
            return [legacy] if isinstance(legacy, dict) else []

        return await self._call(_fetch)

    async def add_gear_to_activity(self, gear_uuid: str, activity_id: int) -> dict[str, Any]:
        result = await self._call(
            lambda c: c.add_gear_to_activity(gear_uuid, activity_id),
            is_write=True,
        )
        return result if isinstance(result, dict) else {}

    async def remove_gear_from_activity(self, gear_uuid: str, activity_id: int) -> dict[str, Any]:
        result = await self._call(
            lambda c: c.remove_gear_from_activity(gear_uuid, activity_id),
            is_write=True,
        )
        return result if isinstance(result, dict) else {}

    # ── Events, calendar notes, courses, PacePro, Jet Lag Adviser ────────────

    async def get_primary_event(self) -> dict[str, Any] | None:
        result = await self._call(lambda c: c.get_primary_event())
        return result if isinstance(result, dict) else None

    async def get_upcoming_events(self, *, days_forward: int = 180, limit: int = 20) -> list[dict[str, Any]]:
        result = await self._call(
            lambda c: c.get_upcoming_events(days_forward=days_forward, limit=limit)
        )
        return result if isinstance(result, list) else []

    async def create_calendar_event(self, event: dict[str, Any]) -> Any:
        return await self._call(lambda c: c.create_calendar_event(event), is_write=True)

    async def delete_calendar_event(self, event_id: int) -> Any:
        return await self._call(lambda c: c.delete_calendar_event(event_id), is_write=True)

    async def create_calendar_note(self, cdate: str, name: str, content: str = "") -> dict[str, Any]:
        result = await self._call(
            lambda c: c.create_calendar_note(cdate, name, content),
            is_write=True,
        )
        return result if isinstance(result, dict) else {}

    async def delete_calendar_note(self, note_id: int) -> Any:
        return await self._call(lambda c: c.delete_calendar_note(note_id), is_write=True)

    async def list_courses(self) -> list[dict[str, Any]]:
        result = await self._call(lambda c: c.get_courses())
        return result if isinstance(result, list) else []

    async def import_course(self, file_path: str) -> Any:
        return await self._call(lambda c: c.import_course(file_path), is_write=True)

    async def list_pace_bands(self) -> list[dict[str, Any]]:
        result = await self._call(lambda c: c.get_pace_bands())
        return result if isinstance(result, list) else []

    async def list_jetlag_trips(self) -> list[dict[str, Any]]:
        result = await self._call(lambda c: c.get_jetlag_trips())
        return result if isinstance(result, list) else []

    async def get_jetlag_status(self, cdate: str) -> dict[str, Any]:
        result = await self._call(lambda c: c.get_jetlag_status(cdate))
        return result if isinstance(result, dict) else {}

    async def add_jetlag_trip(
        self,
        start_date: str,
        end_date: str,
        flights: list[dict[str, Any]],
    ) -> dict[str, Any]:
        result = await self._call(
            lambda c: c.add_jetlag_trip(start_date, end_date, flights),
            is_write=True,
        )
        return result if isinstance(result, dict) else {}

    async def delete_jetlag_trip(self, trip_id: int) -> Any:
        return await self._call(lambda c: c.delete_jetlag_trip(trip_id), is_write=True)


def _decode_connect_response(response: Any) -> Any:
    if response is None:
        return None
    if hasattr(response, "text") and not str(response.text or "").strip():
        return None
    if hasattr(response, "json"):
        try:
            return response.json()
        except Exception:
            return None
    return response


def _garmin_sport_key(sport: str) -> str:
    canonical = normalize_sport(sport)
    return "strength_training" if canonical == "strength" else canonical
