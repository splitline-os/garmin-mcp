"""Compile canonical WorkoutSpec definitions into Garmin Connect payloads and previews."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from garminconnect import exercises as garmin_exercises
from garminconnect.workout import (
    WEIGHT_UNIT_KILOGRAM,
    BaseWorkout,
    CadenceTarget,
    ConditionType,
    CustomHeartRateTarget,
    CustomPowerTarget,
    CyclingWorkout,
    ExecutableStep,
    HeartRateZoneTarget,
    IntensityTarget,
    PaceTarget,
    PowerZoneTarget,
    RepeatGroup,
    RunningWorkout,
    SpeedTarget,
    SportType,
    StepType,
    StrengthWorkout,
    SwimCssOffsetTarget,
    SwimmingWorkout,
    TargetType,
    WorkoutSegment,
    create_repeat_group,
    create_strength_rest_step,
    speed_to_mps,
)

from .schemas import (
    CanonicalSport,
    EnduranceStepSpec,
    StrengthBlockSpec,
    TargetSpec,
    WorkoutSpec,
    parse_duration_seconds,
    parse_pace_to_seconds_per_100m,
    parse_pace_to_seconds_per_km,
)

_STEP_TYPE_META: dict[str, dict[str, Any]] = {
    "warmup": {"stepTypeId": StepType.WARMUP, "stepTypeKey": "warmup", "displayOrder": 1},
    "cooldown": {"stepTypeId": StepType.COOLDOWN, "stepTypeKey": "cooldown", "displayOrder": 2},
    "interval": {"stepTypeId": StepType.INTERVAL, "stepTypeKey": "interval", "displayOrder": 3},
    "recovery": {"stepTypeId": StepType.RECOVERY, "stepTypeKey": "recovery", "displayOrder": 4},
    "rest": {"stepTypeId": StepType.REST, "stepTypeKey": "rest", "displayOrder": 5},
}

_SPORT_META: dict[CanonicalSport, dict[str, Any]] = {
    "running": {"sportTypeId": SportType.RUNNING, "sportTypeKey": "running", "displayOrder": 1},
    "cycling": {"sportTypeId": SportType.CYCLING, "sportTypeKey": "cycling", "displayOrder": 2},
    "swimming": {"sportTypeId": SportType.SWIMMING, "sportTypeKey": "swimming", "displayOrder": 3},
    "strength": {
        "sportTypeId": SportType.STRENGTH_TRAINING,
        "sportTypeKey": "strength_training",
        "displayOrder": 5,
    },
}

_NO_TARGET = {
    "workoutTargetTypeId": TargetType.NO_TARGET,
    "workoutTargetTypeKey": "no.target",
    "displayOrder": 1,
}

_VALID_CATEGORIES: frozenset[str] = frozenset(garmin_exercises.CATEGORIES)
_VALID_EXERCISES_BY_CAT: dict[str, set[str]] = {}
for _ex in garmin_exercises.EXERCISES:
    _VALID_EXERCISES_BY_CAT.setdefault(_ex["category"], set()).add(_ex["exercise"])


class WorkoutBuildError(ValueError):
    """Raised when a workout cannot be compiled into a valid Garmin payload."""


@dataclass(frozen=True, slots=True)
class CompiledWorkout:
    """Validated Garmin payload paired with preview lines, content hash, and warnings."""

    workout_key: str
    name: str
    sport: CanonicalSport
    scheduled_date: str | None
    estimated_duration_seconds: int
    has_open_steps: bool
    payload: dict[str, Any]
    content_hash: str
    preview_lines: list[str]
    warnings: list[str]


def format_duration_human(seconds: float) -> str:
    """Format seconds as e.g. '45s', '10m', '1m30s', '1h15m'."""
    whole = round(seconds)
    if whole < 60:
        return f"{whole}s"
    hours, rem = divmod(whole, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs:
        parts.append(f"{secs}s")
    return "".join(parts)


def format_pace_mmss(sec_per_unit: float, unit: str = "km") -> str:
    """Format seconds per distance unit as MM:SS/unit."""
    whole = round(sec_per_unit)
    minutes, secs = divmod(whole, 60)
    return f"{minutes}:{secs:02d}/{unit}"


def format_distance_human(meters: float) -> str:
    """Format distance in meters."""
    if meters >= 1000 and meters % 100 == 0:
        km = meters / 1000.0
        return f"{km:g}km"
    return f"{meters:g}m"


def _compile_target(
    spec: TargetSpec,
    *,
    allow_css: bool,
    warnings: list[str],
) -> tuple[IntensityTarget | SwimCssOffsetTarget, str]:
    if spec.swim_css_offset_sec is not None:
        if not allow_css:
            raise WorkoutBuildError(
                "swim_css_offset_sec must be provided as secondary_target."
            )
        sign = "+" if spec.swim_css_offset_sec >= 0 else ""
        return (
            SwimCssOffsetTarget(offset_seconds=float(spec.swim_css_offset_sec)),
            f"CSS {sign}{spec.swim_css_offset_sec:g}s",
        )

    if spec.pace_min_per_km is not None:
        if isinstance(spec.pace_min_per_km, str):
            center = parse_pace_to_seconds_per_km(spec.pace_min_per_km)
            fast_sec = max(15.0, center - 5.0)
            slow_sec = max(fast_sec, center + 5.0)
        else:
            p1 = parse_pace_to_seconds_per_km(spec.pace_min_per_km[0])
            p2 = parse_pace_to_seconds_per_km(spec.pace_min_per_km[1])
            # Slower pace has larger sec/km and smaller m/s (lower_limit in m/s)
            slow_sec = max(p1, p2)
            fast_sec = min(p1, p2)

        if fast_sec < 150.0:
            warnings.append(
                f"Target pace {format_pace_mmss(fast_sec, 'km')} is faster than 2:30/km; verify units."
            )
        lower_mps = 1000.0 / slow_sec
        upper_mps = 1000.0 / fast_sec
        return (
            PaceTarget(lower_limit=lower_mps, upper_limit=upper_mps),
            f"{format_pace_mmss(fast_sec, 'km')}-{format_pace_mmss(slow_sec, 'km')}",
        )

    if spec.pace_min_per_100m is not None:
        if isinstance(spec.pace_min_per_100m, str):
            center = parse_pace_to_seconds_per_100m(spec.pace_min_per_100m)
            fast_sec = max(15.0, center - 3.0)
            slow_sec = max(fast_sec, center + 3.0)
        else:
            p1 = parse_pace_to_seconds_per_100m(spec.pace_min_per_100m[0])
            p2 = parse_pace_to_seconds_per_100m(spec.pace_min_per_100m[1])
            slow_sec = max(p1, p2)
            fast_sec = min(p1, p2)

        if fast_sec < 45.0:
            warnings.append(
                f"Swim pace {format_pace_mmss(fast_sec, '100m')} is faster than 0:45/100m; verify units."
            )
        lower_mps = 100.0 / slow_sec
        upper_mps = 100.0 / fast_sec
        return (
            PaceTarget(lower_limit=lower_mps, upper_limit=upper_mps),
            f"{format_pace_mmss(fast_sec, '100m')}-{format_pace_mmss(slow_sec, '100m')}",
        )

    if spec.speed_kph is not None:
        low_kph = min(spec.speed_kph[0], spec.speed_kph[1])
        high_kph = max(spec.speed_kph[0], spec.speed_kph[1])
        return (
            SpeedTarget(
                lower_limit=speed_to_mps(low_kph, "kph"),
                upper_limit=speed_to_mps(high_kph, "kph"),
            ),
            f"{low_kph:g}-{high_kph:g} km/h",
        )

    if spec.hr_zone is not None:
        return HeartRateZoneTarget(zone_number=spec.hr_zone), f"HR Z{spec.hr_zone}"

    if spec.hr_bpm is not None:
        low_hr = min(spec.hr_bpm[0], spec.hr_bpm[1])
        high_hr = max(spec.hr_bpm[0], spec.hr_bpm[1])
        if high_hr > 220 or low_hr < 40:
            warnings.append(f"HR target {low_hr}-{high_hr} bpm is outside typical range (40-220).")
        return (
            CustomHeartRateTarget(lower_limit=float(low_hr), upper_limit=float(high_hr)),
            f"{low_hr}-{high_hr} bpm",
        )

    if spec.power_zone is not None:
        return PowerZoneTarget(zone_number=spec.power_zone), f"Power Z{spec.power_zone}"

    if spec.power_watts is not None:
        low_w = min(spec.power_watts[0], spec.power_watts[1])
        high_w = max(spec.power_watts[0], spec.power_watts[1])
        return (
            CustomPowerTarget(lower_limit=float(low_w), upper_limit=float(high_w)),
            f"{low_w}-{high_w} W",
        )

    if spec.cadence_rpm is not None:
        low_cad = min(spec.cadence_rpm[0], spec.cadence_rpm[1])
        high_cad = max(spec.cadence_rpm[0], spec.cadence_rpm[1])
        return (
            CadenceTarget(lower_limit=float(low_cad), upper_limit=float(high_cad)),
            f"{low_cad}-{high_cad} rpm/spm",
        )

    raise WorkoutBuildError("TargetSpec has no recognized target field.")


def _target_fields(
    primary: IntensityTarget | None,
    secondary: IntensityTarget | SwimCssOffsetTarget | None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {"targetType": dict(_NO_TARGET)}
    if primary is not None:
        fields["targetType"] = {
            "workoutTargetTypeId": primary.target_type,
            "workoutTargetTypeKey": primary.target_type_key,
            "displayOrder": 1,
        }
        fields["targetValueOne"] = primary.lower_limit
        fields["targetValueTwo"] = primary.upper_limit
        fields["zoneNumber"] = primary.zone_number
    if secondary is not None:
        fields["secondaryTargetType"] = {
            "workoutTargetTypeId": secondary.target_type,
            "workoutTargetTypeKey": secondary.target_type_key,
            "displayOrder": 2,
        }
        fields["secondaryTargetValueOne"] = secondary.lower_limit
        fields["secondaryTargetValueTwo"] = secondary.upper_limit
        fields["secondaryZoneNumber"] = secondary.zone_number
    return fields


class _StepOrderCounter:
    def __init__(self) -> None:
        self._value = 0

    def next(self) -> int:
        self._value += 1
        return self._value


def _compile_endurance_steps(
    steps: list[EnduranceStepSpec],
    *,
    sport: CanonicalSport,
    counter: _StepOrderCounter,
    warnings: list[str],
    indent: int = 0,
) -> tuple[list[ExecutableStep | RepeatGroup], float, bool, list[str]]:
    compiled: list[ExecutableStep | RepeatGroup] = []
    est_seconds = 0.0
    has_open = False
    lines: list[str] = []
    pad = "  " * indent

    for step in steps:
        if step.kind == "repeat":
            if step.iterations is None or not step.steps:
                raise WorkoutBuildError("Repeat steps require iterations and nested steps.")
            order = counter.next()
            child_steps, child_seconds, child_open, child_lines = _compile_endurance_steps(
                step.steps,
                sport=sport,
                counter=counter,
                warnings=warnings,
                indent=indent + 1,
            )
            group = create_repeat_group(
                iterations=step.iterations,
                workout_steps=child_steps,
                step_order=order,
                skip_last_rest_step=step.skip_last_rest,
            )
            compiled.append(group)
            repeat_total = child_seconds * step.iterations
            if step.skip_last_rest and step.steps[-1].kind in {"recovery", "rest"}:
                last_step = step.steps[-1]
                if last_step.duration is not None:
                    repeat_total = max(0.0, repeat_total - parse_duration_seconds(last_step.duration))
            est_seconds += repeat_total
            has_open = has_open or child_open
            suffix = " (skip last rest)" if step.skip_last_rest else ""
            lines.append(f"{pad}{step.iterations}x Repeat{suffix}:")
            lines.extend(child_lines)
            continue

        order = counter.next()
        primary_target: IntensityTarget | None = None
        secondary_target: IntensityTarget | SwimCssOffsetTarget | None = None
        target_labels: list[str] = []

        # Promote swim_css_offset_sec to secondary target as required by Garmin Connect
        raw_primary = step.target
        raw_secondary = step.secondary_target
        if (
            raw_primary is not None
            and raw_primary.swim_css_offset_sec is not None
            and raw_secondary is None
        ):
            raw_secondary = raw_primary
            raw_primary = None

        if raw_primary is not None:
            t_obj, t_label = _compile_target(raw_primary, allow_css=False, warnings=warnings)
            if isinstance(t_obj, SwimCssOffsetTarget):
                raise WorkoutBuildError("swim_css_offset_sec must be provided as secondary_target.")
            primary_target = t_obj
            target_labels.append(t_label)
        if raw_secondary is not None:
            s_obj, s_label = _compile_target(raw_secondary, allow_css=True, warnings=warnings)
            secondary_target = s_obj
            target_labels.append(s_label)

        if step.duration is not None:
            secs = parse_duration_seconds(step.duration)
            end_condition = {
                "conditionTypeId": ConditionType.TIME,
                "conditionTypeKey": "time",
                "displayOrder": 2,
                "displayable": True,
            }
            end_val: float | None = secs
            est_seconds += secs
            cond_label = format_duration_human(secs)
        elif step.distance_m is not None:
            end_condition = {
                "conditionTypeId": ConditionType.DISTANCE,
                "conditionTypeKey": "distance",
                "displayOrder": 3,
                "displayable": True,
            }
            end_val = float(step.distance_m)
            if sport == "cycling":
                est_seconds += step.distance_m / 7.5
            elif sport == "swimming":
                est_seconds += step.distance_m / 0.85
            else:
                est_seconds += step.distance_m / 3.0
            cond_label = format_distance_human(step.distance_m)
        else:
            end_condition = {
                "conditionTypeId": ConditionType.LAP_BUTTON,
                "conditionTypeKey": "lap.button",
                "displayOrder": 1,
                "displayable": True,
            }
            end_val = None
            has_open = True
            cond_label = "Lap Button"

        executable = ExecutableStep(
            stepOrder=order,
            stepType=dict(_STEP_TYPE_META[step.kind]),
            endCondition=end_condition,
            endConditionValue=end_val,
            description=step.description,
            **_target_fields(primary_target, secondary_target),
        )
        compiled.append(executable)

        target_str = f" @ {' + '.join(target_labels)}" if target_labels else ""
        note_str = f" ({step.description})" if step.description else ""
        lines.append(f"{pad}{step.kind.capitalize()}: {cond_label}{target_str}{note_str}")

    return compiled, est_seconds, has_open, lines


def resolve_strength_exercise(block: StrengthBlockSpec) -> tuple[str, str, str]:
    """Resolve and validate a strength exercise block to (display_name, category, exercise_name)."""
    if block.category and block.category.strip():
        cat = block.category.strip().upper()
        ex = block.exercise_name.strip().upper()
        if cat not in _VALID_CATEGORIES:
            raise WorkoutBuildError(
                f"Unknown Garmin exercise category {cat!r}. Use search-strength-exercises to look up valid categories."
            )
        if ex and ex not in _VALID_EXERCISES_BY_CAT.get(cat, set()):
            raise WorkoutBuildError(
                f"Unknown Garmin exercise {ex!r} in category {cat!r}. Use search-strength-exercises to look up valid pairs."
            )
        label = block.exercise.strip() if block.exercise else (ex or cat).replace("_", " ").title()
        return label, cat, ex

    if not block.exercise:
        raise WorkoutBuildError("Strength block requires 'exercise' or 'category'.")
    query = block.exercise.strip()
    exact = garmin_exercises.resolve(query)
    if exact is not None:
        return exact["name"], exact["category"], exact["exercise"]

    matches = garmin_exercises.find(query)
    if len(matches) == 1:
        hit = matches[0]
        return hit["name"], hit["category"], hit["exercise"]

    suggestions = [f"{m['name']} ({m['category']}/{m['exercise']})" for m in matches[:6]]
    if suggestions:
        hint = "Did you mean: " + "; ".join(suggestions)
    else:
        hint = "Call search-strength-exercises to find a valid Garmin exercise name."
    raise WorkoutBuildError(f"Unknown Garmin strength exercise {query!r}. {hint}")


def _build_strength_exercise_step(
    *,
    category: str,
    step_order: int,
    exercise_name: str,
    weight_kg: float | None,
    description: str | None,
    reps: int | None = None,
    duration_seconds: float | None = None,
) -> ExecutableStep:
    """Build a Garmin strength step with weightValue in kg (working around garminconnect 0.3.x *1000 bug)."""
    extra: dict[str, Any] = {"category": category, "exerciseName": exercise_name}
    if weight_kg is not None:
        # Garmin workout-service expects weightValue directly in kg even though weightUnit carries factor=1000.0
        extra["weightValue"] = float(weight_kg)
        extra["weightUnit"] = dict(WEIGHT_UNIT_KILOGRAM)

    if reps is not None:
        end_condition: dict[str, Any] = {
            "conditionTypeId": ConditionType.REPS,
            "conditionTypeKey": "reps",
            "displayOrder": 10,
            "displayable": True,
        }
        end_val = float(reps)
    elif duration_seconds is not None:
        end_condition = {
            "conditionTypeId": ConditionType.TIME,
            "conditionTypeKey": "time",
            "displayOrder": 2,
            "displayable": True,
        }
        end_val = float(duration_seconds)
    else:
        raise WorkoutBuildError("Strength step requires reps or duration_seconds.")

    return ExecutableStep(
        stepOrder=step_order,
        stepType=dict(_STEP_TYPE_META["interval"]),
        endCondition=end_condition,
        endConditionValue=end_val,
        targetType=dict(_NO_TARGET),
        description=description,
        **extra,
    )


def _compile_strength_blocks(
    blocks: list[StrengthBlockSpec],
    *,
    counter: _StepOrderCounter,
) -> tuple[list[ExecutableStep | RepeatGroup], float, list[str]]:
    compiled: list[ExecutableStep | RepeatGroup] = []
    est_seconds = 0.0
    lines: list[str] = []

    for block in blocks:
        label, category, exercise_name = resolve_strength_exercise(block)
        rest_seconds = (
            parse_duration_seconds(block.rest, allow_zero=True)
            if block.rest is not None
            else 0.0
        )

        weight_suffix = f" @ {block.weight_kg:g}kg" if block.weight_kg is not None else ""
        rest_suffix = f", {format_duration_human(rest_seconds)} rest" if rest_seconds > 0 else ""
        note_suffix = f" ({block.description})" if block.description else ""

        if block.reps is not None:
            if block.sets == 1:
                compiled.append(
                    _build_strength_exercise_step(
                        category=category,
                        step_order=counter.next(),
                        reps=block.reps,
                        exercise_name=exercise_name,
                        weight_kg=block.weight_kg,
                        description=block.description,
                    )
                )
                est_seconds += block.reps * 4.0
            else:
                group_order = counter.next()
                ex_step = _build_strength_exercise_step(
                    category=category,
                    step_order=counter.next(),
                    reps=block.reps,
                    exercise_name=exercise_name,
                    weight_kg=block.weight_kg,
                    description=block.description,
                )
                if rest_seconds > 0:
                    rest_step = create_strength_rest_step(rest_seconds, counter.next())
                    group = create_repeat_group(
                        block.sets,
                        [ex_step, rest_step],
                        group_order,
                        skip_last_rest_step=True,
                    )
                    est_seconds += block.sets * (block.reps * 4.0) + (block.sets - 1) * rest_seconds
                else:
                    group = create_repeat_group(block.sets, [ex_step], group_order)
                    est_seconds += block.sets * (block.reps * 4.0)
                compiled.append(group)

            lines.append(
                f"{label}: {block.sets} x {block.reps} reps{weight_suffix}{rest_suffix}{note_suffix}"
            )
        else:
            if block.duration is None:
                raise WorkoutBuildError("Strength block requires reps or duration.")
            dur_sec = parse_duration_seconds(block.duration)
            if block.sets == 1:
                compiled.append(
                    _build_strength_exercise_step(
                        category=category,
                        step_order=counter.next(),
                        duration_seconds=dur_sec,
                        exercise_name=exercise_name,
                        weight_kg=block.weight_kg,
                        description=block.description,
                    )
                )
                est_seconds += dur_sec
            else:
                group_order = counter.next()
                ex_step = _build_strength_exercise_step(
                    category=category,
                    step_order=counter.next(),
                    duration_seconds=dur_sec,
                    exercise_name=exercise_name,
                    weight_kg=block.weight_kg,
                    description=block.description,
                )
                if rest_seconds > 0:
                    rest_step = create_strength_rest_step(rest_seconds, counter.next())
                    group = create_repeat_group(
                        block.sets,
                        [ex_step, rest_step],
                        group_order,
                        skip_last_rest_step=True,
                    )
                    est_seconds += block.sets * dur_sec + (block.sets - 1) * rest_seconds
                else:
                    group = create_repeat_group(block.sets, [ex_step], group_order)
                    est_seconds += block.sets * dur_sec
                compiled.append(group)

            lines.append(
                f"{label}: {block.sets} x {format_duration_human(dur_sec)}{weight_suffix}{rest_suffix}{note_suffix}"
            )

    return compiled, est_seconds, lines


def compile_workout(spec: WorkoutSpec, *, index: int = 0) -> CompiledWorkout:
    """Compile a canonical WorkoutSpec into a validated Garmin Connect JSON payload."""
    warnings: list[str] = []
    counter = _StepOrderCounter()
    has_open = False

    if spec.sport == "strength":
        if not spec.exercises:
            raise WorkoutBuildError("Strength workout requires exercises.")
        steps, est_seconds, preview_lines = _compile_strength_blocks(
            spec.exercises,
            counter=counter,
        )
    else:
        if not spec.steps:
            raise WorkoutBuildError(f"{spec.sport.capitalize()} workout requires steps.")
        steps, est_seconds, has_open, preview_lines = _compile_endurance_steps(
            spec.steps,
            sport=spec.sport,
            counter=counter,
            warnings=warnings,
        )

    est_int = max(0, round(est_seconds))
    if est_int > 6 * 3600:
        warnings.append(
            f"Estimated workout duration ({format_duration_human(est_int)}) exceeds 6 hours; verify durations."
        )
    if spec.sport == "swimming" and spec.pool_length_m is None:
        warnings.append("pool_length_m not set; Garmin will use your device default pool length.")

    segment = WorkoutSegment(
        segmentOrder=1,
        sportType=dict(_SPORT_META[spec.sport]),
        workoutSteps=steps,
    )

    workout_cls: type[BaseWorkout] = {
        "running": RunningWorkout,
        "cycling": CyclingWorkout,
        "swimming": SwimmingWorkout,
        "strength": StrengthWorkout,
    }[spec.sport]

    extra_fields: dict[str, Any] = {}
    if spec.sport == "swimming" and spec.pool_length_m is not None:
        extra_fields["poolLength"] = float(spec.pool_length_m)
        extra_fields["poolLengthUnit"] = {"unitId": 1, "unitKey": "meter", "factor": 100.0}

    model = workout_cls(
        workoutName=spec.name,
        description=spec.description,
        estimatedDurationInSecs=est_int,
        workoutSegments=[segment],
        **extra_fields,
    )
    payload = model.to_dict()

    canonical_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    content_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()[:16]

    return CompiledWorkout(
        workout_key=spec.resolved_key(index),
        name=spec.name,
        sport=spec.sport,
        scheduled_date=spec.scheduled_date,
        estimated_duration_seconds=est_int,
        has_open_steps=has_open,
        payload=payload,
        content_hash=content_hash,
        preview_lines=preview_lines,
        warnings=warnings,
    )


def search_exercises(query: str, *, limit: int = 20) -> list[dict[str, str]]:
    """Search Garmin's bundled strength exercise catalog."""
    clamped = max(1, min(limit, 50))
    cleaned = query.strip()
    if not cleaned:
        return list(garmin_exercises.EXERCISES[:clamped])
    return list(garmin_exercises.find(cleaned)[:clamped])


def exercise_catalog_counts() -> tuple[int, int]:
    """Return (exercise_count, category_count) from the installed catalog."""
    return len(garmin_exercises.EXERCISES), len(garmin_exercises.CATEGORIES)
