"""SQLite WAL state store for settings, MCP tokens, plans, ledger, and audit log."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import Settings, WriteMode

_SCHEMA_VERSION = 2
_MAX_AUDIT_ENTRIES = 500
_STALE_PUSH_CLAIM_SECONDS = 600


class PlanConflictError(ValueError):
    """Raised when a plan slug collides or an operation is already in progress."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class PlanRecord:
    """Stored training plan draft or pushed plan."""

    id: int
    slug: str
    name: str
    description: str | None
    status: str
    spec_json: str
    garmin_owner_key: str | None
    push_claimed_at: str | None
    created_at: str
    updated_at: str
    pushed_at: str | None

    @property
    def spec(self) -> dict[str, Any]:
        loaded = json.loads(self.spec_json)
        return loaded if isinstance(loaded, dict) else {}


@dataclass(slots=True)
class LedgerItem:
    """Tracks one planned workout and its Garmin template and schedule IDs."""

    id: int
    plan_id: int
    workout_key: str
    name: str
    sport: str
    scheduled_date: str | None
    content_hash: str
    garmin_workout_id: int | None
    garmin_schedule_id: int | None
    status: str
    last_error: str | None
    created_at: str
    updated_at: str


@dataclass(slots=True)
class AuditEntry:
    """Audit trail entry for auth and write operations."""

    id: int
    timestamp: str
    source: str
    action: str
    plan_id: int | None
    summary: str
    details_json: str | None
    success: bool


class StateStore:
    """WAL-mode SQLite persistence layer."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._db_path: Path = settings.db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self._db_path.parent, 0o700)
        self._init_schema()
        if self._db_path.exists():
            with contextlib.suppress(OSError):
                os.chmod(self._db_path, 0o600)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT,
                    status TEXT NOT NULL DEFAULT 'staged',
                    spec_json TEXT NOT NULL,
                    garmin_owner_key TEXT,
                    push_claimed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    pushed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS workout_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_id INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
                    workout_key TEXT NOT NULL,
                    name TEXT NOT NULL,
                    sport TEXT NOT NULL,
                    scheduled_date TEXT,
                    content_hash TEXT NOT NULL,
                    garmin_workout_id INTEGER,
                    garmin_schedule_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'staged',
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(plan_id, workout_key)
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    source TEXT NOT NULL,
                    action TEXT NOT NULL,
                    plan_id INTEGER,
                    summary TEXT NOT NULL,
                    details_json TEXT,
                    success INTEGER NOT NULL DEFAULT 1
                );

                CREATE INDEX IF NOT EXISTS idx_ledger_plan_id ON workout_ledger(plan_id);
                CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_log(timestamp DESC);
                """
            )
            self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        plan_cols = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(plans)").fetchall()
        }
        if "garmin_owner_key" not in plan_cols:
            conn.execute("ALTER TABLE plans ADD COLUMN garmin_owner_key TEXT")
        if "push_claimed_at" not in plan_cols:
            conn.execute("ALTER TABLE plans ADD COLUMN push_claimed_at TEXT")

        ledger_cols = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(workout_ledger)").fetchall()
        }
        if "last_error" not in ledger_cols:
            conn.execute("ALTER TABLE workout_ledger ADD COLUMN last_error TEXT")

        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_plans_active_slug
            ON plans(slug)
            WHERE status != 'deleted'
            """
        )
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return default

    def get_settings(self, *keys: str) -> dict[str, Any]:
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
                keys,
            ).fetchall()
        result: dict[str, Any] = {}
        for row in rows:
            with contextlib.suppress(json.JSONDecodeError):
                result[str(row["key"])] = json.loads(row["value"])
        return result

    def set_setting(self, key: str, value: Any) -> None:
        self.set_settings({key: value})

    def set_settings(self, values: dict[str, Any]) -> None:
        if not values:
            return
        now = utc_now_iso()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                [(k, json.dumps(v), now) for k, v in values.items()],
            )

    def delete_settings(self, *keys: str) -> None:
        if not keys:
            return
        placeholders = ",".join("?" for _ in keys)
        with self._connect() as conn:
            conn.execute(f"DELETE FROM settings WHERE key IN ({placeholders})", keys)

    def bump_auth_generation(self) -> int:
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'garmin.auth_generation'"
            ).fetchone()
            current = int(json.loads(row["value"])) if row is not None else 0
            next_gen = current + 1
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('garmin.auth_generation', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (json.dumps(next_gen), now),
            )
            return next_gen

    def auth_generation(self) -> int:
        val = self.get_setting("garmin.auth_generation", 0)
        return int(val) if isinstance(val, int) else 0

    def is_mcp_enabled(self) -> bool:
        return self._settings.mcp_enabled

    def is_mcp_web_ceiling_open(self) -> bool:
        return self._settings.mcp_enabled and self._settings.mcp_web_enabled

    def is_mcp_web_enabled(self) -> bool:
        if not self.is_mcp_web_ceiling_open():
            return False
        return bool(self.get_setting("mcp.web_enabled", True))

    def set_mcp_web_enabled(self, enabled: bool) -> None:
        self.set_setting("mcp.web_enabled", bool(enabled))

    def is_mcp_writes_ceiling_open(self) -> bool:
        return self._settings.write_mode == "enabled"

    def is_mcp_writes_enabled(self) -> bool:
        if not self.is_mcp_writes_ceiling_open():
            return False
        return bool(self.get_setting("mcp.writes_enabled", True))

    def set_mcp_writes_enabled(self, enabled: bool) -> None:
        self.set_setting("mcp.writes_enabled", bool(enabled))

    def effective_write_mode(self) -> WriteMode:
        return "enabled" if self.is_mcp_writes_enabled() else "staged_only"

    def is_token_managed_by_env(self) -> bool:
        return self._settings.mcp_token is not None

    def has_mcp_token(self) -> bool:
        if self.is_token_managed_by_env():
            return True
        stored = self.get_setting("mcp.token_hash")
        return isinstance(stored, str) and len(stored) == 64

    def mcp_token_preview(self) -> str | None:
        if self._settings.mcp_token is not None:
            token = self._settings.mcp_token
            return f"••••{token[-4:]}" if len(token) >= 8 else "••••"
        last4 = self.get_setting("mcp.token_last4")
        if isinstance(last4, str) and last4:
            return f"sgm_••••{last4}"
        return None

    def mcp_token_created_at(self) -> str | None:
        if self.is_token_managed_by_env():
            return None
        val = self.get_setting("mcp.token_created_at")
        return val if isinstance(val, str) else None

    def generate_mcp_token(self) -> str:
        if self.is_token_managed_by_env():
            raise RuntimeError("MCP token is managed via the MCP_TOKEN environment variable.")
        token = f"sgm_{secrets.token_hex(24)}"
        now = utc_now_iso()
        self.set_settings(
            {
                "mcp.token_hash": sha256_hex(token),
                "mcp.token_last4": token[-4:],
                "mcp.token_created_at": now,
            }
        )
        return token

    def revoke_mcp_token(self) -> None:
        if self.is_token_managed_by_env():
            raise RuntimeError("MCP token is managed via the MCP_TOKEN environment variable.")
        self.delete_settings("mcp.token_hash", "mcp.token_last4", "mcp.token_created_at")

    def verify_mcp_token(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        if self._settings.mcp_token is not None:
            expected = sha256_hex(self._settings.mcp_token)
            return hmac.compare_digest(expected, sha256_hex(candidate))
        stored_hash = self.get_setting("mcp.token_hash")
        if not isinstance(stored_hash, str) or len(stored_hash) != 64:
            return False
        return hmac.compare_digest(stored_hash, sha256_hex(candidate))

    def _row_to_plan(self, row: sqlite3.Row) -> PlanRecord:
        return PlanRecord(
            id=int(row["id"]),
            slug=str(row["slug"]),
            name=str(row["name"]),
            description=row["description"],
            status=str(row["status"]),
            spec_json=str(row["spec_json"]),
            garmin_owner_key=row["garmin_owner_key"],
            push_claimed_at=row["push_claimed_at"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            pushed_at=row["pushed_at"],
        )

    def create_staged_plan(
        self,
        *,
        slug: str,
        name: str,
        description: str | None,
        spec: dict[str, Any],
        garmin_owner_key: str | None = None,
    ) -> PlanRecord:
        now_iso = utc_now_iso()
        spec_json = json.dumps(spec, sort_keys=True)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, name FROM plans WHERE slug = ? AND status != 'deleted'",
                (slug,),
            ).fetchone()
            if existing is not None:
                raise PlanConflictError(
                    f"An active plan with slug {slug!r} already exists (plan_id={int(existing['id'])}). "
                    "Use update-staged-plan with that plan_id to revise it, or pass a different slug."
                )
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO plans (
                        slug, name, description, status, spec_json,
                        garmin_owner_key, created_at, updated_at
                    )
                    VALUES (?, ?, ?, 'staged', ?, ?, ?, ?)
                    """,
                    (slug, name, description, spec_json, garmin_owner_key, now_iso, now_iso),
                )
            except sqlite3.IntegrityError as exc:
                raise PlanConflictError(f"Plan slug {slug!r} is already in use.") from exc
            row = conn.execute("SELECT * FROM plans WHERE id = ?", (cursor.lastrowid,)).fetchone()
        if row is None:
            raise RuntimeError("Failed to read newly created plan row.")
        return self._row_to_plan(row)

    def update_plan_spec(
        self,
        *,
        plan_id: int,
        slug: str,
        name: str,
        description: str | None,
        spec: dict[str, Any],
        garmin_owner_key: str | None = None,
    ) -> PlanRecord:
        now_iso = utc_now_iso()
        spec_json = json.dumps(spec, sort_keys=True)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM plans WHERE id = ? AND status != 'deleted'",
                (plan_id,),
            ).fetchone()
            if existing is None:
                raise LookupError(f"Plan {plan_id} was not found.")
            collision = conn.execute(
                "SELECT id FROM plans WHERE slug = ? AND id != ? AND status != 'deleted'",
                (slug, plan_id),
            ).fetchone()
            if collision is not None:
                raise PlanConflictError(
                    f"Slug {slug!r} is already used by plan_id={int(collision['id'])}."
                )
            owner = existing["garmin_owner_key"] or garmin_owner_key
            next_status = existing["status"] if existing["status"] in {"pushed", "partial"} else "staged"
            try:
                conn.execute(
                    """
                    UPDATE plans
                    SET slug = ?, name = ?, description = ?, status = ?, spec_json = ?,
                        garmin_owner_key = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (slug, name, description, next_status, spec_json, owner, now_iso, plan_id),
                )
            except sqlite3.IntegrityError as exc:
                raise PlanConflictError(f"Slug {slug!r} is already in use.") from exc
            row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        if row is None:
            raise LookupError(f"Plan {plan_id} was not found.")
        return self._row_to_plan(row)

    def get_plan(self, plan_id: int) -> PlanRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        return self._row_to_plan(row) if row is not None else None

    def get_active_plan_by_slug(self, slug: str) -> PlanRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM plans WHERE slug = ? AND status != 'deleted'",
                (slug,),
            ).fetchone()
        return self._row_to_plan(row) if row is not None else None

    def list_plans(self, *, include_deleted: bool = False) -> list[PlanRecord]:
        query = "SELECT * FROM plans"
        if not include_deleted:
            query += " WHERE status != 'deleted'"
        query += " ORDER BY updated_at DESC, id DESC"
        with self._connect() as conn:
            rows = conn.execute(query).fetchall()
        return [self._row_to_plan(row) for row in rows]

    def claim_plan_operation(self, plan_id: int) -> bool:
        """Atomically claim exclusive mutation rights on a plan across processes."""
        now = utc_now()
        now_iso = now.isoformat()
        stale_cutoff = (now - timedelta(seconds=_STALE_PUSH_CLAIM_SECONDS)).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                UPDATE plans
                SET push_claimed_at = ?
                WHERE id = ?
                  AND status != 'deleted'
                  AND (push_claimed_at IS NULL OR push_claimed_at < ?)
                """,
                (now_iso, plan_id, stale_cutoff),
            )
            return cursor.rowcount == 1

    def release_plan_operation(self, plan_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE plans SET push_claimed_at = NULL WHERE id = ?", (plan_id,))

    def mark_plan_status(
        self,
        plan_id: int,
        *,
        status: str,
        garmin_owner_key: str | None = None,
        mark_pushed_now: bool = False,
    ) -> PlanRecord:
        now_iso = utc_now_iso()
        with self._connect() as conn:
            if mark_pushed_now:
                conn.execute(
                    """
                    UPDATE plans
                    SET status = ?, garmin_owner_key = COALESCE(?, garmin_owner_key),
                        pushed_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, garmin_owner_key, now_iso, now_iso, plan_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE plans
                    SET status = ?, garmin_owner_key = COALESCE(?, garmin_owner_key),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (status, garmin_owner_key, now_iso, plan_id),
                )
            row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        if row is None:
            raise LookupError(f"Plan {plan_id} was not found.")
        return self._row_to_plan(row)

    def mark_plan_deleted(self, plan_id: int) -> None:
        now_iso = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT slug FROM plans WHERE id = ?", (plan_id,)).fetchone()
            archived_slug = f"{row['slug']}-deleted-{plan_id}" if row is not None else f"deleted-{plan_id}"
            conn.execute(
                """
                UPDATE plans
                SET slug = ?, status = 'deleted', push_claimed_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (archived_slug, now_iso, plan_id),
            )

    def _row_to_ledger(self, row: sqlite3.Row) -> LedgerItem:
        return LedgerItem(
            id=int(row["id"]),
            plan_id=int(row["plan_id"]),
            workout_key=str(row["workout_key"]),
            name=str(row["name"]),
            sport=str(row["sport"]),
            scheduled_date=row["scheduled_date"],
            content_hash=str(row["content_hash"]),
            garmin_workout_id=row["garmin_workout_id"],
            garmin_schedule_id=row["garmin_schedule_id"],
            status=str(row["status"]),
            last_error=row["last_error"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def list_ledger_items(self, plan_id: int) -> list[LedgerItem]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM workout_ledger
                WHERE plan_id = ?
                ORDER BY COALESCE(scheduled_date, '9999-12-31') ASC, id ASC
                """,
                (plan_id,),
            ).fetchall()
        return [self._row_to_ledger(row) for row in rows]

    def upsert_ledger_item(
        self,
        *,
        plan_id: int,
        workout_key: str,
        name: str,
        sport: str,
        scheduled_date: str | None,
        content_hash: str,
        garmin_workout_id: int | None,
        garmin_schedule_id: int | None,
        status: str,
        last_error: str | None = None,
    ) -> LedgerItem:
        now_iso = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO workout_ledger (
                    plan_id, workout_key, name, sport, scheduled_date, content_hash,
                    garmin_workout_id, garmin_schedule_id, status, last_error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(plan_id, workout_key) DO UPDATE SET
                    name = excluded.name,
                    sport = excluded.sport,
                    scheduled_date = excluded.scheduled_date,
                    content_hash = excluded.content_hash,
                    garmin_workout_id = excluded.garmin_workout_id,
                    garmin_schedule_id = excluded.garmin_schedule_id,
                    status = excluded.status,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (
                    plan_id,
                    workout_key,
                    name,
                    sport,
                    scheduled_date,
                    content_hash,
                    garmin_workout_id,
                    garmin_schedule_id,
                    status,
                    last_error,
                    now_iso,
                    now_iso,
                ),
            )
            row = conn.execute(
                "SELECT * FROM workout_ledger WHERE plan_id = ? AND workout_key = ?",
                (plan_id, workout_key),
            ).fetchone()
        if row is None:
            raise RuntimeError("Failed to read upserted ledger item.")
        return self._row_to_ledger(row)

    def prune_unpushed_ledger_items(self, plan_id: int, keep_keys: set[str]) -> None:
        """Remove staged-only rows (never pushed to Garmin) that are no longer in the spec."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, workout_key FROM workout_ledger WHERE plan_id = ? AND garmin_workout_id IS NULL",
                (plan_id,),
            ).fetchall()
            to_delete = [int(r["id"]) for r in rows if str(r["workout_key"]) not in keep_keys]
            if to_delete:
                placeholders = ",".join("?" for _ in to_delete)
                conn.execute(f"DELETE FROM workout_ledger WHERE id IN ({placeholders})", to_delete)

    def delete_ledger_item(self, item_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM workout_ledger WHERE id = ?", (item_id,))

    def clear_schedule_by_garmin_id(self, garmin_schedule_id: int) -> None:
        now_iso = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE workout_ledger
                SET garmin_schedule_id = NULL, scheduled_date = NULL, status = 'unscheduled', updated_at = ?
                WHERE garmin_schedule_id = ?
                """,
                (now_iso, garmin_schedule_id),
            )

    def log_audit(
        self,
        *,
        source: str,
        action: str,
        summary: str,
        plan_id: int | None = None,
        details: dict[str, Any] | None = None,
        success: bool = True,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_log (timestamp, source, action, plan_id, summary, details_json, success)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(),
                    source,
                    action,
                    plan_id,
                    summary,
                    json.dumps(details) if details is not None else None,
                    1 if success else 0,
                ),
            )
            conn.execute(
                """
                DELETE FROM audit_log
                WHERE id NOT IN (
                    SELECT id FROM audit_log ORDER BY id DESC LIMIT ?
                )
                """,
                (_MAX_AUDIT_ENTRIES,),
            )

    def list_audit_entries(self, *, limit: int = 30) -> list[AuditEntry]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [
            AuditEntry(
                id=int(row["id"]),
                timestamp=str(row["timestamp"]),
                source=str(row["source"]),
                action=str(row["action"]),
                plan_id=row["plan_id"],
                summary=str(row["summary"]),
                details_json=row["details_json"],
                success=bool(row["success"]),
            )
            for row in rows
        ]
