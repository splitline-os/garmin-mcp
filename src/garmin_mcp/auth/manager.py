"""Garmin Connect authentication, in-memory MFA sessions, and token storage."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from garminconnect import Garmin

from ..config import Settings
from ..db import StateStore, utc_now_iso

_LOGGER = logging.getLogger(__name__)
_MFA_CODE_CLEAN_RE = re.compile(r"[^0-9A-Za-z]")
_ALLOWED_MFA_METHODS = {"auto", "email", "sms", "app"}
_MAX_PENDING_MFA_SESSIONS = 8
_MAX_MFA_ATTEMPTS = 5


class GarminNotAuthenticatedError(RuntimeError):
    """Raised when a Garmin API call is attempted without valid stored tokens."""


class GarminAuthFlowError(RuntimeError):
    """Raised when login, MFA resumption, or token import fails."""


@dataclass(slots=True)
class PendingMfaSession:
    """In-memory ephemeral MFA state holding the live Garmin session."""

    garmin: Garmin
    client_state: dict[str, Any]
    is_cn: bool
    flow: str | None
    method: str | None
    expires_at: float
    attempts: int = 0


@dataclass(frozen=True, slots=True)
class LoginOutcome:
    """Result of starting or finishing a Garmin Connect login."""

    status: str  # "authenticated" | "needs_mfa"
    mfa_session_id: str | None = None
    mfa_method: str | None = None
    mfa_flow: str | None = None
    display_name: str | None = None
    full_name: str | None = None
    profile_id: int | None = None
    is_cn: bool = False


@dataclass(frozen=True, slots=True)
class AuthStatus:
    """Current Garmin Connect authentication status."""

    authenticated: bool
    has_token_file: bool
    display_name: str | None
    full_name: str | None
    profile_id: int | None
    owner_key: str | None
    is_cn: bool
    last_verified_at: str | None


def _token_fingerprint(garmin: Garmin) -> tuple[Any, Any]:
    client = getattr(garmin, "client", None)
    if client is None:
        return (None, None)
    return (getattr(client, "di_token", None), getattr(client, "di_refresh_token", None))


def _has_refreshable_di_tokens(garmin: Garmin) -> bool:
    """Verify the client holds DI OAuth tokens that survive serialization and refresh."""
    client = getattr(garmin, "client", None)
    if client is None:
        return False
    di_token = getattr(client, "di_token", None)
    di_refresh = getattr(client, "di_refresh_token", None)
    return bool(isinstance(di_token, str) and di_token and isinstance(di_refresh, str) and di_refresh)


def _compute_owner_key(*, is_cn: bool, profile_id: int | None, display_name: str | None) -> str | None:
    region = "cn" if is_cn else "com"
    if profile_id is not None:
        return f"{region}:{profile_id}"
    if display_name and display_name.strip():
        return f"{region}:{display_name.strip().lower()}"
    return None


class GarminAuthManager:
    """Thread-safe manager for Garmin Connect tokens and ephemeral MFA flows."""

    def __init__(self, settings: Settings, store: StateStore) -> None:
        self._settings = settings
        self._store = store
        self._state_lock = threading.Lock()
        self._client_lock = threading.RLock()
        self._client: Garmin | None = None
        self._client_token_mtime_ns: int | None = None
        self._client_auth_generation: int = -1
        self._pending_mfa: dict[str, PendingMfaSession] = {}

    @property
    def client_lock(self) -> threading.RLock:
        """Lock serializing synchronous Garmin client usage in worker threads."""
        return self._client_lock

    @property
    def tokenstore_dir(self) -> Path:
        return self._settings.tokenstore_dir

    @property
    def token_file(self) -> Path:
        return self.tokenstore_dir / "garmin_tokens.json"

    def _ensure_tokenstore_dir(self) -> None:
        self.tokenstore_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self.tokenstore_dir, 0o700)

    def _token_file_mtime_ns(self) -> int | None:
        try:
            return self.token_file.stat().st_mtime_ns
        except OSError:
            return None

    def _prune_expired_mfa_locked(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, sess in self._pending_mfa.items() if sess.expires_at <= now]
        for sid in expired:
            self._pending_mfa.pop(sid, None)
        while len(self._pending_mfa) >= _MAX_PENDING_MFA_SESSIONS:
            oldest_sid = min(self._pending_mfa, key=lambda k: self._pending_mfa[k].expires_at)
            self._pending_mfa.pop(oldest_sid, None)

    def _persist_authenticated_client(self, garmin: Garmin, *, is_cn: bool) -> LoginOutcome:
        """Load profile/settings if needed, validate DI tokens, dump securely, and cache client."""
        if not garmin.display_name:
            garmin._load_profile_and_settings()

        if not _has_refreshable_di_tokens(garmin):
            raise GarminAuthFlowError(
                "Garmin returned a web-only session without refreshable DI tokens. "
                "Try signing in again or import tokens generated locally with garmin-mcp login --export."
            )

        self._ensure_tokenstore_dir()
        garmin.client.dump(str(self.tokenstore_dir))
        if hasattr(garmin.client, "_tokenstore_path"):
            garmin.client._tokenstore_path = str(self.tokenstore_dir)
        if self.token_file.exists():
            with contextlib.suppress(OSError):
                os.chmod(self.token_file, 0o600)

        profile_id = garmin.profile_id if isinstance(getattr(garmin, "profile_id", None), int) else None
        owner_key = _compute_owner_key(
            is_cn=is_cn,
            profile_id=profile_id,
            display_name=garmin.display_name,
        )
        now_iso = utc_now_iso()
        self._store.set_settings(
            {
                "garmin.is_cn": is_cn,
                "garmin.display_name": garmin.display_name or "",
                "garmin.full_name": garmin.full_name or "",
                "garmin.profile_id": profile_id,
                "garmin.owner_key": owner_key or "",
                "garmin.last_verified_at": now_iso,
            }
        )
        generation = self._store.bump_auth_generation()
        mtime_ns = self._token_file_mtime_ns()

        with self._client_lock:
            self._client = garmin
            self._client_token_mtime_ns = mtime_ns
            self._client_auth_generation = generation

        return LoginOutcome(
            status="authenticated",
            display_name=garmin.display_name,
            full_name=garmin.full_name,
            profile_id=profile_id,
            is_cn=is_cn,
        )

    def start_login(self, email: str, password: str, *, is_cn: bool = False) -> LoginOutcome:
        """Authenticate with email/password outside global locks; returns MFA session if challenged."""
        cleaned_email = email.strip()
        if not cleaned_email or not password:
            raise GarminAuthFlowError("Email and password are required.")

        garmin = Garmin(
            email=cleaned_email,
            password=password,
            is_cn=is_cn,
            return_on_mfa=True,
        )
        try:
            # Call client.login directly when GARMINTOKENS is set so ambient env never shadows form login
            if os.getenv("GARMINTOKENS"):
                status, client_state = garmin.client.login(
                    cleaned_email,
                    password,
                    return_on_mfa=True,
                )
            else:
                status, client_state = garmin.login()
        except Exception as exc:
            raise GarminAuthFlowError(str(exc)) from exc
        finally:
            with contextlib.suppress(Exception):
                garmin.password = None

        if status == "needs_mfa":
            if not isinstance(client_state, dict):
                raise GarminAuthFlowError("Garmin requested MFA but returned invalid session state.")

            flow = client_state.get("flow") if isinstance(client_state.get("flow"), str) else None
            raw_method = client_state.get("method")
            method = raw_method if isinstance(raw_method, str) and raw_method.strip() else "email"

            if hasattr(garmin, "client") and getattr(garmin.client, "_mfa_method", None) in (None, ""):
                garmin.client._mfa_method = method
                client_state["method"] = method

            cookie_count = (
                len(client_state.get("cookies", []))
                if isinstance(client_state.get("cookies"), list)
                else 0
            )
            _LOGGER.info(
                "Garmin MFA required (flow=%s, method=%s, cookies=%d)",
                flow,
                method,
                cookie_count,
            )

            session_id = secrets.token_urlsafe(24)
            with self._state_lock:
                self._prune_expired_mfa_locked()
                self._pending_mfa[session_id] = PendingMfaSession(
                    garmin=garmin,
                    client_state=client_state,
                    is_cn=is_cn,
                    flow=flow,
                    method=method,
                    expires_at=time.monotonic() + self._settings.mfa_ttl_seconds,
                )
            return LoginOutcome(
                status="needs_mfa",
                mfa_session_id=session_id,
                mfa_method=method,
                mfa_flow=flow,
                is_cn=is_cn,
            )

        try:
            return self._persist_authenticated_client(garmin, is_cn=is_cn)
        except GarminAuthFlowError:
            raise
        except Exception as exc:
            raise GarminAuthFlowError(f"Login succeeded but finalizing session failed: {exc}") from exc

    def complete_mfa(
        self,
        mfa_session_id: str,
        mfa_code: str,
        *,
        mfa_method_override: str | None = None,
    ) -> LoginOutcome:
        """Complete an in-progress MFA challenge using the live Garmin session."""
        code = _MFA_CODE_CLEAN_RE.sub("", mfa_code)
        if not code or len(code) > 12:
            raise GarminAuthFlowError("Enter a valid MFA verification code.")

        override = (mfa_method_override or "auto").strip().lower()
        if override not in _ALLOWED_MFA_METHODS:
            raise GarminAuthFlowError("Unsupported MFA method.")

        with self._state_lock:
            self._prune_expired_mfa_locked()
            pending = self._pending_mfa.get(mfa_session_id)
            if pending is None:
                raise GarminAuthFlowError(
                    "MFA session expired or not found. Start signing in again."
                )
            if pending.attempts >= _MAX_MFA_ATTEMPTS:
                self._pending_mfa.pop(mfa_session_id, None)
                raise GarminAuthFlowError(
                    "Too many failed MFA attempts. Start signing in again."
                )
            pending.attempts += 1

        garmin = pending.garmin
        chosen_method = pending.method or "email" if override == "auto" else override
        if hasattr(garmin, "client"):
            garmin.client._mfa_method = chosen_method
        pending.client_state["method"] = chosen_method

        _LOGGER.info(
            "Submitting Garmin MFA code (flow=%s, method=%s, code_len=%d, live_session=%s)",
            pending.flow,
            chosen_method,
            len(code),
            bool(getattr(getattr(garmin, "client", None), "_mfa_pending", False)),
        )

        try:
            garmin.resume_login(pending.client_state, code)
            outcome = self._persist_authenticated_client(garmin, is_cn=pending.is_cn)
        except GarminAuthFlowError:
            with self._state_lock:
                self._pending_mfa.pop(mfa_session_id, None)
            raise
        except Exception as exc:
            if hasattr(garmin, "client") and not getattr(garmin.client, "_mfa_pending", True):
                with self._state_lock:
                    self._pending_mfa.pop(mfa_session_id, None)
            raise GarminAuthFlowError(str(exc)) from exc

        with self._state_lock:
            self._pending_mfa.pop(mfa_session_id, None)
        return outcome

    def cancel_mfa(self, mfa_session_id: str | None) -> None:
        """Evict an in-progress MFA session from memory."""
        if not mfa_session_id:
            return
        with self._state_lock:
            self._pending_mfa.pop(mfa_session_id, None)

    def get_pending_mfa_info(self, mfa_session_id: str | None) -> tuple[str | None, str | None] | None:
        """Return (flow, method) if an MFA session is still active in memory."""
        if not mfa_session_id:
            return None
        with self._state_lock:
            self._prune_expired_mfa_locked()
            pending = self._pending_mfa.get(mfa_session_id)
            if pending is None:
                return None
            return pending.flow, pending.method

    def import_tokens(self, raw_json: str, *, is_cn: bool = False) -> LoginOutcome:
        """Import a garmin_tokens.json payload generated locally."""
        trimmed = raw_json.strip()
        if not trimmed:
            raise GarminAuthFlowError("Token JSON cannot be empty.")
        try:
            parsed = json.loads(trimmed)
        except json.JSONDecodeError as exc:
            raise GarminAuthFlowError(f"Invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict) or not parsed.get("di_token") or not parsed.get("di_refresh_token"):
            raise GarminAuthFlowError(
                "Token JSON must include 'di_token' and 'di_refresh_token' from garmin_tokens.json."
            )

        garmin = Garmin(is_cn=is_cn)
        try:
            garmin.login(trimmed)
            return self._persist_authenticated_client(garmin, is_cn=is_cn)
        except GarminAuthFlowError:
            raise
        except Exception as exc:
            raise GarminAuthFlowError(f"Imported tokens were rejected by Garmin: {exc}") from exc

    def invalidate_cached_client(self) -> None:
        """Drop the cached in-memory client after an authentication rejection."""
        with self._client_lock:
            self._client = None
            self._client_token_mtime_ns = None

    def get_client(self) -> Garmin:
        """Return an authenticated Garmin client, reloading if tokens changed on disk."""
        with self._client_lock:
            mtime_ns = self._token_file_mtime_ns()
            if mtime_ns is None:
                self._client = None
                self._client_token_mtime_ns = None
                raise GarminNotAuthenticatedError(
                    f"Garmin Connect is not signed in. Open {self._settings.app_url} to sign in."
                )

            current_gen = self._store.auth_generation()
            if (
                self._client is not None
                and self._client_token_mtime_ns == mtime_ns
                and self._client_auth_generation == current_gen
            ):
                return self._client

            is_cn = bool(self._store.get_setting("garmin.is_cn", False))
            try:
                garmin = Garmin(is_cn=is_cn)
                garmin.login(str(self.tokenstore_dir))
                if hasattr(garmin.client, "_tokenstore_path"):
                    garmin.client._tokenstore_path = str(self.tokenstore_dir)
            except Exception as exc:
                self._client = None
                self._client_token_mtime_ns = None
                raise GarminNotAuthenticatedError(
                    f"Saved Garmin session is no longer valid ({exc}). "
                    f"Sign in again at {self._settings.app_url}."
                ) from exc

            profile_id = garmin.profile_id if isinstance(getattr(garmin, "profile_id", None), int) else None
            owner_key = _compute_owner_key(
                is_cn=is_cn,
                profile_id=profile_id,
                display_name=garmin.display_name,
            )
            self._store.set_settings(
                {
                    "garmin.display_name": garmin.display_name or "",
                    "garmin.full_name": garmin.full_name or "",
                    "garmin.profile_id": profile_id,
                    "garmin.owner_key": owner_key or "",
                    "garmin.last_verified_at": utc_now_iso(),
                }
            )
            self._client = garmin
            self._client_token_mtime_ns = self._token_file_mtime_ns()
            self._client_auth_generation = current_gen
            return garmin

    def persist_if_tokens_rotated(self, garmin: Garmin, before: tuple[Any, Any]) -> None:
        """Write tokenstore only when DI tokens actually changed during a call."""
        after = _token_fingerprint(garmin)
        if after == before or not _has_refreshable_di_tokens(garmin):
            return
        with contextlib.suppress(Exception):
            garmin.client.dump(str(self.tokenstore_dir))
            if self.token_file.exists():
                os.chmod(self.token_file, 0o600)
            self._client_token_mtime_ns = self._token_file_mtime_ns()

    def test_connection(self) -> AuthStatus:
        """Actively verify the stored Garmin session against Garmin Connect."""
        with self._client_lock:
            self._client = None
            garmin = self.get_client()
            if _has_refreshable_di_tokens(garmin):
                with contextlib.suppress(Exception):
                    garmin.client.dump(str(self.tokenstore_dir))
                    self._client_token_mtime_ns = self._token_file_mtime_ns()
        return self.status()

    def disconnect(self) -> None:
        """Clear in-memory client, pending MFA sessions, and local token file."""
        with self._state_lock:
            self._pending_mfa.clear()
        with self._client_lock:
            if self._client is not None:
                with contextlib.suppress(Exception):
                    self._client.logout(str(self.tokenstore_dir))
                self._client = None
                self._client_token_mtime_ns = None
            if self.token_file.exists():
                self.token_file.unlink()
            self._store.delete_settings(
                "garmin.display_name",
                "garmin.full_name",
                "garmin.profile_id",
                "garmin.owner_key",
                "garmin.last_verified_at",
                "garmin.is_cn",
            )
            self._client_auth_generation = self._store.bump_auth_generation()

    def status(self) -> AuthStatus:
        """Return non-networked authentication status without acquiring the network lock."""
        has_file = self.token_file.is_file()
        meta = self._store.get_settings(
            "garmin.display_name",
            "garmin.full_name",
            "garmin.profile_id",
            "garmin.owner_key",
            "garmin.is_cn",
            "garmin.last_verified_at",
        )
        display_name = meta.get("garmin.display_name") or None
        full_name = meta.get("garmin.full_name") or None
        raw_profile_id = meta.get("garmin.profile_id")
        profile_id = raw_profile_id if isinstance(raw_profile_id, int) else None
        is_cn = bool(meta.get("garmin.is_cn", False))
        owner_key = meta.get("garmin.owner_key") or _compute_owner_key(
            is_cn=is_cn,
            profile_id=profile_id,
            display_name=display_name,
        )
        last_verified = meta.get("garmin.last_verified_at") or None
        return AuthStatus(
            authenticated=has_file,
            has_token_file=has_file,
            display_name=display_name,
            full_name=full_name,
            profile_id=profile_id,
            owner_key=owner_key,
            is_cn=is_cn,
            last_verified_at=last_verified,
        )
