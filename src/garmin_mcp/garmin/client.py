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


def _garmin_sport_key(sport: str) -> str:
    canonical = normalize_sport(sport)
    return "strength_training" if canonical == "strength" else canonical
