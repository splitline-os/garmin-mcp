"""Normalization helpers and schemas for Garmin Connect badge challenges."""

from __future__ import annotations

from typing import Any, Literal

BadgeChallengeFilter = Literal["available", "joined", "completed", "all"]

_UNIT_LABELS: dict[int, str] = {
    1: "steps",
    2: "meters",
    3: "seconds",
    4: "activities",
    5: "days",
    6: "floors",
    7: "minutes",
    8: "hours",
    9: "kilometers",
    10: "miles",
    11: "calories",
}


def _first_present(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _as_int(value: Any) -> int | None:
    num = _as_float(value)
    return round(num) if num is not None else None


def _extract_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
            return text[:10]
        return text or None
    if isinstance(value, dict):
        # Garmin occasionally returns {"date": "2026-12-01"} or similar wrappers
        nested = _first_present(value, "date", "calendarDate", "value")
        return _extract_date(nested)
    return None


def _detect_connect_plus(raw: dict[str, Any]) -> bool:
    """Detect Connect+ / premium-only badge challenges defensively across Garmin payload variants."""
    for key in (
        "requiresConnectPlus",
        "isConnectPlus",
        "connectPlusOnly",
        "isConnectPlusOnly",
        "isExclusive",
        "exclusive",
        "premiumOnly",
        "isPremium",
    ):
        val = raw.get(key)
        if isinstance(val, bool) and val:
            return True

    for key in ("subscriptionTier", "entitlement", "badgeAssocType", "challengeTier", "accessLevel"):
        val = raw.get(key)
        if isinstance(val, str) and any(
            token in val.lower() for token in ("connect+", "connect_plus", "connectplus", "premium", "paid")
        ):
            return True

    badge = raw.get("badge")
    return isinstance(badge, dict) and _detect_connect_plus(badge)


def _extract_unit(raw: dict[str, Any]) -> str | None:
    raw_unit = _first_present(
        raw,
        "badgeChallengeUnit",
        "unit",
        "unitKey",
        "targetUnit",
        "goalUnit",
        "badgeUnitKey",
    )
    if isinstance(raw_unit, str) and raw_unit.strip():
        return raw_unit.strip().lower()
    if isinstance(raw_unit, dict):
        nested = _first_present(raw_unit, "unitKey", "key", "name", "displayName")
        if isinstance(nested, str) and nested.strip():
            return nested.strip().lower()
        unit_id = _as_int(_first_present(raw_unit, "unitId", "id"))
        if unit_id is not None and unit_id in _UNIT_LABELS:
            return _UNIT_LABELS[unit_id]

    unit_id = _as_int(_first_present(raw, "badgeChallengeUnitId", "unitId", "badgeUnitId"))
    if unit_id is not None and unit_id in _UNIT_LABELS:
        return _UNIT_LABELS[unit_id]

    return None


def _extract_sport_and_category(raw: dict[str, Any]) -> tuple[str | None, str | None]:
    sport_raw = _first_present(
        raw,
        "sportTypeKey",
        "activityTypeKey",
        "badgeSportType",
        "sport",
        "activityType",
    )
    sport: str | None = None
    if isinstance(sport_raw, str) and sport_raw.strip():
        sport = sport_raw.strip().lower()
    elif isinstance(sport_raw, dict):
        key = _first_present(sport_raw, "typeKey", "sportTypeKey", "key", "name")
        if isinstance(key, str) and key.strip():
            sport = key.strip().lower()

    cat_raw = _first_present(
        raw,
        "badgeChallengeTypeName",
        "badgeCategoryName",
        "categoryName",
        "category",
        "badgeChallengeType",
        "challengeType",
    )
    category: str | None = None
    if isinstance(cat_raw, str) and cat_raw.strip():
        category = cat_raw.strip().lower()
    elif isinstance(cat_raw, dict):
        key = _first_present(cat_raw, "typeName", "key", "name")
        if isinstance(key, str) and key.strip():
            category = key.strip().lower()

    # Infer sport from category or title when Garmin omits an explicit sport key
    if sport is None:
        probe = f"{category or ''} {raw.get('badgeName') or raw.get('name') or ''}".lower()
        for candidate, keywords in (
            ("running", ("run", "running", "5k", "10k", "half marathon", "marathon", "stride")),
            ("cycling", ("cycl", "bike", "biking", "ride", "mtb", "gravel")),
            ("swimming", ("swim", "pool")),
            ("walking", ("walk", "step", "hike", "hiking")),
            ("strength", ("strength", "yoga", "pilates", "fitness", "workout")),
        ):
            if any(kw in probe for kw in keywords):
                sport = candidate
                break

    return sport, category


def normalize_badge_challenge(
    raw: dict[str, Any],
    *,
    default_status: Literal["available", "joined", "completed"] = "available",
) -> dict[str, Any]:
    """Normalize a raw Garmin badgechallenge-service payload into clean coach-ready fields."""
    uuid = str(_first_present(raw, "uuid", "badgeChallengeUuid", "challengeUuid", "id") or "").strip()
    name = str(
        _first_present(raw, "badgeName", "name", "challengeName", "badgeChallengeName") or "Unnamed Challenge"
    ).strip()
    start_date = _extract_date(_first_present(raw, "startDate", "badgeChallengeStartDate", "beginDate"))
    end_date = _extract_date(_first_present(raw, "endDate", "badgeChallengeEndDate", "finishDate"))

    sport, category = _extract_sport_and_category(raw)
    unit = _extract_unit(raw)

    target_value = _as_float(
        _first_present(raw, "badgeTargetValue", "targetValue", "goalValue", "badgeGoalValue", "target")
    )
    current_progress = _as_float(
        _first_present(raw, "badgeProgressValue", "currentProgress", "progressValue", "progress", "userProgress")
    )

    progress_pct: float | None = None
    remaining_value: float | None = None
    if target_value is not None and target_value > 0:
        cur = current_progress if current_progress is not None else 0.0
        progress_pct = round(min(100.0, max(0.0, (cur / target_value) * 100.0)), 1)
        remaining_value = round(max(0.0, target_value - cur), 2)

    points = _as_int(_first_present(raw, "badgePoints", "points"))
    raw_joined = _first_present(raw, "userJoined", "joined", "optedIn")
    user_joined = (
        bool(raw_joined)
        if isinstance(raw_joined, bool)
        else default_status in {"joined", "completed"}
    )

    completed_flag = bool(_first_present(raw, "completed", "isCompleted", "badgeEarnedDate"))
    if default_status == "completed" or completed_flag or (progress_pct is not None and progress_pct >= 100.0 and user_joined):
        status: Literal["available", "joined", "completed"] = "completed"
    elif user_joined or default_status == "joined":
        status = "joined"
    else:
        status = "available"

    return {
        "uuid": uuid,
        "name": name,
        "description": _first_present(raw, "badgeDescription", "description", "badgeChallengeDescription"),
        "start_date": start_date,
        "end_date": end_date,
        "sport": sport,
        "category": category,
        "target_value": round(target_value, 2) if target_value is not None else None,
        "unit": unit,
        "current_progress": round(current_progress, 2) if current_progress is not None else None,
        "progress_pct": progress_pct,
        "remaining_value": remaining_value,
        "points": points,
        "user_joined": user_joined,
        "status": status,
        "requires_connect_plus": _detect_connect_plus(raw),
    }


def extract_challenge_rows(payload: Any) -> list[dict[str, Any]]:
    """Unwrap list or dict-wrapped Garmin badge challenge responses safely."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("badgeChallengeList", "badgeChallenges", "challenges", "items", "results"):
            nested = payload.get(key)
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
    return []
