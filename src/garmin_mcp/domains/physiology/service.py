"""Garmin Connect running physiology snapshot and guarded HR-zone updates."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from ...config import Settings
from ...db import StateStore
from ...garmin.client import GarminApiError, GarminGateway, GarminNotFoundError
from .. import WriteBlockedError

TrainingMethod = Literal["HR_MAX", "HR_RESERVE", "LACTATE_THRESHOLD"]


def _format_pace_min_per_km(speed_mps: float | None) -> str | None:
    if speed_mps is None or speed_mps <= 0:
        return None
    sec_per_km = round(1000.0 / speed_mps)
    mins, secs = divmod(sec_per_km, 60)
    return f"{mins}:{secs:02d}"


def _format_hms(seconds: int | float | None) -> str | None:
    if seconds is None or seconds <= 0:
        return None
    total = round(seconds)
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def _as_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int | float):
        return float(val)
    return None


def _as_int(val: Any) -> int | None:
    num = _as_float(val)
    return round(num) if num is not None else None


def _normalize_lactate_threshold(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    sh = raw.get("speed_and_heart_rate")
    sh_dict = sh if isinstance(sh, dict) else raw
    pw = raw.get("power")
    pw_dict = pw if isinstance(pw, dict) else {}

    # Garmin returns LT speed in m/s or occasionally 0.1 m/s (~0.35 -> 3.5 m/s)
    raw_speed = _as_float(sh_dict.get("speed"))
    speed_mps = raw_speed * 10.0 if (raw_speed is not None and 0 < raw_speed < 1.0) else raw_speed

    hr = _as_int(sh_dict.get("heartRate"))
    ftp_w = _as_float(pw_dict.get("functionalThresholdPower") or pw_dict.get("power"))
    w_per_kg = _as_float(pw_dict.get("powerToWeight"))
    cal_date = sh_dict.get("calendarDate") or pw_dict.get("calendarDate")

    if hr is None and speed_mps is None and ftp_w is None:
        return None

    return {
        "calendar_date": cal_date,
        "lactate_threshold_hr": hr,
        "lactate_threshold_speed_mps": round(speed_mps, 3) if speed_mps is not None else None,
        "lactate_threshold_pace_min_per_km": _format_pace_min_per_km(speed_mps),
        "running_threshold_power_w": round(ftp_w, 1) if ftp_w is not None else None,
        "running_power_to_weight_w_kg": round(w_per_kg, 2) if w_per_kg is not None else None,
    }


def _normalize_race_predictions(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, list) and raw:
        raw = raw[-1]
    if not isinstance(raw, dict) or not raw:
        return None

    entries: dict[str, Any] = {}
    for key, label in (
        ("time5K", "5k"),
        ("time10K", "10k"),
        ("timeHalfMarathon", "half_marathon"),
        ("timeMarathon", "marathon"),
    ):
        secs = _as_int(raw.get(key))
        if secs is not None and secs > 0:
            entries[label] = {"seconds": secs, "formatted": _format_hms(secs)}

    if not entries:
        return None

    return {
        "calendar_date": raw.get("calendarDate"),
        "predictions": entries,
    }


def _normalize_hr_zone_row(raw: dict[str, Any]) -> dict[str, Any]:
    max_hr = _as_int(raw.get("maxHeartRateUsed"))
    z1 = _as_int(raw.get("zone1Floor"))
    z2 = _as_int(raw.get("zone2Floor"))
    z3 = _as_int(raw.get("zone3Floor"))
    z4 = _as_int(raw.get("zone4Floor"))
    z5 = _as_int(raw.get("zone5Floor"))
    return {
        "sport": str(raw.get("sport") or "DEFAULT"),
        "training_method": raw.get("trainingMethod"),
        "max_hr": max_hr,
        "resting_hr": _as_int(raw.get("restingHeartRateUsed")),
        "lactate_threshold_hr": _as_int(raw.get("lactateThresholdHeartRateUsed")),
        "zones": [
            {"zone": 1, "min_hr": z1, "max_hr": (z2 - 1) if z2 is not None else None},
            {"zone": 2, "min_hr": z2, "max_hr": (z3 - 1) if z3 is not None else None},
            {"zone": 3, "min_hr": z3, "max_hr": (z4 - 1) if z4 is not None else None},
            {"zone": 4, "min_hr": z4, "max_hr": (z5 - 1) if z5 is not None else None},
            {"zone": 5, "min_hr": z5, "max_hr": max_hr},
        ],
    }


class PhysiologyService:
    """Aggregates Garmin Connect running-coach physiology metrics and manages HR zones."""

    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        gateway: GarminGateway,
    ) -> None:
        self._settings = settings
        self._store = store
        self._gateway = gateway

    async def running_physiology(
        self,
        *,
        cdate: str | None = None,
        include_trends: bool = False,
        trend_days: int = 28,
    ) -> dict[str, Any]:
        target_date = cdate.strip() if cdate and cdate.strip() else await self._gateway.today_date()
        end_d = date.fromisoformat(target_date)
        capped_days = max(7, min(trend_days, 180))
        start_iso = (end_d - timedelta(days=capped_days - 1)).isoformat()

        unavailable: dict[str, str] = {}

        async def _safe(section: str, coro: Any) -> Any:
            try:
                return await coro
            except GarminNotFoundError:
                unavailable[section] = "Not available for this account/device"
                return None
            except GarminApiError as exc:
                unavailable[section] = str(exc)
                return None

        lt_raw = await _safe("lactate_threshold", self._gateway.get_lactate_threshold(latest=True))
        race_raw = await _safe("race_predictions", self._gateway.get_race_predictions())
        status_raw = await _safe("training_status", self._gateway.get_training_status(target_date))
        load_bal_raw = await _safe("load_balance_4w", self._gateway.get_training_load_balance(target_date))
        readiness_raw = await _safe("morning_readiness", self._gateway.get_morning_training_readiness(target_date))
        tolerance_raw = await _safe(
            "running_tolerance",
            self._gateway.get_running_tolerance(start_iso, target_date, aggregation="weekly"),
        )
        economy_raw = await _safe("running_economy", self._gateway.get_running_economy(target_date))
        hill_raw = await _safe("hill_score", self._gateway.get_hill_score(target_date))
        endurance_raw = await _safe("endurance_score", self._gateway.get_endurance_score(target_date))
        acclim_raw = await _safe("heat_altitude_acclimation", self._gateway.get_heat_altitude_acclimation(target_date))

        trends: dict[str, Any] | None = None
        if include_trends:
            race_trend = await _safe(
                "race_predictions_trend",
                self._gateway.get_race_predictions(
                    start_date=start_iso,
                    end_date=target_date,
                    period_type="daily",
                ),
            )
            lt_trend = await _safe(
                "lactate_threshold_trend",
                self._gateway.get_lactate_threshold(
                    latest=False,
                    start_date=start_iso,
                    end_date=target_date,
                    aggregation="weekly",
                ),
            )
            hill_trend = await _safe(
                "hill_score_trend",
                self._gateway.get_hill_score(start_iso, target_date),
            )
            endurance_trend = await _safe(
                "endurance_score_trend",
                self._gateway.get_endurance_score(start_iso, target_date, aggregation="weekly"),
            )
            trends = {
                "from": start_iso,
                "to": target_date,
                "race_predictions": race_trend,
                "lactate_threshold": lt_trend,
                "hill_score": hill_trend,
                "endurance_score": endurance_trend,
            }

        return {
            "date": target_date,
            "lactate_threshold": _normalize_lactate_threshold(lt_raw),
            "race_predictions": _normalize_race_predictions(race_raw),
            "training_status": status_raw or None,
            "load_balance_4w": load_bal_raw or None,
            "morning_readiness": readiness_raw or None,
            "running_tolerance": tolerance_raw or None,
            "running_economy": economy_raw or None,
            "hill_score": hill_raw or None,
            "endurance_score": endurance_raw or None,
            "heat_altitude_acclimation": acclim_raw or None,
            "trends": trends,
            "unavailable_sections": unavailable,
        }

    async def get_heart_rate_zones(self) -> dict[str, Any]:
        raw = await self._gateway.get_heart_rate_zones()
        rows = [_normalize_hr_zone_row(item) for item in raw if isinstance(item, dict)]
        return {
            "count": len(rows),
            "sports": rows,
        }

    async def update_heart_rate_zones(
        self,
        *,
        sport: str,
        training_method: TrainingMethod | None = None,
        max_hr: int | None = None,
        resting_hr: int | None = None,
        lactate_threshold_hr: int | None = None,
        zone1_floor: int | None = None,
        zone2_floor: int | None = None,
        zone3_floor: int | None = None,
        zone4_floor: int | None = None,
        zone5_floor: int | None = None,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        sport_key = sport.strip().upper()
        if not sport_key:
            raise ValueError("sport must be a non-empty Garmin zone sport key (e.g. RUNNING, CYCLING, DEFAULT).")

        existing_list = await self._gateway.get_heart_rate_zones()
        current = next(
            (dict(z) for z in existing_list if isinstance(z, dict) and str(z.get("sport", "")).upper() == sport_key),
            None,
        )
        if current is None:
            available = sorted(str(z.get("sport")) for z in existing_list if isinstance(z, dict) and z.get("sport"))
            raise LookupError(f"HR zone config for sport {sport_key!r} not found. Available: {available}")

        updated = dict(current)
        field_updates: dict[str, Any] = {
            "trainingMethod": training_method,
            "maxHeartRateUsed": max_hr,
            "restingHeartRateUsed": resting_hr,
            "lactateThresholdHeartRateUsed": lactate_threshold_hr,
            "zone1Floor": zone1_floor,
            "zone2Floor": zone2_floor,
            "zone3Floor": zone3_floor,
            "zone4Floor": zone4_floor,
            "zone5Floor": zone5_floor,
        }
        changed_fields: list[str] = []
        for garmin_key, new_val in field_updates.items():
            if new_val is not None and updated.get(garmin_key) != new_val:
                updated[garmin_key] = new_val
                changed_fields.append(garmin_key)

        # Validate strictly ascending zone floors if all 5 are present
        floors = [_as_int(updated.get(f"zone{i}Floor")) for i in range(1, 6)]
        if all(f is not None for f in floors):
            concrete = [int(f) for f in floors if f is not None]
            if any(concrete[i] >= concrete[i + 1] for i in range(4)):
                raise ValueError(f"HR zone floors must be strictly ascending, got {concrete}.")
            eff_max = _as_int(updated.get("maxHeartRateUsed"))
            if eff_max is not None and concrete[-1] >= eff_max:
                raise ValueError(f"zone5_floor ({concrete[-1]}) must be below max_hr ({eff_max}).")

        before_norm = _normalize_hr_zone_row(current)
        after_norm = _normalize_hr_zone_row(updated)

        if not confirm:
            return {
                "dry_run": True,
                "sport": sport_key,
                "changed_fields": changed_fields,
                "before": before_norm,
                "after": after_norm,
                "next_step": f"Re-call update-heart-rate-zones for {sport_key} with confirm=True after athlete approval.",
            }

        await self._gateway.update_heart_rate_zones([updated])
        self._store.log_audit(
            source=source,
            action="update_heart_rate_zones",
            summary=f"Updated {sport_key} heart rate zones ({', '.join(changed_fields) or 'no-op'})",
            details={"sport": sport_key, "before": before_norm, "after": after_norm},
        )
        return {
            "dry_run": False,
            "updated": True,
            "sport": sport_key,
            "changed_fields": changed_fields,
            "before": before_norm,
            "after": after_norm,
        }
