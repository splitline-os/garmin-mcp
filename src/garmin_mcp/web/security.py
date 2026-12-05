"""Web UI security middleware: Host validation, CSRF protection, and strict headers."""

from __future__ import annotations

import hmac
import secrets

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..config import Settings, normalize_http_origin
from ..mcp.auth import is_host_allowed

CSRF_COOKIE_NAME = "garmin_mcp_csrf"
FLASH_COOKIE_NAME = "garmin_mcp_flash"
MFA_COOKIE_NAME = "garmin_mcp_mfa"

_CSP_HEADER = (
    "default-src 'self'; "
    "style-src 'self'; "
    "script-src 'self'; "
    "font-src 'self'; "
    "img-src 'self' data:; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def get_or_create_csrf_token(request: Request) -> tuple[str, bool]:
    """Return (token, should_set_cookie)."""
    existing = request.cookies.get(CSRF_COOKIE_NAME)
    if existing and len(existing) >= 32:
        return existing, False
    return new_csrf_token(), True


def set_csrf_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="strict",
        secure=settings.session_secure_cookie,
        path="/",
    )


def verify_web_csrf(request: Request, submitted_token: str | None, settings: Settings) -> str | None:
    """Validate Sec-Fetch-Site, Origin/Referer, and double-submit CSRF token. Returns error or None."""
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        return "Cross-site form submission rejected."

    request_origin = normalize_http_origin(f"{request.url.scheme}://{request.headers.get('host', '')}")
    allowed_origins = set(settings.trusted_origins)
    if request_origin:
        allowed_origins.add(request_origin)

    origin = request.headers.get("origin")
    if origin is not None:
        if origin.strip().lower() == "null":
            if sec_fetch_site != "same-origin":
                return "Cross-origin form submission rejected."
        else:
            normalized = normalize_http_origin(origin)
            if not normalized or normalized not in allowed_origins:
                return "Cross-origin form submission rejected."
    else:
        referer = request.headers.get("referer")
        if referer is not None:
            normalized_ref = normalize_http_origin(referer)
            if not normalized_ref or normalized_ref not in allowed_origins:
                return "Untrusted Referer header."

    cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
    if not cookie_token or not submitted_token:
        return "Missing CSRF token. Reload the page and try again."
    if not hmac.compare_digest(cookie_token, submitted_token):
        return "Invalid CSRF token. Reload the page and try again."
    return None


class WebSecurityMiddleware:
    """Enforces Host allow-list and strict security headers on all non-/mcp HTTP routes."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self._app = app
        self._settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        if path == "/mcp":
            await self._app(scope, receive, send)
            return

        host_header: str | None = None
        for key, value in scope.get("headers", ()):
            if key.lower() == b"host":
                host_header = value.decode("latin-1")
                break

        if path != "/health" and not is_host_allowed(host_header, self._settings):
            resp = JSONResponse({"message": "Untrusted Host header."}, status_code=421)
            await resp(scope, receive, send)
            return

        is_static = path.startswith("/static/") or path in {"/favicon.svg", "/favicon.ico"}

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "same-origin")
                if not is_static:
                    headers["Cache-Control"] = "no-store, max-age=0"
                    headers["Pragma"] = "no-cache"
                    headers.setdefault("Content-Security-Policy", _CSP_HEADER)
                else:
                    headers.setdefault("Cache-Control", "public, max-age=86400")
            await send(message)

        await self._app(scope, receive, send_with_headers)
