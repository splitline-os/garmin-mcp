"""Starlette HTTP routes for setup, MFA, MCP token management, and plan review."""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.templating import Jinja2Templates

from .. import __version__
from ..auth.manager import GarminAuthFlowError, GarminNotAuthenticatedError
from ..db import PlanConflictError
from ..domains.workouts.builder import WorkoutBuildError
from ..domains.workouts.service import AccountMismatchError, LibraryLimitError, PlanNotFoundError
from ..garmin.client import GarminApiError
from ..runtime import AppContainer
from .security import (
    FLASH_COOKIE_NAME,
    MFA_COOKIE_NAME,
    get_or_create_csrf_token,
    set_csrf_cookie,
    verify_web_csrf,
)

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"
_TEMPLATES = Jinja2Templates(directory=str(_TEMPLATES_DIR))
_MAX_FLASH_ITEMS = 64


@dataclass(slots=True)
class FlashMessage:
    """Single-use in-memory flash message delivered via HttpOnly cookie handle."""

    kind: str  # "success" | "error" | "info"
    text: str
    new_token: str | None = None
    expires_at: float = 0.0


class FlashStore:
    """Bounded ephemeral in-memory store for one-time flash payloads."""

    def __init__(self, ttl_seconds: int = 120) -> None:
        self._ttl = ttl_seconds
        self._items: dict[str, FlashMessage] = {}

    def put(
        self,
        *,
        kind: str,
        text: str,
        new_token: str | None = None,
    ) -> str:
        self._prune()
        while len(self._items) >= _MAX_FLASH_ITEMS:
            oldest = min(self._items, key=lambda k: self._items[k].expires_at)
            self._items.pop(oldest, None)
        key = secrets.token_urlsafe(18)
        self._items[key] = FlashMessage(
            kind=kind,
            text=text,
            new_token=new_token,
            expires_at=time.monotonic() + self._ttl,
        )
        return key

    def pop(self, key: str | None) -> FlashMessage | None:
        self._prune()
        if not key:
            return None
        return self._items.pop(key, None)

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._items.items() if v.expires_at <= now]
        for k in expired:
            self._items.pop(k, None)


def _build_snippets(ctx: AppContainer, token_placeholder: str) -> dict[str, str]:
    garmin_url = ctx.settings.mcp_endpoint_url
    splitline_url = f"{ctx.settings.splitline_url}/mcp"
    headers = {"Authorization": f"Bearer {token_placeholder}"}

    opencode_combined = json.dumps(
        {
            "mcp": {
                "splitline": {
                    "type": "remote",
                    "url": splitline_url,
                    "headers": {"Authorization": "Bearer <SPLITLINE_MCP_TOKEN>"},
                    "oauth": False,
                },
                "garmin": {
                    "type": "remote",
                    "url": garmin_url,
                    "headers": headers,
                    "oauth": False,
                },
            }
        },
        indent=2,
    )
    claude_cursor = json.dumps(
        {
            "mcpServers": {
                "garmin": {
                    "type": "http",
                    "url": garmin_url,
                    "headers": headers,
                }
            }
        },
        indent=2,
    )
    vscode = json.dumps(
        {
            "servers": {
                "garmin": {
                    "type": "http",
                    "url": garmin_url,
                    "headers": headers,
                }
            }
        },
        indent=2,
    )
    docker_stdio = json.dumps(
        {
            "mcpServers": {
                "garmin": {
                    "command": "docker",
                    "args": ["exec", "-i", "splitline-garmin-mcp", "garmin-mcp", "stdio"],
                }
            }
        },
        indent=2,
    )
    local_stdio = json.dumps(
        {
            "mcpServers": {
                "garmin": {
                    "command": "uv",
                    "args": [
                        "run",
                        "--directory",
                        "/path/to/garmin-mcp",
                        "garmin-mcp",
                        "stdio",
                    ],
                }
            }
        },
        indent=2,
    )
    return {
        "opencode": opencode_combined,
        "claude": claude_cursor,
        "vscode": vscode,
        "docker": docker_stdio,
        "local": local_stdio,
    }


def _redirect_flash(
    url: str,
    flashes: FlashStore,
    ctx: AppContainer,
    *,
    kind: str,
    text: str,
    new_token: str | None = None,
    mfa_session_id: str | None = None,
    clear_mfa: bool = False,
) -> RedirectResponse:
    flash_id = flashes.put(kind=kind, text=text, new_token=new_token)
    resp = RedirectResponse(url=url, status_code=303)
    resp.set_cookie(
        key=FLASH_COOKIE_NAME,
        value=flash_id,
        httponly=True,
        samesite="strict",
        secure=ctx.settings.session_secure_cookie,
        max_age=120,
        path="/",
    )
    if mfa_session_id is not None:
        resp.set_cookie(
            key=MFA_COOKIE_NAME,
            value=mfa_session_id,
            httponly=True,
            samesite="strict",
            secure=ctx.settings.session_secure_cookie,
            max_age=ctx.settings.mfa_ttl_seconds,
            path="/",
        )
    elif clear_mfa:
        resp.delete_cookie(MFA_COOKIE_NAME, path="/")
    return resp


async def _parse_verified_form(request: Request, ctx: AppContainer) -> tuple[dict[str, str], Response | None]:
    form = await request.form()
    data: dict[str, str] = {}
    for key, value in form.multi_items():
        if isinstance(value, str):
            data[key] = value
    csrf_err = verify_web_csrf(request, data.get("csrf_token"), ctx.settings)
    if csrf_err is not None:
        return {}, HTMLResponse(
            f"<!DOCTYPE html><html><body><h1>403 Forbidden</h1><p>{csrf_err}</p></body></html>",
            status_code=403,
        )
    return data, None


def build_web_routes(ctx: AppContainer, flashes: FlashStore) -> list[Route]:
    """Construct all Starlette routes for the Web UI and /health."""

    async def health(_request: Request) -> JSONResponse:
        # Pure liveness check: never acquires Garmin network locks or exposes account details
        return JSONResponse({"status": "ok"})

    async def favicon(_request: Request) -> FileResponse:
        return FileResponse(_STATIC_DIR / "favicon.svg", media_type="image/svg+xml")

    async def dashboard(request: Request) -> Response:
        flash_key = request.cookies.get(FLASH_COOKIE_NAME)
        flash = flashes.pop(flash_key)
        mfa_cookie = request.cookies.get(MFA_COOKIE_NAME)
        pending_mfa = ctx.auth.get_pending_mfa_info(mfa_cookie)
        csrf_token, set_csrf = get_or_create_csrf_token(request)

        auth = ctx.gateway.auth_status()
        plans = ctx.store.list_plans()
        audit = ctx.store.list_audit_entries(limit=25)
        token_placeholder = (flash.new_token if flash and flash.new_token else None) or "<GARMIN_MCP_TOKEN>"

        mcp_context: dict[str, Any] = {
            "enabled": ctx.store.is_mcp_enabled(),
            "web_ceiling_open": ctx.store.is_mcp_web_ceiling_open(),
            "web_enabled": ctx.store.is_mcp_web_enabled(),
            "writes_ceiling_open": ctx.store.is_mcp_writes_ceiling_open(),
            "writes_enabled": ctx.store.is_mcp_writes_enabled(),
            "write_mode": ctx.store.effective_write_mode(),
            "endpoint_url": ctx.settings.mcp_endpoint_url,
            "rate_limit_per_minute": ctx.settings.mcp_rate_limit_per_minute,
            "has_token": ctx.store.has_mcp_token(),
            "token_managed_by_env": ctx.store.is_token_managed_by_env(),
            "token_is_weak": ctx.settings.is_env_token_weak,
            "token_preview": ctx.store.mcp_token_preview(),
            "token_created_at": ctx.store.mcp_token_created_at(),
            "snippets": _build_snippets(ctx, token_placeholder),
        }

        mfa_state = (
            {
                "session_id": mfa_cookie,
                "flow": pending_mfa[0],
                "method": pending_mfa[1],
            }
            if pending_mfa is not None and mfa_cookie
            else None
        )

        response = _TEMPLATES.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "version": __version__,
                "settings": ctx.settings,
                "auth": auth,
                "mcp": mcp_context,
                "plans": plans,
                "audit": audit,
                "flash": flash,
                "mfa": mfa_state,
                "csrf_token": csrf_token,
            },
        )
        if set_csrf:
            set_csrf_cookie(response, csrf_token, ctx.settings)
        if flash_key:
            response.delete_cookie(FLASH_COOKIE_NAME, path="/")
        if mfa_cookie and pending_mfa is None:
            response.delete_cookie(MFA_COOKIE_NAME, path="/")
        return response

    async def auth_login(request: Request) -> Response:
        data, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        email = data.get("email", "")
        password = data.get("password", "")
        is_cn = data.get("region", "com").strip().lower() == "cn"
        try:
            outcome = await anyio.to_thread.run_sync(
                lambda: ctx.auth.start_login(email, password, is_cn=is_cn)
            )
        except GarminAuthFlowError as exc:
            ctx.store.log_audit(
                source="web",
                action="auth_login",
                summary=f"Garmin login failed: {exc}",
                success=False,
            )
            return _redirect_flash("/", flashes, ctx, kind="error", text=f"Garmin login failed: {exc}")

        if outcome.status == "needs_mfa":
            method_note = f" via {outcome.mfa_method}" if outcome.mfa_method else ""
            return _redirect_flash(
                "/",
                flashes,
                ctx,
                kind="info",
                text=f"Garmin requested a 6-digit MFA code{method_note}. Enter the code below.",
                mfa_session_id=outcome.mfa_session_id,
            )

        ctx.store.log_audit(
            source="web",
            action="auth_login",
            summary=f"Connected Garmin account ({outcome.display_name or 'authenticated'})",
        )
        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="success",
            text=f"Connected to Garmin Connect as {outcome.full_name or outcome.display_name or 'your account'}.",
            clear_mfa=True,
        )

    async def auth_mfa(request: Request) -> Response:
        data, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        mfa_session_id = request.cookies.get(MFA_COOKIE_NAME) or data.get("mfa_session_id", "")
        mfa_code = data.get("mfa_code", "")
        mfa_method = data.get("mfa_method", "auto")
        try:
            outcome = await anyio.to_thread.run_sync(
                lambda: ctx.auth.complete_mfa(
                    mfa_session_id,
                    mfa_code,
                    mfa_method_override=mfa_method,
                )
            )
        except GarminAuthFlowError as exc:
            ctx.store.log_audit(
                source="web",
                action="auth_mfa",
                summary=f"Garmin MFA verification failed: {exc}",
                success=False,
            )
            still_pending = ctx.auth.get_pending_mfa_info(mfa_session_id)
            return _redirect_flash(
                "/",
                flashes,
                ctx,
                kind="error",
                text=f"MFA verification failed: {exc}",
                mfa_session_id=mfa_session_id if still_pending is not None else None,
                clear_mfa=still_pending is None,
            )

        ctx.store.log_audit(
            source="web",
            action="auth_mfa",
            summary=f"Completed Garmin MFA login ({outcome.display_name or 'authenticated'})",
        )
        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="success",
            text=f"MFA verified. Connected as {outcome.full_name or outcome.display_name or 'your account'}.",
            clear_mfa=True,
        )

    async def auth_mfa_cancel(request: Request) -> Response:
        data, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        mfa_session_id = request.cookies.get(MFA_COOKIE_NAME) or data.get("mfa_session_id")
        ctx.auth.cancel_mfa(mfa_session_id)
        return _redirect_flash("/", flashes, ctx, kind="info", text="Cancelled MFA login.", clear_mfa=True)

    async def auth_import(request: Request) -> Response:
        data, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        token_json = data.get("token_json", "")
        is_cn = data.get("region", "com").strip().lower() == "cn"
        try:
            outcome = await anyio.to_thread.run_sync(
                lambda: ctx.auth.import_tokens(token_json, is_cn=is_cn)
            )
        except GarminAuthFlowError as exc:
            ctx.store.log_audit(
                source="web",
                action="auth_import",
                summary=f"Token import failed: {exc}",
                success=False,
            )
            return _redirect_flash("/", flashes, ctx, kind="error", text=str(exc))

        ctx.store.log_audit(
            source="web",
            action="auth_import",
            summary=f"Imported Garmin tokens ({outcome.display_name or 'authenticated'})",
        )
        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="success",
            text=f"Tokens verified and saved for {outcome.full_name or outcome.display_name or 'your account'}.",
            clear_mfa=True,
        )

    async def auth_test(request: Request) -> Response:
        _, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        try:
            status = await anyio.to_thread.run_sync(ctx.auth.test_connection)
        except (GarminNotAuthenticatedError, GarminAuthFlowError, GarminApiError) as exc:
            return _redirect_flash("/", flashes, ctx, kind="error", text=str(exc))

        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="success",
            text=f"Session verified for {status.full_name or status.display_name or 'Garmin Connect'}.",
        )

    async def auth_disconnect(request: Request) -> Response:
        _, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        try:
            await anyio.to_thread.run_sync(ctx.auth.disconnect)
        except OSError as exc:
            return _redirect_flash("/", flashes, ctx, kind="error", text=f"Failed to remove token file: {exc}")
        ctx.store.log_audit(
            source="web",
            action="auth_disconnect",
            summary="Cleared local Garmin Connect tokens",
        )
        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="info",
            text="Disconnected and removed local Garmin tokens.",
            clear_mfa=True,
        )

    async def mcp_toggle(request: Request) -> Response:
        data, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        if not ctx.store.is_mcp_web_ceiling_open():
            return _redirect_flash(
                "/",
                flashes,
                ctx,
                kind="error",
                text="MCP HTTP endpoint is locked OFF by environment variables (MCP_ENABLED / MCP_WEB_ENABLED).",
            )
        next_val = data.get("web_enabled", "false").strip().lower() in {"1", "true", "yes", "on"}
        ctx.store.set_mcp_web_enabled(next_val)
        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="success",
            text=f"MCP HTTP endpoint {'enabled' if next_val else 'disabled'}.",
        )

    async def mcp_toggle_writes(request: Request) -> Response:
        data, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        if not ctx.store.is_mcp_writes_ceiling_open():
            return _redirect_flash(
                "/",
                flashes,
                ctx,
                kind="error",
                text="MCP writes are locked to staged_only by GARMIN_WRITE_MODE.",
            )
        next_val = data.get("writes_enabled", "false").strip().lower() in {"1", "true", "yes", "on"}
        ctx.store.set_mcp_writes_enabled(next_val)
        ctx.store.log_audit(
            source="web",
            action="toggle_mcp_writes",
            summary=f"Set MCP writes to {'enabled' if next_val else 'staged_only'}",
        )
        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="success",
            text=(
                "MCP write access enabled."
                if next_val
                else "MCP write access set to Staged Only (push from Web UI)."
            ),
        )

    async def mcp_token_rotate(request: Request) -> Response:
        _, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        try:
            new_token = ctx.store.generate_mcp_token()
        except RuntimeError as exc:
            return _redirect_flash("/", flashes, ctx, kind="error", text=str(exc))

        ctx.store.log_audit(
            source="web",
            action="rotate_mcp_token",
            summary="Generated/rotated MCP bearer token",
        )
        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="success",
            text="New MCP bearer token generated. Copy it now; it will not be shown again.",
            new_token=new_token,
        )

    async def mcp_token_revoke(request: Request) -> Response:
        _, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        try:
            ctx.store.revoke_mcp_token()
        except RuntimeError as exc:
            return _redirect_flash("/", flashes, ctx, kind="error", text=str(exc))

        ctx.store.log_audit(
            source="web",
            action="revoke_mcp_token",
            summary="Revoked MCP bearer token",
        )
        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="info",
            text="MCP bearer token revoked. /mcp will fail closed until a new token is set.",
        )

    async def plan_detail(request: Request) -> Response:
        plan_id = int(request.path_params["plan_id"])
        csrf_token, set_csrf = get_or_create_csrf_token(request)
        try:
            detail = ctx.workouts.get_plan_detail(plan_id)
        except (PlanNotFoundError, WorkoutBuildError, ValidationError) as exc:
            resp = _TEMPLATES.TemplateResponse(
                request=request,
                name="not_found.html",
                context={
                    "version": __version__,
                    "auth": ctx.gateway.auth_status(),
                    "message": str(exc),
                },
                status_code=404,
            )
            if set_csrf:
                set_csrf_cookie(resp, csrf_token, ctx.settings)
            return resp

        flash_key = request.cookies.get(FLASH_COOKIE_NAME)
        flash = flashes.pop(flash_key)
        response = _TEMPLATES.TemplateResponse(
            request=request,
            name="plan_detail.html",
            context={
                "version": __version__,
                "settings": ctx.settings,
                "auth": ctx.gateway.auth_status(),
                "detail": detail,
                "flash": flash,
                "csrf_token": csrf_token,
            },
        )
        if set_csrf:
            set_csrf_cookie(response, csrf_token, ctx.settings)
        if flash_key:
            response.delete_cookie(FLASH_COOKIE_NAME, path="/")
        return response

    async def plan_push(request: Request) -> Response:
        _, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        plan_id = int(request.path_params["plan_id"])
        try:
            result = await ctx.workouts.push_plan(plan_id, source="web")
        except (
            PlanNotFoundError,
            PlanConflictError,
            AccountMismatchError,
            LibraryLimitError,
            GarminNotAuthenticatedError,
            GarminApiError,
            WorkoutBuildError,
            ValidationError,
            RuntimeError,
        ) as exc:
            return _redirect_flash(f"/plans/{plan_id}", flashes, ctx, kind="error", text=f"Push failed: {exc}")

        count = len(result.get("results", []))
        err_count = len(result.get("errors", []))
        if err_count:
            return _redirect_flash(
                f"/plans/{plan_id}",
                flashes,
                ctx,
                kind="error",
                text=f"Synced '{result['name']}' with {err_count} error(s) ({count} succeeded).",
            )
        return _redirect_flash(
            f"/plans/{plan_id}",
            flashes,
            ctx,
            kind="success",
            text=f"Pushed plan '{result['name']}' to Garmin Connect ({count} workout operation(s)).",
        )

    async def plan_delete(request: Request) -> Response:
        data, err = await _parse_verified_form(request, ctx)
        if err is not None:
            return err
        plan_id = int(request.path_params["plan_id"])
        should_keep_past = data.get("keep_past", "").strip().lower() in {"1", "true", "yes", "on"}
        try:
            result = await ctx.workouts.delete_plan(
                plan_id,
                keep_past=should_keep_past,
                confirm=True,
                source="web",
            )
        except (
            PlanNotFoundError,
            PlanConflictError,
            AccountMismatchError,
            GarminNotAuthenticatedError,
            GarminApiError,
            RuntimeError,
        ) as exc:
            return _redirect_flash(f"/plans/{plan_id}", flashes, ctx, kind="error", text=f"Removal failed: {exc}")

        if result.get("failed_count", 0) > 0:
            return _redirect_flash(
                f"/plans/{plan_id}",
                flashes,
                ctx,
                kind="error",
                text=(
                    f"Removed {result['removed_count']} workout(s), but {result['failed_count']} failed "
                    "and remain tracked for retry."
                ),
            )
        return _redirect_flash(
            "/",
            flashes,
            ctx,
            kind="info",
            text=f"Removed {result['removed_count']} workout(s) from Garmin Connect (kept {result['kept_count']} past).",
        )

    return [
        Route("/health", health, methods=["GET"]),
        Route("/favicon.svg", favicon, methods=["GET"]),
        Route("/favicon.ico", favicon, methods=["GET"]),
        Route("/", dashboard, methods=["GET"]),
        Route("/auth/login", auth_login, methods=["POST"]),
        Route("/auth/mfa", auth_mfa, methods=["POST"]),
        Route("/auth/mfa/cancel", auth_mfa_cancel, methods=["POST"]),
        Route("/auth/import", auth_import, methods=["POST"]),
        Route("/auth/test", auth_test, methods=["POST"]),
        Route("/auth/disconnect", auth_disconnect, methods=["POST"]),
        Route("/mcp-settings/toggle", mcp_toggle, methods=["POST"]),
        Route("/mcp-settings/writes", mcp_toggle_writes, methods=["POST"]),
        Route("/mcp-settings/token/rotate", mcp_token_rotate, methods=["POST"]),
        Route("/mcp-settings/token/revoke", mcp_token_revoke, methods=["POST"]),
        Route("/plans/{plan_id:int}", plan_detail, methods=["GET"]),
        Route("/plans/{plan_id:int}/push", plan_push, methods=["POST"]),
        Route("/plans/{plan_id:int}/delete", plan_delete, methods=["POST"]),
    ]
