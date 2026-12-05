"""Tests for plan staging, write access ceilings, checkpointing, revisions, and removal."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from garmin_mcp.config import Settings, WriteMode, parse_write_mode
from garmin_mcp.db import PlanConflictError
from garmin_mcp.domains.workouts.schemas import EnduranceStepSpec, PlanSpec, TargetSpec, WorkoutSpec
from garmin_mcp.domains.workouts.service import (
    AccountMismatchError,
    LibraryLimitError,
    PlanNotFoundError,
    WriteBlockedError,
)
from garmin_mcp.runtime import build_container
from tests.fakes import FakeGarminGateway, make_api_error


def _make_settings(tmp_path: Path, *, write_mode: WriteMode = "enabled") -> Settings:
    return Settings(
        app_url="http://localhost:8081",
        data_dir=tmp_path,
        write_mode=write_mode,
        write_pacing_ms=0,
    )


def _future_iso(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _sample_plan(
    *,
    include_thursday: bool = True,
    tue_date: str | None = None,
    tue_pace: str = "4:30",
    slug: str = "10k-block",
) -> PlanSpec:
    first_date = tue_date or _future_iso(3)
    workouts = [
        WorkoutSpec(
            key="tue-tempo",
            name="Tempo Run",
            sport="running",
            scheduled_date=first_date,
            steps=[
                EnduranceStepSpec(kind="warmup", duration="10m"),
                EnduranceStepSpec(
                    kind="interval",
                    duration="20m",
                    target=TargetSpec(pace_min_per_km=tue_pace),
                ),
                EnduranceStepSpec(kind="cooldown", duration="10m"),
            ],
        )
    ]
    if include_thursday:
        workouts.append(
            WorkoutSpec(
                key="thu-easy",
                name="Easy Spin",
                sport="cycling",
                scheduled_date=_future_iso(5),
                steps=[
                    EnduranceStepSpec(kind="interval", duration="45m", target=TargetSpec(hr_zone=2)),
                ],
            )
        )
    return PlanSpec(slug=slug, name="10K Sharpen Block", workouts=workouts)


def test_parse_write_mode_fails_closed_on_typos() -> None:
    assert parse_write_mode(None) == "enabled"
    assert parse_write_mode("enabled") == "enabled"
    assert parse_write_mode("staged_only") == "staged_only"
    assert parse_write_mode("staged-only") == "staged_only"
    assert parse_write_mode("readonly") == "staged_only"


async def test_stage_push_and_idempotent_revision(tmp_path: Path) -> None:
    fake = FakeGarminGateway()
    ctx = build_container(settings=_make_settings(tmp_path, write_mode="enabled"), gateway=fake)

    staged = await ctx.workouts.stage_plan(_sample_plan(), source="mcp")
    assert staged["workout_count"] == 2
    assert staged["diff"]["summary"]["create"] == 2
    assert len(fake.workouts) == 0

    # Creating a second plan with the same slug fails instead of hijacking the first
    with pytest.raises(PlanConflictError, match="already exists"):
        await ctx.workouts.stage_plan(_sample_plan(), source="mcp")

    # Unknown plan_id raises PlanNotFoundError and leaves existing plan intact
    bad_rev = _sample_plan()
    bad_rev.plan_id = 9999
    with pytest.raises(PlanNotFoundError):
        await ctx.workouts.stage_plan(bad_rev, source="mcp", require_existing=True)

    pushed = await ctx.workouts.push_plan(staged["plan_id"], source="mcp")
    assert pushed["status"] == "pushed"
    assert len(fake.workouts) == 2
    assert len(fake.schedules) == 2
    orig_tue_id = pushed["results"][0]["garmin_workout_id"]

    # Revise plan: edit Tuesday pace, move date, drop Thursday
    new_date = _future_iso(4)
    revised_spec = _sample_plan(include_thursday=False, tue_date=new_date, tue_pace="4:20")
    revised_spec.plan_id = staged["plan_id"]
    restaged = await ctx.workouts.stage_plan(revised_spec, source="mcp", require_existing=True)
    assert restaged["diff"]["summary"]["update"] == 1
    assert restaged["diff"]["summary"]["reschedule"] == 1
    assert restaged["diff"]["summary"]["delete"] == 1

    repushed = await ctx.workouts.push_plan(staged["plan_id"], source="mcp")
    actions = {r["workout_key"]: r["action"] for r in repushed["results"]}
    assert actions["tue-tempo"] == "updated_and_rescheduled"
    assert actions["thu-easy"] == "deleted"
    assert len(fake.workouts) == 1
    assert orig_tue_id in fake.workouts
    only_sched = next(iter(fake.schedules.values()))
    assert only_sched["calendarDate"] == new_date


async def test_partial_push_checkpoints_template_id_and_avoids_duplicates(tmp_path: Path) -> None:
    fake = FakeGarminGateway()
    fake.fail_next_schedule = make_api_error("Transient 503 during schedule")
    ctx = build_container(settings=_make_settings(tmp_path), gateway=fake)

    staged = await ctx.workouts.stage_plan(_sample_plan(include_thursday=False), source="mcp")
    with pytest.raises(RuntimeError, match="Transient 503"):
        await ctx.workouts.push_plan(staged["plan_id"], source="mcp")

    # Template was uploaded and checkpointed in ledger even though scheduling failed
    assert len(fake.workouts) == 1
    assert len(fake.schedules) == 0
    ledger = ctx.store.list_ledger_items(staged["plan_id"])
    assert ledger[0].garmin_workout_id is not None
    assert ledger[0].status == "failed"

    # Retrying push_plan schedules the existing template instead of creating a duplicate
    retried = await ctx.workouts.push_plan(staged["plan_id"], source="mcp")
    assert retried["status"] == "pushed"
    assert len(fake.workouts) == 1
    assert len(fake.schedules) == 1


async def test_delete_failure_preserves_ledger_row_instead_of_swallowing(tmp_path: Path) -> None:
    fake = FakeGarminGateway()
    ctx = build_container(settings=_make_settings(tmp_path), gateway=fake)

    staged = await ctx.workouts.stage_plan(_sample_plan(include_thursday=False), source="mcp")
    await ctx.workouts.push_plan(staged["plan_id"], source="mcp")
    assert len(fake.workouts) == 1

    fake.fail_next_delete = make_api_error("HTTP 401 unauthorized")
    res = await ctx.workouts.delete_plan(staged["plan_id"], keep_past=False, confirm=True, source="mcp")
    assert res["removed_count"] == 0
    assert res["failed_count"] == 1
    # Workout stays tracked in ledger for retry
    remaining = ctx.store.list_ledger_items(staged["plan_id"])
    assert len(remaining) == 1
    assert remaining[0].status == "delete_failed"


async def test_account_mismatch_blocks_cross_account_push(tmp_path: Path) -> None:
    fake = FakeGarminGateway(profile_id=1001)
    ctx = build_container(settings=_make_settings(tmp_path), gateway=fake)
    staged = await ctx.workouts.stage_plan(_sample_plan(include_thursday=False), source="mcp")
    await ctx.workouts.push_plan(staged["plan_id"], source="mcp")

    fake.profile_id = 2002
    with pytest.raises(AccountMismatchError):
        await ctx.workouts.push_plan(staged["plan_id"], source="mcp")


async def test_staged_only_blocks_mcp_but_allows_web_push(tmp_path: Path) -> None:
    fake = FakeGarminGateway()
    ctx = build_container(settings=_make_settings(tmp_path, write_mode="staged_only"), gateway=fake)

    staged = await ctx.workouts.stage_plan(_sample_plan(include_thursday=False), source="mcp")
    assert staged["write_mode"] == "staged_only"
    with pytest.raises(WriteBlockedError):
        await ctx.workouts.push_plan(staged["plan_id"], source="mcp")

    ctx.store.set_mcp_writes_enabled(True)
    assert ctx.store.is_mcp_writes_enabled() is False

    pushed = await ctx.workouts.push_plan(staged["plan_id"], source="web")
    assert pushed["status"] == "pushed"
    assert len(fake.workouts) == 1


async def test_library_ceiling_blocks_overflow(tmp_path: Path) -> None:
    fake = FakeGarminGateway(base_library_count=499)
    ctx = build_container(settings=_make_settings(tmp_path), gateway=fake)

    staged = await ctx.workouts.stage_plan(_sample_plan(), source="mcp")
    assert any("ceiling" in w.lower() for w in staged["warnings"])

    with pytest.raises(LibraryLimitError):
        await ctx.workouts.push_plan(staged["plan_id"], source="mcp")
    assert len(fake.workouts) == 0


async def test_conflict_detection_and_delete_keep_past_prunes_spec(tmp_path: Path) -> None:
    future_date = _future_iso(10)
    past_date = (date.today() - timedelta(days=30)).isoformat()
    fake = FakeGarminGateway()
    existing = await fake.upload_workout({"workoutName": "Club Track Night"})
    await fake.schedule_workout(existing["workoutId"], future_date)

    ctx = build_container(settings=_make_settings(tmp_path), gateway=fake)
    plan = PlanSpec(
        name="Mixed Dates",
        workouts=[
            WorkoutSpec(
                key="past-run",
                name="Past Easy",
                sport="running",
                scheduled_date=past_date,
                steps=[EnduranceStepSpec(kind="interval", duration="20m")],
            ),
            WorkoutSpec(
                key="future-run",
                name="Future Tempo",
                sport="running",
                scheduled_date=future_date,
                steps=[EnduranceStepSpec(kind="interval", duration="30m")],
            ),
        ],
    )
    staged = await ctx.workouts.stage_plan(plan, source="mcp")
    assert len(staged["conflicts"]) == 1
    assert staged["conflicts"][0]["name"] == "Club Track Night"

    await ctx.workouts.push_plan(staged["plan_id"], source="mcp")
    assert len(fake.workouts) == 3

    dry = await ctx.workouts.delete_plan(staged["plan_id"], keep_past=True, confirm=False, source="mcp")
    assert dry["dry_run"] is True
    assert len(dry["would_remove"]) == 1
    assert len(dry["would_keep"]) == 1

    done = await ctx.workouts.delete_plan(staged["plan_id"], keep_past=True, confirm=True, source="mcp")
    assert done["removed_count"] == 1
    assert done["kept_count"] == 1
    assert len(fake.workouts) == 2

    # Pushing again does NOT recreate the deleted future workout because spec_json was pruned
    repush = await ctx.workouts.push_plan(staged["plan_id"], source="mcp")
    assert len(repush["results"]) == 1
    assert repush["results"][0]["action"] == "unchanged"
    assert len(fake.workouts) == 2
