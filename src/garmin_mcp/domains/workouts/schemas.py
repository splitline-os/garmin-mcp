"""Pydantic schemas for structured workouts and multi-week training plans."""

from __future__ import annotations

import math
import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

CanonicalSport = Literal["running", "cycling", "swimming", "strength"]
EnduranceStepKind = Literal["warmup", "interval", "recovery", "rest", "cooldown", "repeat"]

_MAX_REPEAT_DEPTH = 2
_MAX_TOTAL_STEPS = 100

_SPORT_ALIASES: dict[str, CanonicalSport] = {
    "run": "running",
    "running": "running",
    "trail_running": "running",
    "bike": "cycling",
    "biking": "cycling",
    "cycling": "cycling",
    "ride": "cycling",
    "swim": "swimming",
    "swimming": "swimming",
    "lap_swimming": "swimming",
    "strength": "strength",
    "strength_training": "strength",
    "weights": "strength",
}

_DURATION_PART_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(hours|hour|hrs|hr|h|minutes|minute|mins|min|m|seconds|second|secs|sec|s)(?=$|\s|\d)",
    re.IGNORECASE,
)
_PACE_RE = re.compile(r"^(\d{1,2}):(\d{2})(?:\s*/?\s*(km|mi|100m))?$", re.IGNORECASE)


def normalize_sport(raw: str) -> CanonicalSport:
    """Normalize common sport aliases to a canonical workout sport."""
    key = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if key in _SPORT_ALIASES:
        return _SPORT_ALIASES[key]
    raise ValueError(
        f"Unsupported sport {raw!r}. Supported sports: running, cycling, swimming, strength."
    )


def _check_finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name} must be a finite number.")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite (not NaN or Inf).")
    return num


def parse_duration_seconds(value: int | float | str, *, allow_zero: bool = False) -> float:
    """Parse durations like 300, '10m', '1m30s', '45s', '1h15m', or '05:30' into seconds."""
    if isinstance(value, bool):
        raise ValueError("Duration must be a number or duration string, not a boolean.")
    if isinstance(value, int | float):
        seconds = _check_finite_number(value, "duration")
        if seconds < 0 or (not allow_zero and seconds == 0):
            raise ValueError("Duration must be >= 0 seconds." if allow_zero else "Duration must be > 0 seconds.")
        return seconds

    text = value.strip()
    if not text:
        raise ValueError("Duration string cannot be empty.")

    try:
        numeric = _check_finite_number(float(text), "duration")
    except ValueError:
        pass
    else:
        if numeric < 0 or (not allow_zero and numeric == 0):
            raise ValueError("Duration must be >= 0 seconds." if allow_zero else "Duration must be > 0 seconds.")
        return numeric

    if ":" in text and not any(ch.isalpha() for ch in text):
        parts = text.split(":")
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            total = int(parts[0]) * 60 + int(parts[1])
            if total < 0 or (not allow_zero and total == 0):
                raise ValueError("Duration must be > 0 seconds.")
            return float(total)
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            total = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            if total < 0 or (not allow_zero and total == 0):
                raise ValueError("Duration must be > 0 seconds.")
            return float(total)

    matches = list(_DURATION_PART_RE.finditer(text))
    if not matches:
        raise ValueError(
            f"Could not parse duration {value!r}. Use seconds (e.g. 600) or strings like '10m', '1m30s', '45s'."
        )
    consumed = "".join(m.group(0) for m in matches)
    if re.sub(r"\s+", "", consumed) != re.sub(r"\s+", "", text):
        raise ValueError(f"Unrecognized characters in duration {value!r}.")

    total_seconds = 0.0
    for match in matches:
        amount = float(match.group(1))
        unit = match.group(2).lower()
        if unit.startswith("h"):
            total_seconds += amount * 3600.0
        elif unit.startswith("m"):
            total_seconds += amount * 60.0
        else:
            total_seconds += amount

    if total_seconds < 0 or (not allow_zero and total_seconds == 0):
        raise ValueError("Duration must be >= 0 seconds." if allow_zero else "Duration must be > 0 seconds.")
    return total_seconds


def parse_pace_to_seconds_per_km(raw: str) -> float:
    """Parse a running pace string like '5:10', '5:10/km', or '8:00/mi' into seconds per km."""
    match = _PACE_RE.match(raw.strip())
    if not match:
        raise ValueError(f"Invalid pace {raw!r}. Use 'MM:SS' (min/km), e.g. '4:45' or '5:10/km'.")
    minutes = int(match.group(1))
    seconds = int(match.group(2))
    unit = (match.group(3) or "km").lower()
    if unit == "100m":
        raise ValueError("Use 'pace_min_per_100m' for /100m swim paces.")
    if seconds >= 60:
        raise ValueError(f"Invalid seconds in pace {raw!r}: must be 00-59.")
    total_sec = minutes * 60 + seconds
    if total_sec <= 0:
        raise ValueError(f"Pace {raw!r} must be > 0.")
    if unit == "mi":
        return total_sec / 1.609344
    return float(total_sec)


def parse_pace_to_seconds_per_100m(raw: str) -> float:
    """Parse a swim pace string like '1:50' or '1:50/100m' into seconds per 100m."""
    match = _PACE_RE.match(raw.strip())
    if not match:
        raise ValueError(f"Invalid swim pace {raw!r}. Use 'MM:SS' (min/100m), e.g. '1:50'.")
    minutes = int(match.group(1))
    seconds = int(match.group(2))
    unit = (match.group(3) or "100m").lower()
    if unit not in {"100m"}:
        raise ValueError(f"Swim pace {raw!r} must be per 100m, e.g. '1:50' or '1:50/100m'.")
    if seconds >= 60:
        raise ValueError(f"Invalid seconds in pace {raw!r}: must be 00-59.")
    total_sec = minutes * 60 + seconds
    if total_sec <= 0:
        raise ValueError(f"Swim pace {raw!r} must be > 0.")
    return float(total_sec)


def slugify(text: str) -> str:
    """Create a lowercase ASCII slug."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return cleaned[:64] or "item"


class TargetSpec(BaseModel):
    """Intensity target for an endurance workout step. Specify exactly one target kind."""

    pace_min_per_km: str | tuple[str, str] | list[str] | None = Field(
        default=None,
        description="Running pace in min/km, e.g. '4:50' (auto +/-5s band) or ['5:05', '4:50'].",
    )
    pace_min_per_100m: str | tuple[str, str] | list[str] | None = Field(
        default=None,
        description="Swimming pace in min/100m, e.g. '1:50' or ['1:55', '1:45'].",
    )
    speed_kph: tuple[float, float] | list[float] | None = Field(
        default=None,
        description="Speed range in km/h, e.g. [28, 32].",
    )
    hr_zone: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="Garmin heart rate zone (1-5).",
    )
    hr_bpm: tuple[int, int] | list[int] | None = Field(
        default=None,
        description="Custom heart rate range in bpm, e.g. [138, 152].",
    )
    power_zone: int | None = Field(
        default=None,
        ge=1,
        le=7,
        description="Garmin power zone (1-7).",
    )
    power_watts: tuple[int, int] | list[int] | None = Field(
        default=None,
        description="Custom power range in watts, e.g. [220, 250].",
    )
    cadence_rpm: tuple[int, int] | list[int] | None = Field(
        default=None,
        description="Cadence range in rpm (cycling) or spm (running), e.g. [85, 95] or [175, 185].",
    )
    swim_css_offset_sec: float | None = Field(
        default=None,
        description="Swimming Critical Swim Speed signed offset in seconds (+ slower, - faster).",
    )

    @model_validator(mode="after")
    def _validate_single_target(self) -> TargetSpec:
        fields = [
            "pace_min_per_km",
            "pace_min_per_100m",
            "speed_kph",
            "hr_zone",
            "hr_bpm",
            "power_zone",
            "power_watts",
            "cadence_rpm",
            "swim_css_offset_sec",
        ]
        present = [name for name in fields if getattr(self, name) is not None]
        if len(present) != 1:
            raise ValueError(
                f"TargetSpec must specify exactly one target type; got {present or 'none'}."
            )
        if self.swim_css_offset_sec is not None:
            _check_finite_number(self.swim_css_offset_sec, "swim_css_offset_sec")
        for pair_field in ("speed_kph", "hr_bpm", "power_watts", "cadence_rpm"):
            val = getattr(self, pair_field)
            if val is not None:
                if len(val) != 2:
                    raise ValueError(f"{pair_field} must have exactly 2 values [low, high].")
                low = _check_finite_number(val[0], pair_field)
                high = _check_finite_number(val[1], pair_field)
                if low <= 0 or high <= 0:
                    raise ValueError(f"{pair_field} values must be positive.")
        if isinstance(self.pace_min_per_km, list | tuple) and len(self.pace_min_per_km) != 2:
            raise ValueError("pace_min_per_km range must have exactly 2 pace strings [slow, fast].")
        if isinstance(self.pace_min_per_100m, list | tuple) and len(self.pace_min_per_100m) != 2:
            raise ValueError("pace_min_per_100m range must have exactly 2 pace strings [slow, fast].")
        return self


class EnduranceStepSpec(BaseModel):
    """One step or repeat block in a running, cycling, or swimming workout."""

    kind: EnduranceStepKind = Field(
        description="Step kind: warmup, interval, recovery, rest, cooldown, or repeat."
    )
    duration: int | float | str | None = Field(
        default=None,
        description="Step duration as seconds or string ('10m', '1m30s', '45s').",
    )
    distance_m: float | None = Field(
        default=None,
        gt=0,
        description="Step distance in meters (e.g. 800 for an 800m interval).",
    )
    lap_button: bool = Field(
        default=False,
        description="End step manually when the athlete presses the lap button.",
    )
    target: TargetSpec | None = Field(default=None, description="Primary intensity target.")
    secondary_target: TargetSpec | None = Field(
        default=None,
        description="Optional secondary target (e.g. cadence alongside power, or swim CSS offset).",
    )
    description: str | None = Field(
        default=None,
        max_length=250,
        description="Short coaching cue displayed on the watch.",
    )
    iterations: int | None = Field(
        default=None,
        ge=1,
        le=100,
        description="Number of repetitions (required when kind='repeat').",
    )
    steps: list[EnduranceStepSpec] | None = Field(
        default=None,
        description="Nested steps (required when kind='repeat').",
    )
    skip_last_rest: bool | None = Field(
        default=None,
        description="Skip the trailing recovery/rest step on the final repeat.",
    )

    @model_validator(mode="after")
    def _validate_step(self) -> EnduranceStepSpec:
        if self.kind == "repeat":
            if self.iterations is None or not self.steps:
                raise ValueError("Repeat steps require both 'iterations' (>=1) and non-empty 'steps'.")
            if self.duration is not None or self.distance_m is not None or self.lap_button:
                raise ValueError("Repeat steps cannot specify duration, distance_m, or lap_button.")
            if self.target is not None or self.secondary_target is not None or self.description is not None:
                raise ValueError("Repeat steps cannot specify target, secondary_target, or description.")
            return self

        if self.iterations is not None or self.steps is not None or self.skip_last_rest is not None:
            raise ValueError(
                f"Non-repeat step '{self.kind}' cannot specify iterations, steps, or skip_last_rest."
            )

        if self.distance_m is not None:
            _check_finite_number(self.distance_m, "distance_m")

        end_conditions = sum(
            [
                self.duration is not None,
                self.distance_m is not None,
                bool(self.lap_button),
            ]
        )
        if end_conditions != 1:
            raise ValueError(
                f"Step '{self.kind}' must specify exactly one end condition: duration, distance_m, or lap_button=true."
            )
        if self.duration is not None:
            parse_duration_seconds(self.duration)
        return self


EnduranceStepSpec.model_rebuild()


class StrengthBlockSpec(BaseModel):
    """One exercise (single set or multi-set block) in a strength workout."""

    exercise: str | None = Field(
        default=None,
        description="Exercise display name resolved against Garmin's catalog (e.g. 'Barbell Bench Press', 'Plank').",
    )
    category: str | None = Field(
        default=None,
        description="Explicit Garmin exercise category (e.g. 'BENCH_PRESS') if not using 'exercise'.",
    )
    exercise_name: str = Field(
        default="",
        description="Optional Garmin exercise enum name paired with 'category' (e.g. 'BARBELL_BENCH_PRESS').",
    )
    sets: int = Field(default=3, ge=1, le=30, description="Number of sets.")
    reps: int | None = Field(default=None, ge=1, le=200, description="Repetitions per set.")
    duration: int | float | str | None = Field(
        default=None,
        description="Timed set duration (e.g. '45s' for planks/carries) instead of reps.",
    )
    rest: int | float | str | None = Field(
        default=60,
        description="Rest between sets in seconds or duration string (e.g. '90s', '2m'). Set 0 for no rest.",
    )
    weight_kg: float | None = Field(default=None, gt=0, description="Optional target load in kg.")
    description: str | None = Field(
        default=None,
        max_length=250,
        description="Optional form cue or tempo note.",
    )

    @model_validator(mode="after")
    def _validate_strength_block(self) -> StrengthBlockSpec:
        if not (self.exercise and self.exercise.strip()) and not (self.category and self.category.strip()):
            raise ValueError("Strength block requires either 'exercise' name or explicit 'category'.")
        if self.weight_kg is not None:
            _check_finite_number(self.weight_kg, "weight_kg")
        has_reps = self.reps is not None
        has_duration = self.duration is not None
        if has_reps == has_duration:
            raise ValueError("Strength block must specify exactly one of 'reps' or 'duration'.")
        if self.duration is not None:
            parse_duration_seconds(self.duration)
        if self.rest is not None:
            parse_duration_seconds(self.rest, allow_zero=True)
        return self


def _validate_endurance_tree(
    steps: list[EnduranceStepSpec],
    *,
    sport: CanonicalSport,
    depth: int = 0,
) -> int:
    total = 0
    for step in steps:
        total += 1
        if step.kind == "repeat":
            if depth >= _MAX_REPEAT_DEPTH:
                raise ValueError(f"Repeat groups cannot be nested deeper than {_MAX_REPEAT_DEPTH} levels.")
            if step.steps is not None:
                total += _validate_endurance_tree(step.steps, sport=sport, depth=depth + 1)
            continue

        for label, target in (("target", step.target), ("secondary_target", step.secondary_target)):
            if target is None:
                continue
            if target.swim_css_offset_sec is not None and sport != "swimming":
                raise ValueError(f"{label}.swim_css_offset_sec is only supported for swimming workouts.")
            if target.pace_min_per_100m is not None and sport != "swimming":
                raise ValueError(f"{label}.pace_min_per_100m is only supported for swimming workouts.")
            if target.pace_min_per_km is not None and sport == "swimming":
                raise ValueError("Use pace_min_per_100m or swim_css_offset_sec for swimming workouts.")
            if (target.power_zone is not None or target.power_watts is not None) and sport == "swimming":
                raise ValueError(f"{label} power targets are not supported for swimming workouts.")
    return total


class WorkoutSpec(BaseModel):
    """Canonical structured workout specification."""

    key: str | None = Field(
        default=None,
        max_length=80,
        description="Stable identifier within a plan for idempotent edits (e.g. 'w1-tue-tempo').",
    )
    name: str = Field(min_length=1, max_length=120, description="Workout title shown on Garmin Connect.")
    sport: CanonicalSport = Field(description="One of: running, cycling, swimming, strength.")
    scheduled_date: str | None = Field(
        default=None,
        description="Optional calendar date in YYYY-MM-DD format.",
    )
    description: str | None = Field(
        default=None,
        max_length=500,
        description="Optional workout description or coaching notes.",
    )
    steps: list[EnduranceStepSpec] | None = Field(
        default=None,
        description="Structured steps for running, cycling, or swimming workouts.",
    )
    exercises: list[StrengthBlockSpec] | None = Field(
        default=None,
        description="Exercise blocks for strength workouts.",
    )
    pool_length_m: float | None = Field(
        default=None,
        gt=0,
        le=100,
        description="Optional pool length in meters for swimming workouts (e.g. 25 or 50).",
    )

    @field_validator("sport", mode="before")
    @classmethod
    def _coerce_sport(cls, value: Any) -> CanonicalSport:
        if not isinstance(value, str):
            raise ValueError("sport must be a string.")
        return normalize_sport(value)

    @field_validator("scheduled_date")
    @classmethod
    def _validate_date(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        try:
            parsed = date.fromisoformat(value.strip())
        except ValueError as exc:
            raise ValueError(f"scheduled_date must be YYYY-MM-DD; got {value!r}.") from exc
        return parsed.isoformat()

    @model_validator(mode="after")
    def _validate_body(self) -> WorkoutSpec:
        if self.pool_length_m is not None:
            _check_finite_number(self.pool_length_m, "pool_length_m")
            if self.sport != "swimming":
                raise ValueError("pool_length_m is only valid for swimming workouts.")

        if self.sport == "strength":
            if not self.exercises:
                raise ValueError("Strength workouts require a non-empty 'exercises' list.")
            if self.steps:
                raise ValueError("Strength workouts use 'exercises', not 'steps'.")
            if len(self.exercises) > 50:
                raise ValueError("Strength workouts support at most 50 exercise blocks.")
        else:
            if not self.steps:
                raise ValueError(f"{self.sport.capitalize()} workouts require a non-empty 'steps' list.")
            if self.exercises:
                raise ValueError(f"{self.sport.capitalize()} workouts use 'steps', not 'exercises'.")
            total_steps = _validate_endurance_tree(self.steps, sport=self.sport)
            if total_steps > _MAX_TOTAL_STEPS:
                raise ValueError(f"Workout exceeds maximum of {_MAX_TOTAL_STEPS} steps (got {total_steps}).")
        return self

    def resolved_key(self, index: int) -> str:
        """Return a stable workout key within a plan."""
        if self.key and self.key.strip():
            return slugify(self.key)
        base = slugify(self.name)
        if self.scheduled_date:
            return f"{self.scheduled_date}-{base}"[:80]
        return f"item-{index + 1}-{base}"[:80]


class PlanSpec(BaseModel):
    """A single workout or multi-week training plan staged for Garmin Connect."""

    plan_id: int | None = Field(
        default=None,
        description="Existing local plan ID to revise (used by update-staged-plan).",
    )
    slug: str | None = Field(
        default=None,
        max_length=80,
        description="Stable plan identifier (auto-derived from name if omitted).",
    )
    name: str = Field(min_length=1, max_length=120, description="Training plan name.")
    description: str | None = Field(
        default=None,
        max_length=1000,
        description="Plan summary, target race, or coaching rationale.",
    )
    workouts: list[WorkoutSpec] = Field(
        min_length=1,
        max_length=100,
        description="Ordered list of workouts in the plan.",
    )

    @model_validator(mode="after")
    def _validate_unique_keys(self) -> PlanSpec:
        seen: set[str] = set()
        for idx, workout in enumerate(self.workouts):
            key = workout.resolved_key(idx)
            if key in seen:
                raise ValueError(
                    f"Duplicate workout key {key!r}. Provide distinct 'key' values when scheduling similarly named workouts."
                )
            seen.add(key)
        return self

    def resolved_slug(self) -> str:
        return slugify(self.slug or self.name)
