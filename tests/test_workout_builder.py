"""Unit tests for canonical WorkoutSpec parsing and Garmin Connect payload compilation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from garmin_mcp.domains.workouts.builder import WorkoutBuildError, compile_workout, search_exercises
from garmin_mcp.domains.workouts.schemas import (
    EnduranceStepSpec,
    StrengthBlockSpec,
    TargetSpec,
    WorkoutSpec,
    parse_duration_seconds,
)


def test_parse_duration_formats() -> None:
    assert parse_duration_seconds(300) == 300.0
    assert parse_duration_seconds("10m") == 600.0
    assert parse_duration_seconds("1m30s") == 90.0
    assert parse_duration_seconds("1h15m") == 4500.0
    assert parse_duration_seconds("04:30") == 270.0
    assert parse_duration_seconds("0m", allow_zero=True) == 0.0
    assert parse_duration_seconds("00:00", allow_zero=True) == 0.0


def test_compile_running_intervals_sorts_pace_bounds_and_skips_last_rest_duration() -> None:
    spec = WorkoutSpec(
        name="6x800m Threshold",
        sport="run",
        scheduled_date="2026-12-10",
        steps=[
            EnduranceStepSpec(kind="warmup", duration="10m", target=TargetSpec(hr_zone=2)),
            EnduranceStepSpec(
                kind="repeat",
                iterations=6,
                skip_last_rest=True,
                steps=[
                    EnduranceStepSpec(
                        kind="interval",
                        duration="3m",
                        target=TargetSpec(pace_min_per_km=["4:00", "4:15"]),
                    ),
                    EnduranceStepSpec(kind="recovery", duration="2m"),
                ],
            ),
            EnduranceStepSpec(kind="cooldown", duration="10m"),
        ],
    )

    compiled = compile_workout(spec)
    assert compiled.sport == "running"
    # 10m warmup + (6*3m + 5*2m = 28m, skipping final 2m rest) + 10m cooldown = 48m
    assert compiled.estimated_duration_seconds == 48 * 60
    repeat = compiled.payload["workoutSegments"][0]["workoutSteps"][1]
    assert repeat["type"] == "RepeatGroupDTO"
    assert repeat["skipLastRestStep"] is True
    work = repeat["workoutSteps"][0]
    assert work["targetValueOne"] == pytest.approx(1000.0 / 255.0, rel=1e-4)
    assert work["targetValueTwo"] == pytest.approx(1000.0 / 240.0, rel=1e-4)


def test_fast_shorthand_pace_does_not_invert_bounds() -> None:
    spec = WorkoutSpec(
        name="Sprint Strides",
        sport="running",
        steps=[
            EnduranceStepSpec(
                kind="interval",
                duration="20s",
                target=TargetSpec(pace_min_per_km="0:40"),
            )
        ],
    )
    compiled = compile_workout(spec)
    step = compiled.payload["workoutSegments"][0]["workoutSteps"][0]
    assert step["targetValueOne"] < step["targetValueTwo"]
    assert compiled.warnings


def test_compile_cycling_power_and_cadence_secondary_target() -> None:
    spec = WorkoutSpec(
        name="Sweet Spot 3x15m",
        sport="cycling",
        steps=[
            EnduranceStepSpec(kind="warmup", duration="15m", target=TargetSpec(power_zone=2)),
            EnduranceStepSpec(
                kind="repeat",
                iterations=3,
                steps=[
                    EnduranceStepSpec(
                        kind="interval",
                        duration="15m",
                        target=TargetSpec(power_watts=[235, 255]),
                        secondary_target=TargetSpec(cadence_rpm=[88, 95]),
                    ),
                    EnduranceStepSpec(kind="recovery", duration="5m", target=TargetSpec(power_zone=1)),
                ],
            ),
            EnduranceStepSpec(kind="cooldown", duration="10m"),
        ],
    )

    compiled = compile_workout(spec)
    assert compiled.payload["sportType"]["sportTypeKey"] == "cycling"
    assert compiled.estimated_duration_seconds == (15 + 3 * 20 + 10) * 60
    work = compiled.payload["workoutSegments"][0]["workoutSteps"][1]["workoutSteps"][0]
    assert work["targetValueOne"] == 235.0
    assert work["secondaryTargetValueOne"] == 88.0


def test_compile_swimming_pace_per_100m_and_css_offset() -> None:
    spec = WorkoutSpec(
        name="Threshold 10x100m",
        sport="swimming",
        pool_length_m=25,
        steps=[
            EnduranceStepSpec(kind="warmup", distance_m=300),
            EnduranceStepSpec(
                kind="repeat",
                iterations=10,
                steps=[
                    EnduranceStepSpec(
                        kind="interval",
                        distance_m=100,
                        target=TargetSpec(pace_min_per_100m=["1:55", "1:45"]),
                        secondary_target=TargetSpec(swim_css_offset_sec=5.0),
                    ),
                    EnduranceStepSpec(kind="rest", duration="20s"),
                ],
            ),
        ],
    )

    compiled = compile_workout(spec)
    assert compiled.payload["poolLength"] == 25.0
    work = compiled.payload["workoutSegments"][0]["workoutSteps"][1]["workoutSteps"][0]
    assert work["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    assert work["targetValueOne"] == pytest.approx(100.0 / 115.0, rel=1e-4)
    assert work["targetValueTwo"] == pytest.approx(100.0 / 105.0, rel=1e-4)
    assert work["secondaryTargetType"]["workoutTargetTypeKey"] == "swim.css.offset"
    assert work["secondaryTargetValueOne"] == 5.0


def test_cross_sport_target_validation_rejects_mismatches() -> None:
    with pytest.raises(ValidationError, match="swim_css_offset_sec"):
        WorkoutSpec(
            name="Bad Run",
            sport="running",
            steps=[
                EnduranceStepSpec(
                    kind="interval",
                    duration="5m",
                    secondary_target=TargetSpec(swim_css_offset_sec=2.0),
                )
            ],
        )

    with pytest.raises(ValidationError, match="pool_length_m"):
        WorkoutSpec(
            name="Bad Bike",
            sport="cycling",
            pool_length_m=25,
            steps=[EnduranceStepSpec(kind="interval", duration="30m")],
        )

    with pytest.raises(ValidationError, match="pace_min_per_100m"):
        WorkoutSpec(
            name="Bad Swim",
            sport="swimming",
            steps=[
                EnduranceStepSpec(
                    kind="interval",
                    distance_m=100,
                    target=TargetSpec(pace_min_per_km="4:30"),
                )
            ],
        )


def test_compile_strength_reps_zero_rest_and_timed_plank() -> None:
    spec = WorkoutSpec(
        name="Runner Strength A",
        sport="strength",
        exercises=[
            StrengthBlockSpec(
                exercise="Barbell Bench Press",
                sets=4,
                reps=8,
                rest="0m",
                weight_kg=70.0,
                description="Controlled eccentric",
            ),
            StrengthBlockSpec(
                exercise="Plank",
                sets=3,
                duration="45s",
                rest=30,
                description="Neutral spine",
            ),
        ],
    )

    compiled = compile_workout(spec)
    steps = compiled.payload["workoutSegments"][0]["workoutSteps"]
    assert len(steps) == 2

    # First block had rest=0m (2 stepOrders: group=1, exercise=2), so second block starts at 3 with no gap
    assert steps[0]["stepOrder"] == 1
    assert len(steps[0]["workoutSteps"]) == 1
    assert steps[0]["workoutSteps"][0]["weightValue"] == 70.0
    assert steps[0]["workoutSteps"][0]["weightUnit"]["unitKey"] == "kilogram"
    assert steps[1]["stepOrder"] == 3
    assert steps[1]["skipLastRestStep"] is True


def test_invalid_explicit_strength_category_rejected() -> None:
    spec = WorkoutSpec(
        name="Bad Explicit Strength",
        sport="strength",
        exercises=[StrengthBlockSpec(category="FAKE_CATEGORY", sets=3, reps=10)],
    )
    with pytest.raises(WorkoutBuildError, match="Unknown Garmin exercise category"):
        compile_workout(spec)


def test_unknown_strength_exercise_raises_helpful_error() -> None:
    spec = WorkoutSpec(
        name="Bad Strength",
        sport="strength",
        exercises=[StrengthBlockSpec(exercise="Definitely Not A Real Move XYZ", sets=3, reps=10)],
    )
    with pytest.raises(WorkoutBuildError, match="Unknown Garmin strength exercise"):
        compile_workout(spec)


def test_search_strength_exercises_clamps_empty_query() -> None:
    hits = search_exercises("lat pull", limit=10)
    assert hits
    assert any(h["category"] == "PULL_UP" for h in hits)
    assert len(search_exercises("", limit=999)) == 50
