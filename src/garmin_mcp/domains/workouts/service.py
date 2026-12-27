"""Training plan staging, diffing, Garmin Connect syncing, and removal."""

from __future__ import annotations

import contextlib
from typing import Any

import anyio

from ...config import Settings
from ...db import LedgerItem, PlanConflictError, PlanRecord, StateStore
from ...garmin.client import GarminApiError, GarminGateway, GarminNotFoundError
from .. import WriteBlockedError as WriteBlockedError
from .builder import CompiledWorkout, compile_workout, format_duration_human
from .schemas import PlanSpec


class PlanNotFoundError(LookupError):
    """Raised when a referenced local plan does not exist."""


class LibraryLimitError(RuntimeError):
    """Raised when pushing would exceed Garmin's workout library ceiling."""


class AccountMismatchError(PermissionError):
    """Raised when a plan belongs to a different Garmin Connect account or region."""


def _extract_workout_id(response: dict[str, Any]) -> int:
    raw = response.get("workoutId")
    if raw is None:
        raise GarminApiError("Garmin upload_workout response did not include a workoutId.")
    return int(raw)


def _extract_schedule_id(response: dict[str, Any]) -> int | None:
    raw = response.get("workoutScheduleId") or response.get("scheduleId") or response.get("id")
    return int(raw) if raw is not None else None


class WorkoutService:
    """Orchestrates Garmin workout reads, local plan staging, diffing, pushing, and removal."""

    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        gateway: GarminGateway,
    ) -> None:
        self._settings = settings
        self._store = store
        self._gateway = gateway
        self._plan_locks: dict[int, anyio.Lock] = {}

    def _lock_for_plan(self, plan_id: int) -> anyio.Lock:
        lock = self._plan_locks.get(plan_id)
        if lock is None:
            lock = anyio.Lock()
            self._plan_locks[plan_id] = lock
        return lock

    def _assert_account_matches(self, plan: PlanRecord) -> str | None:
        auth = self._gateway.auth_status()
        current_owner = auth.owner_key
        if plan.garmin_owner_key and current_owner and plan.garmin_owner_key != current_owner:
            raise AccountMismatchError(
                f"Plan {plan.id} belongs to Garmin account {plan.garmin_owner_key!r}, "
                f"but the active session is {current_owner!r}."
            )
        return current_owner

    async def connection_status(self, *, live_library_count: bool = True) -> dict[str, Any]:
        auth = self._gateway.auth_status()
        library_count: int | None = None
        library_warning: str | None = None

        if auth.authenticated and live_library_count:
            try:
                counts = await self._gateway.get_workout_count()
                raw_total = counts.get("totalCount")
                if isinstance(raw_total, int):
                    library_count = raw_total
                    if library_count >= self._settings.library_soft_limit:
                        library_warning = (
                            f"Garmin workout library has {library_count}/{self._settings.library_hard_limit} "
                            "templates. Remove unused workouts before pushing a large plan."
                        )
            except Exception as exc:
                library_warning = f"Could not query live Garmin workout count: {exc}"

        plans = self._store.list_plans()
        return {
            "authenticated": auth.authenticated,
            "display_name": auth.display_name,
            "full_name": auth.full_name,
            "region": "garmin.cn" if auth.is_cn else "garmin.com",
            "last_verified_at": auth.last_verified_at,
            "write_mode": self._store.effective_write_mode(),
            "web_ui_url": self._settings.app_url,
            "library_workout_count": library_count,
            "library_hard_limit": self._settings.library_hard_limit,
            "library_warning": library_warning,
            "managed_plans": [
                {
                    "plan_id": p.id,
                    "slug": p.slug,
                    "name": p.name,
                    "status": p.status,
                    "updated_at": p.updated_at,
                    "pushed_at": p.pushed_at,
                }
                for p in plans
            ],
        }

    async def list_garmin_workouts(
        self,
        *,
        start: int = 0,
        limit: int = 30,
        sport: str | None = None,
    ) -> list[dict[str, Any]]:
        raw = await self._gateway.list_workouts(
            start=max(0, start),
            limit=min(max(limit, 1), 100),
            sport=sport,
        )
        trimmed: list[dict[str, Any]] = []
        for item in raw:
            raw_sport = item.get("sportType")
            sport_type: dict[str, Any] = raw_sport if isinstance(raw_sport, dict) else {}
            trimmed.append(
                {
                    "workout_id": item.get("workoutId"),
                    "name": item.get("workoutName"),
                    "sport": sport_type.get("sportTypeKey"),
                    "estimated_duration_seconds": item.get("estimatedDurationInSecs"),
                    "created_date": item.get("createdDate"),
                    "updated_date": item.get("updateDate"),
                    "description": item.get("description"),
                }
            )
        return trimmed

    async def get_activity_exercise_sets(self, activity_id: int) -> dict[str, Any]:
        raw = await self._gateway.get_activity_exercise_sets(activity_id)
        raw_sets = raw.get("exerciseSets") if isinstance(raw, dict) else None
        sets: list[dict[str, Any]] = []
        if isinstance(raw_sets, list):
            for idx, entry in enumerate(raw_sets, start=1):
                if not isinstance(entry, dict):
                    continue
                weight_g = entry.get("weight")
                weight_kg = (
                    round(float(weight_g) / 1000.0, 2)
                    if isinstance(weight_g, int | float) and not isinstance(weight_g, bool) and weight_g > 0
                    else None
                )
                exercises = entry.get("exercises")
                ex_names = [
                    {
                        "category": ex.get("category"),
                        "name": ex.get("name"),
                        "probability": ex.get("probability"),
                    }
                    for ex in exercises
                    if isinstance(ex, dict)
                ] if isinstance(exercises, list) else []
                sets.append(
                    {
                        "set_index": idx,
                        "set_type": entry.get("setType"),
                        "duration_seconds": entry.get("duration"),
                        "repetition_count": entry.get("repetitionCount"),
                        "weight_kg": weight_kg,
                        "start_time": entry.get("startTime"),
                        "exercises": ex_names,
                    }
                )
        return {
            "activity_id": activity_id,
            "set_count": len(sets),
            "exercise_sets": sets,
        }

    async def get_garmin_workout(self, workout_id: int) -> dict[str, Any]:
        return await self._gateway.get_workout(workout_id)

    async def list_scheduled_workouts(self, start_date: str, end_date: str) -> list[dict[str, Any]]:
        raw = await self._gateway.list_scheduled_workouts(start_date, end_date)
        results: list[dict[str, Any]] = []
        for item in raw:
            raw_workout = item.get("workout")
            workout: dict[str, Any] = raw_workout if isinstance(raw_workout, dict) else {}
            raw_w_sport = workout.get("sportType")
            raw_i_sport = item.get("sportType")
            sport_type: dict[str, Any] = (
                raw_w_sport
                if isinstance(raw_w_sport, dict)
                else (raw_i_sport if isinstance(raw_i_sport, dict) else {})
            )
            results.append(
                {
                    "scheduled_workout_id": item.get("workoutScheduleId") or item.get("id"),
                    "workout_id": workout.get("workoutId") or item.get("workoutId"),
                    "date": item.get("calendarDate") or item.get("date"),
                    "name": workout.get("workoutName") or item.get("title") or item.get("workoutName"),
                    "sport": sport_type.get("sportTypeKey") or item.get("sportTypeKey"),
                    "is_adaptive_plan": bool(item.get("atpPlanTypeId") or item.get("itp")),
                    "associated_activity_id": item.get("associatedActivityId"),
                }
            )
        results.sort(key=lambda r: (str(r.get("date") or ""), str(r.get("name") or "")))
        return results

    def _compile_plan(self, spec: PlanSpec) -> list[CompiledWorkout]:
        return [compile_workout(w, index=idx) for idx, w in enumerate(spec.workouts)]

    def _compute_diff(
        self,
        compiled: list[CompiledWorkout],
        existing_items: list[LedgerItem],
    ) -> dict[str, Any]:
        existing_by_key = {item.workout_key: item for item in existing_items}
        incoming_keys: set[str] = set()

        actions: list[dict[str, Any]] = []
        new_templates_needed = 0
        templates_to_delete = 0

        for item in compiled:
            incoming_keys.add(item.workout_key)
            prev = existing_by_key.get(item.workout_key)
            if prev is None or prev.garmin_workout_id is None:
                new_templates_needed += 1
                actions.append(
                    {
                        "workout_key": item.workout_key,
                        "action": "create",
                        "name": item.name,
                        "sport": item.sport,
                        "scheduled_date": item.scheduled_date,
                    }
                )
                continue

            content_changed = prev.content_hash != item.content_hash
            needs_schedule = item.scheduled_date is not None and (
                prev.garmin_schedule_id is None or prev.scheduled_date != item.scheduled_date
            )
            needs_unschedule = item.scheduled_date is None and prev.garmin_schedule_id is not None
            date_changed = needs_schedule or needs_unschedule

            if content_changed and date_changed:
                action = "update_and_reschedule"
            elif content_changed:
                action = "update"
            elif date_changed:
                action = "reschedule"
            else:
                action = "unchanged"

            actions.append(
                {
                    "workout_key": item.workout_key,
                    "action": action,
                    "name": item.name,
                    "sport": item.sport,
                    "scheduled_date": item.scheduled_date,
                    "previous_date": prev.scheduled_date,
                    "garmin_workout_id": prev.garmin_workout_id,
                }
            )

        for prev in existing_items:
            if prev.workout_key not in incoming_keys and prev.garmin_workout_id is not None:
                templates_to_delete += 1
                actions.append(
                    {
                        "workout_key": prev.workout_key,
                        "action": "delete",
                        "name": prev.name,
                        "sport": prev.sport,
                        "scheduled_date": prev.scheduled_date,
                        "garmin_workout_id": prev.garmin_workout_id,
                    }
                )

        summary = {
            "create": sum(1 for a in actions if a["action"] == "create"),
            "update": sum(1 for a in actions if a["action"] in ("update", "update_and_reschedule")),
            "reschedule": sum(1 for a in actions if a["action"] in ("reschedule", "update_and_reschedule")),
            "delete": sum(1 for a in actions if a["action"] == "delete"),
            "unchanged": sum(1 for a in actions if a["action"] == "unchanged"),
            "new_templates_needed": new_templates_needed,
            "templates_to_delete": templates_to_delete,
        }
        return {"summary": summary, "actions": actions}

    async def stage_plan(
        self,
        spec: PlanSpec,
        *,
        source: str = "mcp",
        require_existing: bool = False,
    ) -> dict[str, Any]:
        """Validate, compile, diff, and save a draft plan locally without mutating Garmin."""
        compiled = self._compile_plan(spec)
        slug = spec.resolved_slug()
        auth = self._gateway.auth_status()
        owner_key = auth.owner_key

        if spec.plan_id is not None:
            existing_plan = self._store.get_plan(spec.plan_id)
            if existing_plan is None or existing_plan.status == "deleted":
                raise PlanNotFoundError(f"Plan {spec.plan_id} was not found.")
            self._assert_account_matches(existing_plan)
            plan_record = self._store.update_plan_spec(
                plan_id=existing_plan.id,
                slug=slug,
                name=spec.name,
                description=spec.description,
                spec=spec.model_dump(mode="json"),
                garmin_owner_key=owner_key,
            )
        elif require_existing:
            raise PlanNotFoundError("plan_id is required when updating an existing plan.")
        else:
            plan_record = self._store.create_staged_plan(
                slug=slug,
                name=spec.name,
                description=spec.description,
                spec=spec.model_dump(mode="json"),
                garmin_owner_key=owner_key,
            )

        incoming_keys = {cw.workout_key for cw in compiled}
        self._store.prune_unpushed_ledger_items(plan_record.id, incoming_keys)
        existing_ledger = self._store.list_ledger_items(plan_record.id)
        existing_by_key = {item.workout_key: item for item in existing_ledger}

        for cw in compiled:
            prev = existing_by_key.get(cw.workout_key)
            if prev is None or prev.garmin_workout_id is None:
                self._store.upsert_ledger_item(
                    plan_id=plan_record.id,
                    workout_key=cw.workout_key,
                    name=cw.name,
                    sport=cw.sport,
                    scheduled_date=cw.scheduled_date,
                    content_hash=cw.content_hash,
                    garmin_workout_id=None,
                    garmin_schedule_id=None,
                    status="staged",
                )

        diff = self._compute_diff(compiled, existing_ledger)
        warnings: list[str] = []
        for cw in compiled:
            for warning in cw.warnings:
                warnings.append(f"[{cw.name}] {warning}")

        conflicts: list[dict[str, Any]] = []
        if auth.authenticated:
            dated = [cw.scheduled_date for cw in compiled if cw.scheduled_date]
            if dated:
                try:
                    scheduled = await self.list_scheduled_workouts(min(dated), max(dated))
                    managed_schedule_ids = {
                        item.garmin_schedule_id
                        for item in existing_ledger
                        if item.garmin_schedule_id is not None
                    }
                    planned_dates = set(dated)
                    for entry in scheduled:
                        if (
                            entry.get("date") in planned_dates
                            and entry.get("scheduled_workout_id") not in managed_schedule_ids
                        ):
                            conflicts.append(entry)
                except Exception as exc:
                    warnings.append(f"Could not check Garmin calendar conflicts: {exc}")

            try:
                counts = await self._gateway.get_workout_count()
                total = counts.get("totalCount")
                net_delta = int(diff["summary"]["new_templates_needed"]) - int(
                    diff["summary"]["templates_to_delete"]
                )
                if isinstance(total, int) and (total + max(0, net_delta)) >= self._settings.library_soft_limit:
                    warnings.append(
                        f"Garmin library currently has {total} workouts; this plan approaches or exceeds "
                        f"the {self._settings.library_hard_limit} template ceiling."
                    )
            except Exception as exc:
                warnings.append(f"Could not check Garmin library count: {exc}")
        else:
            warnings.append(
                f"Garmin Connect is not signed in yet. Sign in at {self._settings.app_url} before pushing."
            )

        self._store.log_audit(
            source=source,
            action="stage_plan",
            plan_id=plan_record.id,
            summary=f"Staged plan '{plan_record.name}' ({len(compiled)} workout(s))",
            details={"diff": diff["summary"]},
        )

        effective_mode = self._store.effective_write_mode()
        return {
            "plan_id": plan_record.id,
            "slug": plan_record.slug,
            "name": plan_record.name,
            "status": plan_record.status,
            "write_mode": effective_mode,
            "review_url": f"{self._settings.app_url}/plans/{plan_record.id}",
            "workout_count": len(compiled),
            "diff": diff,
            "conflicts": conflicts,
            "warnings": warnings,
            "workouts": [
                {
                    "key": cw.workout_key,
                    "name": cw.name,
                    "sport": cw.sport,
                    "scheduled_date": cw.scheduled_date,
                    "estimated_duration": (
                        f"~{format_duration_human(cw.estimated_duration_seconds)}+"
                        if cw.has_open_steps
                        else format_duration_human(cw.estimated_duration_seconds)
                    ),
                    "estimated_duration_seconds": cw.estimated_duration_seconds,
                    "steps_preview": cw.preview_lines,
                }
                for cw in compiled
            ],
            "next_step": (
                f"Show this preview to the athlete. After they approve, call push-plan(plan_id={plan_record.id}) "
                f"or let them push from {self._settings.app_url}/plans/{plan_record.id}."
                if effective_mode == "enabled"
                else f"MCP writes are in staged_only mode: ask the athlete to click Push at {self._settings.app_url}/plans/{plan_record.id}."
            ),
        }

    async def push_plan(
        self,
        plan_id: int,
        *,
        source: str = "mcp",
        send_to_devices: bool = False,
    ) -> dict[str, Any]:
        """Push a staged plan to Garmin Connect with per-step ledger checkpointing."""
        plan = self._store.get_plan(plan_id)
        if plan is None or plan.status == "deleted":
            raise PlanNotFoundError(f"Plan {plan_id} was not found.")

        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError(
                f"MCP writes are set to staged_only. "
                f"Open {self._settings.app_url}/plans/{plan.id} to push manually, or enable MCP writes in Settings."
            )

        owner_key = self._assert_account_matches(plan)

        async with self._lock_for_plan(plan.id):
            if not self._store.claim_plan_operation(plan.id):
                raise PlanConflictError(
                    f"Plan {plan.id} already has a sync or removal operation in progress."
                )

            pushed_results: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            push_response: dict[str, Any] | None = None
            try:
                with anyio.CancelScope(shield=True):
                    spec = PlanSpec.model_validate(plan.spec)
                    compiled = self._compile_plan(spec)
                    existing_ledger = self._store.list_ledger_items(plan.id)
                    existing_by_key = {item.workout_key: item for item in existing_ledger}
                    incoming_keys = {cw.workout_key for cw in compiled}
                    diff = self._compute_diff(compiled, existing_ledger)

                    # Delete dropped workouts first so freed library slots count toward the ceiling
                    deleted_count = 0
                    for dropped in existing_ledger:
                        if dropped.workout_key in incoming_keys:
                            continue
                        if dropped.garmin_workout_id is None:
                            self._store.delete_ledger_item(dropped.id)
                            continue
                        delete_err = await self._remove_remote_item(dropped)
                        if delete_err is None:
                            self._store.delete_ledger_item(dropped.id)
                            deleted_count += 1
                            pushed_results.append(
                                {
                                    "workout_key": dropped.workout_key,
                                    "action": "deleted",
                                    "name": dropped.name,
                                    "scheduled_date": dropped.scheduled_date,
                                    "garmin_workout_id": dropped.garmin_workout_id,
                                }
                            )
                        else:
                            errors.append(
                                {
                                    "workout_key": dropped.workout_key,
                                    "action": "delete_failed",
                                    "error": delete_err,
                                }
                            )

                    new_needed = int(diff["summary"]["new_templates_needed"])
                    if new_needed > 0:
                        counts = await self._gateway.get_workout_count()
                        total = int(counts["totalCount"])
                        if (total + new_needed) > self._settings.library_hard_limit:
                            raise LibraryLimitError(
                                f"Pushing {new_needed} new workout(s) would bring your Garmin library to "
                                f"{total + new_needed}, exceeding the {self._settings.library_hard_limit} limit. "
                                "Delete unused workouts in Garmin Connect first."
                            )

                    for cw in compiled:
                        existing_item = existing_by_key.get(cw.workout_key)
                        if existing_item is None or existing_item.garmin_workout_id is None:
                            created = await self._gateway.upload_workout(cw.payload)
                            garmin_workout_id = _extract_workout_id(created)
                            # Checkpoint template ID immediately so scheduling errors never orphan it
                            self._store.upsert_ledger_item(
                                plan_id=plan.id,
                                workout_key=cw.workout_key,
                                name=cw.name,
                                sport=cw.sport,
                                scheduled_date=None,
                                content_hash=cw.content_hash,
                                garmin_workout_id=garmin_workout_id,
                                garmin_schedule_id=None,
                                status="uploaded",
                                last_error=None,
                            )

                            garmin_schedule_id: int | None = None
                            if cw.scheduled_date is not None:
                                try:
                                    sched = await self._gateway.schedule_workout(
                                        garmin_workout_id,
                                        cw.scheduled_date,
                                    )
                                    garmin_schedule_id = _extract_schedule_id(sched)
                                except Exception as exc:
                                    self._store.upsert_ledger_item(
                                        plan_id=plan.id,
                                        workout_key=cw.workout_key,
                                        name=cw.name,
                                        sport=cw.sport,
                                        scheduled_date=None,
                                        content_hash=cw.content_hash,
                                        garmin_workout_id=garmin_workout_id,
                                        garmin_schedule_id=None,
                                        status="failed",
                                        last_error=f"Uploaded template {garmin_workout_id}, scheduling failed: {exc}",
                                    )
                                    raise

                            self._store.upsert_ledger_item(
                                plan_id=plan.id,
                                workout_key=cw.workout_key,
                                name=cw.name,
                                sport=cw.sport,
                                scheduled_date=cw.scheduled_date,
                                content_hash=cw.content_hash,
                                garmin_workout_id=garmin_workout_id,
                                garmin_schedule_id=garmin_schedule_id,
                                status="pushed",
                                last_error=None,
                            )
                            pushed_results.append(
                                {
                                    "workout_key": cw.workout_key,
                                    "action": "created",
                                    "name": cw.name,
                                    "scheduled_date": cw.scheduled_date,
                                    "garmin_workout_id": garmin_workout_id,
                                    "garmin_schedule_id": garmin_schedule_id,
                                }
                            )
                            continue

                        garmin_workout_id = existing_item.garmin_workout_id
                        garmin_schedule_id = existing_item.garmin_schedule_id
                        did_update = False
                        did_reschedule = False

                        if existing_item.content_hash != cw.content_hash:
                            await self._gateway.update_workout(garmin_workout_id, cw.payload)
                            did_update = True
                            self._store.upsert_ledger_item(
                                plan_id=plan.id,
                                workout_key=cw.workout_key,
                                name=cw.name,
                                sport=cw.sport,
                                scheduled_date=existing_item.scheduled_date,
                                content_hash=cw.content_hash,
                                garmin_workout_id=garmin_workout_id,
                                garmin_schedule_id=garmin_schedule_id,
                                status="pushed" if existing_item.scheduled_date == cw.scheduled_date else "uploaded",
                                last_error=None,
                            )

                        needs_schedule_change = (
                            (cw.scheduled_date is None and garmin_schedule_id is not None)
                            or (
                                cw.scheduled_date is not None
                                and (garmin_schedule_id is None or existing_item.scheduled_date != cw.scheduled_date)
                            )
                        )
                        if needs_schedule_change:
                            did_reschedule = True
                            if cw.scheduled_date is None:
                                if garmin_schedule_id is not None:
                                    with contextlib.suppress(GarminNotFoundError):
                                        await self._gateway.unschedule_workout(garmin_schedule_id)
                                    garmin_schedule_id = None
                            elif garmin_schedule_id is not None:
                                try:
                                    resched = await self._gateway.reschedule_workout(
                                        garmin_schedule_id,
                                        cw.scheduled_date,
                                    )
                                    new_sid = _extract_schedule_id(resched)
                                    if new_sid is not None:
                                        garmin_schedule_id = new_sid
                                except GarminNotFoundError:
                                    sched = await self._gateway.schedule_workout(
                                        garmin_workout_id,
                                        cw.scheduled_date,
                                    )
                                    garmin_schedule_id = _extract_schedule_id(sched)
                            else:
                                sched = await self._gateway.schedule_workout(
                                    garmin_workout_id,
                                    cw.scheduled_date,
                                )
                                garmin_schedule_id = _extract_schedule_id(sched)

                        self._store.upsert_ledger_item(
                            plan_id=plan.id,
                            workout_key=cw.workout_key,
                            name=cw.name,
                            sport=cw.sport,
                            scheduled_date=cw.scheduled_date,
                            content_hash=cw.content_hash,
                            garmin_workout_id=garmin_workout_id,
                            garmin_schedule_id=garmin_schedule_id,
                            status="pushed",
                            last_error=None,
                        )
                        action = (
                            "updated_and_rescheduled"
                            if (did_update and did_reschedule)
                            else ("updated" if did_update else ("rescheduled" if did_reschedule else "unchanged"))
                        )
                        pushed_results.append(
                            {
                                "workout_key": cw.workout_key,
                                "action": action,
                                "name": cw.name,
                                "scheduled_date": cw.scheduled_date,
                                "garmin_workout_id": garmin_workout_id,
                                "garmin_schedule_id": garmin_schedule_id,
                            }
                        )

                    next_status = "partial" if errors else "pushed"
                    updated_plan = self._store.mark_plan_status(
                        plan.id,
                        status=next_status,
                        garmin_owner_key=owner_key,
                        mark_pushed_now=not errors,
                    )
                    self._store.log_audit(
                        source=source,
                        action="push_plan",
                        plan_id=updated_plan.id,
                        summary=(
                            f"Pushed plan '{updated_plan.name}' ({len(pushed_results)} ok, {len(errors)} failed)"
                            if errors
                            else f"Pushed plan '{updated_plan.name}' ({len(pushed_results)} operation(s))"
                        ),
                        details={"results": pushed_results, "errors": errors, "deleted": deleted_count},
                        success=not errors,
                    )
                    sent_to_devices = False
                    device_sync_warning: str | None = None
                    if send_to_devices and not errors:
                        try:
                            await self._gateway.send_scheduled_workouts_to_devices()
                            sent_to_devices = True
                        except Exception as exc:
                            device_sync_warning = f"Scheduled workouts saved, but send-to-devices failed: {exc}"

                    push_response = {
                        "plan_id": updated_plan.id,
                        "slug": updated_plan.slug,
                        "name": updated_plan.name,
                        "status": updated_plan.status,
                        "pushed_at": updated_plan.pushed_at,
                        "sent_to_devices": sent_to_devices,
                        "device_sync_warning": device_sync_warning,
                        "results": pushed_results,
                        "errors": errors,
                    }
                if push_response is None:
                    raise RuntimeError("Plan push did not complete.")
                return push_response
            except Exception as exc:
                self._store.mark_plan_status(
                    plan.id,
                    status="partial" if pushed_results else plan.status,
                    garmin_owner_key=owner_key,
                )
                self._store.log_audit(
                    source=source,
                    action="push_plan",
                    plan_id=plan.id,
                    summary=f"Push failed for '{plan.name}': {exc}",
                    details={"results_before_error": pushed_results},
                    success=False,
                )
                raise
            finally:
                self._store.release_plan_operation(plan.id)

    async def _remove_remote_item(self, item: LedgerItem) -> str | None:
        """Delete schedule and template from Garmin, keeping ledger row on non-404 errors."""
        if item.garmin_schedule_id is not None:
            try:
                await self._gateway.unschedule_workout(item.garmin_schedule_id)
            except GarminNotFoundError:
                pass
            except Exception as exc:
                msg = f"Unschedule {item.garmin_schedule_id} failed: {exc}"
                self._store.upsert_ledger_item(
                    plan_id=item.plan_id,
                    workout_key=item.workout_key,
                    name=item.name,
                    sport=item.sport,
                    scheduled_date=item.scheduled_date,
                    content_hash=item.content_hash,
                    garmin_workout_id=item.garmin_workout_id,
                    garmin_schedule_id=item.garmin_schedule_id,
                    status="delete_failed",
                    last_error=msg,
                )
                return msg

        if item.garmin_workout_id is not None:
            try:
                await self._gateway.delete_workout(item.garmin_workout_id)
            except GarminNotFoundError:
                pass
            except Exception as exc:
                msg = f"Delete workout {item.garmin_workout_id} failed: {exc}"
                self._store.upsert_ledger_item(
                    plan_id=item.plan_id,
                    workout_key=item.workout_key,
                    name=item.name,
                    sport=item.sport,
                    scheduled_date=None,
                    content_hash=item.content_hash,
                    garmin_workout_id=item.garmin_workout_id,
                    garmin_schedule_id=None,
                    status="delete_failed",
                    last_error=msg,
                )
                return msg
        return None

    async def unschedule_workout(
        self,
        scheduled_workout_id: int,
        *,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")
        if not confirm:
            return {
                "dry_run": True,
                "scheduled_workout_id": scheduled_workout_id,
                "next_step": f"Re-call unschedule-workout(scheduled_workout_id={scheduled_workout_id}, confirm=True) after approval.",
            }
        with contextlib.suppress(GarminNotFoundError):
            await self._gateway.unschedule_workout(scheduled_workout_id)
        self._store.clear_schedule_by_garmin_id(scheduled_workout_id)
        self._store.log_audit(
            source=source,
            action="unschedule_workout",
            summary=f"Unscheduled Garmin calendar entry {scheduled_workout_id}",
            details={"scheduled_workout_id": scheduled_workout_id},
        )
        return {
            "dry_run": False,
            "unscheduled": True,
            "scheduled_workout_id": scheduled_workout_id,
        }

    async def delete_plan(
        self,
        plan_id: int,
        *,
        keep_past: bool = True,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        """Dry-run or execute removal of a tracked plan from Garmin Connect."""
        plan = self._store.get_plan(plan_id)
        if plan is None or plan.status == "deleted":
            raise PlanNotFoundError(f"Plan {plan_id} was not found.")

        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError(
                f"MCP writes are set to staged_only. Manage plans at {self._settings.app_url}/plans/{plan.id}."
            )

        self._assert_account_matches(plan)
        today_iso = await self._gateway.today_date()
        ledger = self._store.list_ledger_items(plan.id)
        to_remove: list[LedgerItem] = []
        kept: list[LedgerItem] = []

        for item in ledger:
            if keep_past and item.scheduled_date and item.scheduled_date < today_iso:
                kept.append(item)
            else:
                to_remove.append(item)

        if not confirm:
            return {
                "dry_run": True,
                "plan_id": plan.id,
                "name": plan.name,
                "today": today_iso,
                "keep_past": keep_past,
                "would_remove": [
                    {
                        "workout_key": i.workout_key,
                        "name": i.name,
                        "scheduled_date": i.scheduled_date,
                        "garmin_workout_id": i.garmin_workout_id,
                        "garmin_schedule_id": i.garmin_schedule_id,
                    }
                    for i in to_remove
                ],
                "would_keep": [
                    {
                        "workout_key": i.workout_key,
                        "name": i.name,
                        "scheduled_date": i.scheduled_date,
                    }
                    for i in kept
                ],
                "next_step": f"Re-call delete-plan(plan_id={plan.id}, keep_past={keep_past}, confirm=True) after approval.",
            }

        async with self._lock_for_plan(plan.id):
            if not self._store.claim_plan_operation(plan.id):
                raise PlanConflictError(
                    f"Plan {plan.id} already has a sync or removal operation in progress."
                )

            removed_summary: list[dict[str, Any]] = []
            failed_summary: list[dict[str, Any]] = []
            delete_response: dict[str, Any] | None = None
            try:
                with anyio.CancelScope(shield=True):
                    for item in to_remove:
                        err = await self._remove_remote_item(item)
                        if err is None:
                            self._store.delete_ledger_item(item.id)
                            removed_summary.append(
                                {
                                    "workout_key": item.workout_key,
                                    "name": item.name,
                                    "scheduled_date": item.scheduled_date,
                                    "garmin_workout_id": item.garmin_workout_id,
                                }
                            )
                        else:
                            failed_summary.append(
                                {
                                    "workout_key": item.workout_key,
                                    "name": item.name,
                                    "error": err,
                                }
                            )

                    remaining_ledger = self._store.list_ledger_items(plan.id)
                    if not remaining_ledger and not failed_summary:
                        self._store.mark_plan_deleted(plan.id)
                    elif not failed_summary and kept:
                        # Prune removed workouts from spec_json so future pushes never recreate them
                        keep_keys = {i.workout_key for i in remaining_ledger}
                        parsed = PlanSpec.model_validate(plan.spec)
                        pruned_workouts = [
                            w
                            for idx, w in enumerate(parsed.workouts)
                            if w.resolved_key(idx) in keep_keys
                        ]
                        if pruned_workouts:
                            updated_spec = parsed.model_copy(update={"workouts": pruned_workouts})
                            self._store.update_plan_spec(
                                plan_id=plan.id,
                                slug=plan.slug,
                                name=plan.name,
                                description=plan.description,
                                spec=updated_spec.model_dump(mode="json"),
                                garmin_owner_key=plan.garmin_owner_key,
                            )
                    elif failed_summary:
                        self._store.mark_plan_status(plan.id, status="partial")

                    self._store.log_audit(
                        source=source,
                        action="delete_plan",
                        plan_id=plan.id,
                        summary=(
                            f"Removed {len(removed_summary)} workout(s) from '{plan.name}'"
                            + (f" ({len(failed_summary)} failed)" if failed_summary else "")
                        ),
                        details={
                            "removed": removed_summary,
                            "failed": failed_summary,
                            "kept_count": len(kept),
                        },
                        success=not failed_summary,
                    )

                    delete_response = {
                        "dry_run": False,
                        "plan_id": plan.id,
                        "name": plan.name,
                        "removed_count": len(removed_summary),
                        "failed_count": len(failed_summary),
                        "kept_count": len(kept),
                        "removed": removed_summary,
                        "failed": failed_summary,
                    }
                if delete_response is None:
                    raise RuntimeError("Plan deletion did not complete.")
                return delete_response
            finally:
                self._store.release_plan_operation(plan.id)

    def get_plan_detail(self, plan_id: int) -> dict[str, Any]:
        plan = self._store.get_plan(plan_id)
        if plan is None or plan.status == "deleted":
            raise PlanNotFoundError(f"Plan {plan_id} was not found.")
        spec = PlanSpec.model_validate(plan.spec)
        compiled = self._compile_plan(spec)
        ledger = self._store.list_ledger_items(plan.id)
        ledger_by_key = {item.workout_key: item for item in ledger}
        diff = self._compute_diff(compiled, ledger)

        rows: list[dict[str, Any]] = []
        for cw in compiled:
            entry = ledger_by_key.get(cw.workout_key)
            rows.append(
                {
                    "workout_key": cw.workout_key,
                    "name": cw.name,
                    "sport": cw.sport,
                    "scheduled_date": cw.scheduled_date,
                    "estimated_duration": (
                        f"~{format_duration_human(cw.estimated_duration_seconds)}+"
                        if cw.has_open_steps
                        else format_duration_human(cw.estimated_duration_seconds)
                    ),
                    "steps_preview": cw.preview_lines,
                    "warnings": cw.warnings,
                    "garmin_workout_id": entry.garmin_workout_id if entry else None,
                    "garmin_schedule_id": entry.garmin_schedule_id if entry else None,
                    "ledger_status": entry.status if entry else "staged",
                    "last_error": entry.last_error if entry else None,
                }
            )

        pending_deletes = [a for a in diff["actions"] if a["action"] == "delete"]
        return {
            "plan": plan,
            "workouts": rows,
            "diff": diff,
            "pending_deletes": pending_deletes,
            "has_pending_changes": any(a["action"] != "unchanged" for a in diff["actions"]),
        }
