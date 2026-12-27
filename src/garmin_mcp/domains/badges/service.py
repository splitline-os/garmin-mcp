"""Garmin Connect badge challenge discovery, progress tracking, and guarded opt-in/out."""

from __future__ import annotations

from typing import Any

from ...config import Settings
from ...db import StateStore
from ...garmin.client import GarminApiError, GarminGateway, GarminNotFoundError
from .. import WriteBlockedError
from .schemas import BadgeChallengeFilter, extract_challenge_rows, normalize_badge_challenge


class BadgeService:
    """Orchestrates badge challenge reads and two-step guarded enrollment."""

    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        gateway: GarminGateway,
    ) -> None:
        self._settings = settings
        self._store = store
        self._gateway = gateway

    async def list_challenges(
        self,
        *,
        status: BadgeChallengeFilter = "all",
        sport: str | None = None,
        include_connect_plus: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        capped_limit = max(1, min(limit, 100))
        by_uuid: dict[str, dict[str, Any]] = {}
        ordered: list[dict[str, Any]] = []

        def _merge(items: list[dict[str, Any]], default_status: str) -> None:
            for raw in items:
                norm = normalize_badge_challenge(raw, default_status=default_status)  # type: ignore[arg-type]
                key = norm["uuid"] or f"idx-{len(ordered)}"
                existing = by_uuid.get(key)
                if existing is None:
                    by_uuid[key] = norm
                    ordered.append(norm)
                else:
                    # Prefer joined/completed progress details over available stub
                    if norm["status"] in {"joined", "completed"} and existing["status"] == "available":
                        existing.update({k: v for k, v in norm.items() if v is not None})
                    elif norm["current_progress"] is not None and existing["current_progress"] is None:
                        existing["current_progress"] = norm["current_progress"]
                        existing["progress_pct"] = norm["progress_pct"]
                        existing["remaining_value"] = norm["remaining_value"]

        if status in {"available", "all"}:
            avail_raw = await self._gateway.list_available_badge_challenges(start=1, limit=capped_limit)
            _merge(extract_challenge_rows(avail_raw), "available")

        if status in {"joined", "all"}:
            joined_raw = await self._gateway.list_non_completed_badge_challenges(start=1, limit=capped_limit)
            _merge(extract_challenge_rows(joined_raw), "joined")

        if status == "completed":
            comp_raw = await self._gateway.list_completed_badge_challenges(start=1, limit=capped_limit)
            _merge(extract_challenge_rows(comp_raw), "completed")

        connect_plus_filtered = 0
        filtered: list[dict[str, Any]] = []
        sport_filter = sport.strip().lower() if sport and sport.strip() else None

        for item in ordered:
            if not include_connect_plus and item["requires_connect_plus"]:
                connect_plus_filtered += 1
                continue
            if status == "available" and item["user_joined"]:
                continue
            if status == "joined" and not item["user_joined"]:
                continue
            if sport_filter and item.get("sport") != sport_filter:
                continue
            filtered.append(item)

        filtered.sort(
            key=lambda c: (
                0 if c["status"] == "joined" else (1 if c["status"] == "available" else 2),
                str(c.get("end_date") or "9999-12-31"),
                str(c.get("name") or ""),
            )
        )
        return {
            "status_filter": status,
            "sport_filter": sport_filter,
            "include_connect_plus": include_connect_plus,
            "connect_plus_filtered_count": connect_plus_filtered,
            "count": len(filtered[:capped_limit]),
            "challenges": filtered[:capped_limit],
        }

    async def get_challenge(self, uuid: str) -> dict[str, Any]:
        cleaned = uuid.strip()
        if not cleaned:
            raise ValueError("Challenge uuid must not be empty.")
        raw = await self._gateway.get_badge_challenge(cleaned)
        return {
            "challenge": normalize_badge_challenge(raw, default_status="available"),
            "raw_metadata": {
                "badge_id": raw.get("badgeId"),
                "challenge_type_id": raw.get("badgeChallengeTypeId"),
                "badge_type_id": raw.get("badgeTypeId"),
            },
        }

    async def join_challenges(
        self,
        uuids: list[str],
        *,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        cleaned_uuids = list(dict.fromkeys(u.strip() for u in uuids if u and u.strip()))
        if not cleaned_uuids:
            raise ValueError("Provide at least one challenge uuid to join.")

        today_iso = await self._gateway.today_date()
        previews: list[dict[str, Any]] = []
        warnings: list[str] = []

        for cid in cleaned_uuids:
            try:
                raw = await self._gateway.get_badge_challenge(cid)
                norm = normalize_badge_challenge(raw, default_status="available")
            except GarminNotFoundError:
                warnings.append(f"Challenge {cid} was not found on Garmin Connect.")
                norm = {
                    "uuid": cid,
                    "name": f"Unknown ({cid})",
                    "start_date": None,
                    "end_date": None,
                    "sport": None,
                    "target_value": None,
                    "unit": None,
                    "points": None,
                    "user_joined": False,
                    "requires_connect_plus": False,
                }
            if norm.get("user_joined"):
                warnings.append(f"'{norm['name']}' is already joined.")
            if norm.get("requires_connect_plus"):
                warnings.append(f"'{norm['name']}' appears to require Garmin Connect+.")
            if norm.get("end_date") and str(norm["end_date"]) < today_iso:
                warnings.append(f"'{norm['name']}' ended on {norm['end_date']}.")
            previews.append(norm)

        if not confirm:
            return {
                "dry_run": True,
                "opt_in_date": today_iso,
                "would_join_count": len(previews),
                "would_join": previews,
                "warnings": warnings,
                "next_step": (
                    f"Re-call join-badge-challenge(uuids={cleaned_uuids!r}, confirm=True) after athlete approval."
                ),
            }

        joined: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for item in previews:
            cid = str(item["uuid"])
            try:
                await self._gateway.join_badge_challenge(cid, today_iso)
                joined.append({"uuid": cid, "name": item["name"], "opt_in_date": today_iso})
            except (GarminApiError, Exception) as exc:
                errors.append({"uuid": cid, "name": item["name"], "error": str(exc)})

        self._store.log_audit(
            source=source,
            action="join_badge_challenge",
            summary=(
                f"Joined {len(joined)} badge challenge(s)"
                + (f" ({len(errors)} failed)" if errors else "")
            ),
            details={"joined": joined, "errors": errors, "opt_in_date": today_iso},
            success=not errors,
        )
        return {
            "dry_run": False,
            "opt_in_date": today_iso,
            "joined_count": len(joined),
            "error_count": len(errors),
            "joined": joined,
            "errors": errors,
        }

    async def leave_challenge(
        self,
        uuid: str,
        *,
        confirm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        if source == "mcp" and not self._store.is_mcp_writes_enabled():
            raise WriteBlockedError("MCP writes are set to staged_only.")

        cid = uuid.strip()
        if not cid:
            raise ValueError("Challenge uuid must not be empty.")

        name = cid
        challenge_preview: dict[str, Any] | None = None
        try:
            raw = await self._gateway.get_badge_challenge(cid)
            challenge_preview = normalize_badge_challenge(raw, default_status="joined")
            name = str(challenge_preview["name"])
        except GarminNotFoundError:
            pass

        if not confirm:
            return {
                "dry_run": True,
                "uuid": cid,
                "name": name,
                "challenge": challenge_preview,
                "next_step": f"Re-call leave-badge-challenge(uuid={cid!r}, confirm=True) after athlete approval.",
            }

        await self._gateway.leave_badge_challenge(cid)
        self._store.log_audit(
            source=source,
            action="leave_badge_challenge",
            summary=f"Left badge challenge '{name}' ({cid})",
            details={"uuid": cid, "name": name},
        )
        return {
            "dry_run": False,
            "left": True,
            "uuid": cid,
            "name": name,
        }
