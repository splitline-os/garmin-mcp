"""Tests for GarminAuthManager login, MFA resumption, DI token checks, and multi-process sync."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from garmin_mcp.auth.manager import (
    GarminAuthFlowError,
    GarminAuthManager,
    GarminNotAuthenticatedError,
)
from garmin_mcp.config import Settings
from garmin_mcp.db import StateStore


class _FakeInnerClient:
    def __init__(self, *, has_di_tokens: bool = True) -> None:
        self.dumped_paths: list[str] = []
        self._mfa_pending: bool = False
        self._mfa_method: str | None = None
        self._tokenstore_path: str | None = None
        self.di_token: str | None = "tok_abc" if has_di_tokens else None
        self.di_refresh_token: str | None = "ref_xyz" if has_di_tokens else None

    def dump(self, path: str) -> None:
        self.dumped_paths.append(path)
        target = Path(path)
        target.mkdir(parents=True, exist_ok=True)
        (target / "garmin_tokens.json").write_text(
            json.dumps(
                {
                    "di_token": self.di_token,
                    "di_refresh_token": self.di_refresh_token,
                    "di_client_id": "client_1",
                }
            ),
            encoding="utf-8",
        )


class _FakeGarmin:
    next_needs_mfa: bool = False
    next_has_di_tokens: bool = True

    def __init__(
        self,
        email: str | None = None,
        password: str | None = None,
        is_cn: bool = False,
        return_on_mfa: bool = False,
    ) -> None:
        self.email = email
        self.password = password
        self.is_cn = is_cn
        self.return_on_mfa = return_on_mfa
        self.client = _FakeInnerClient(has_di_tokens=self.next_has_di_tokens)
        self.display_name: str | None = None
        self.full_name: str | None = None
        self.profile_id: int | None = None

    def login(self, tokenstore: str | None = None) -> tuple[str | None, Any]:
        if tokenstore:
            self.display_name = "imported-runner"
            self.full_name = "Imported Runner"
            self.profile_id = 777
            return None, None
        if self.return_on_mfa and self.next_needs_mfa:
            self.client._mfa_pending = True
            self.client._mfa_method = None
            return "needs_mfa", {"ticket": "mfa-state-123", "flow": "ios", "method": None}
        return None, None

    def _load_profile_and_settings(self) -> None:
        self.display_name = "james-run"
        self.full_name = "James Runner"
        self.profile_id = 12345

    def resume_login(self, client_state: dict[str, Any], mfa_code: str) -> tuple[None, None]:
        if mfa_code != "654321":
            raise RuntimeError("Invalid MFA code")
        if client_state["ticket"] != "mfa-state-123":
            raise RuntimeError("Bad state")
        if self.client._mfa_method != "email":
            raise RuntimeError(f"Unexpected method {self.client._mfa_method}")
        self.client._mfa_pending = False
        self.display_name = "james-mfa"
        self.full_name = "James MFA"
        self.profile_id = 54321
        return None, None

    def logout(self, tokenstore: str | None = None) -> None:
        if tokenstore:
            p = Path(tokenstore) / "garmin_tokens.json"
            if p.exists():
                p.unlink()


def test_login_mfa_cancel_and_disconnect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("garmin_mcp.auth.manager.Garmin", _FakeGarmin)
    _FakeGarmin.next_has_di_tokens = True
    settings = Settings(data_dir=tmp_path)
    store = StateStore(settings)
    auth = GarminAuthManager(settings, store)

    _FakeGarmin.next_needs_mfa = False
    res = auth.start_login("user@example.com", "secret-pass", is_cn=False)
    assert res.status == "authenticated"
    assert res.display_name == "james-run"
    assert auth.token_file.is_file()
    assert auth.status().owner_key == "com:12345"

    # Second process sharing /data detects disconnect immediately instead of using stale cache
    auth_other = GarminAuthManager(settings, store)
    client_other = auth_other.get_client()
    assert client_other is not None

    auth.disconnect()
    assert not auth.token_file.exists()
    with pytest.raises(GarminNotAuthenticatedError):
        auth_other.get_client()

    # MFA flow: null method defaults to email, failed code preserves session, spaced code succeeds
    _FakeGarmin.next_needs_mfa = True
    step1 = auth.start_login("user@example.com", "secret-pass", is_cn=False)
    assert step1.status == "needs_mfa"
    assert step1.mfa_session_id is not None
    assert step1.mfa_method == "email"

    with pytest.raises(GarminAuthFlowError, match="Unsupported MFA method"):
        auth.complete_mfa(step1.mfa_session_id, "654321", mfa_method_override="carrier_pigeon")

    with pytest.raises(GarminAuthFlowError, match="Invalid MFA code"):
        auth.complete_mfa(step1.mfa_session_id, "000000")
    assert auth.get_pending_mfa_info(step1.mfa_session_id) == ("ios", "email")

    step2 = auth.complete_mfa(step1.mfa_session_id, "654 321")
    assert step2.status == "authenticated"
    assert step2.display_name == "james-mfa"
    assert auth.status().owner_key == "com:54321"

    # Reusing consumed MFA session fails
    with pytest.raises(GarminAuthFlowError, match="expired or not found"):
        auth.complete_mfa(step1.mfa_session_id, "654321")

    # Explicit cancel evicts session
    step_cancel = auth.start_login("user@example.com", "secret-pass", is_cn=False)
    assert step_cancel.mfa_session_id is not None
    auth.cancel_mfa(step_cancel.mfa_session_id)
    assert auth.get_pending_mfa_info(step_cancel.mfa_session_id) is None


def test_web_only_jwt_without_di_tokens_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("garmin_mcp.auth.manager.Garmin", _FakeGarmin)
    _FakeGarmin.next_needs_mfa = False
    _FakeGarmin.next_has_di_tokens = False
    settings = Settings(data_dir=tmp_path)
    store = StateStore(settings)
    auth = GarminAuthManager(settings, store)

    with pytest.raises(GarminAuthFlowError, match="refreshable DI tokens"):
        auth.start_login("user@example.com", "secret-pass")
    assert not auth.token_file.exists()


def test_import_tokens_validates_di_keys_and_persists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("garmin_mcp.auth.manager.Garmin", _FakeGarmin)
    _FakeGarmin.next_has_di_tokens = True
    settings = Settings(data_dir=tmp_path)
    store = StateStore(settings)
    auth = GarminAuthManager(settings, store)

    with pytest.raises(GarminAuthFlowError, match="Invalid JSON"):
        auth.import_tokens("not json")

    with pytest.raises(GarminAuthFlowError, match="di_token"):
        auth.import_tokens(json.dumps({"unrelated": True}))

    outcome = auth.import_tokens(
        json.dumps({"di_token": "x", "di_refresh_token": "y", "di_client_id": "z"})
    )
    assert outcome.status == "authenticated"
    assert outcome.display_name == "imported-runner"
    assert auth.token_file.is_file()
