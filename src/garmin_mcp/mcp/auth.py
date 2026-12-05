"""Fail-closed Bearer token, Host, Origin, CORS, and rate-limit ASGI wrapper for /mcp."""

from __future__ import annotations

import ipaddress
import json
import math
import time
from collections import deque
from urllib.parse import urlparse

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..config import Settings, normalize_http_origin
from ..db import StateStore

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
_CORS_ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
_CORS_ALLOW_HEADERS = "Authorization, Content-Type, Accept, MCP-Protocol-Version, MCP-Session-Id"
_CORS_EXPOSE_HEADERS = "MCP-Session-Id"


def is_origin_allowed(origin: str, settings: Settings) -> bool:
    """Validate an HTTP/HTTPS Origin header against loopback, APP_URL, and MCP_ALLOWED_ORIGINS."""
    normalized = normalize_http_origin(origin)
    if normalized is None:
        return False
    parsed = urlparse(normalized)
    hostname = (parsed.hostname or "").lower()
    if hostname in _LOCAL_HOSTS or f"[{hostname}]" in _LOCAL_HOSTS:
        return True
    return normalized in settings.trusted_origins


def is_host_allowed(host_header: str | None, settings: Settings) -> bool:
    """Validate Host header against allowed hostnames (ignoring port)."""
    if not host_header or not host_header.strip():
        return False
    raw = host_header.strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        hostname = raw[: end + 1]
    else:
        hostname = raw.split(":", 1)[0]
    return hostname in settings.allowed_hosts


def _extract_header(scope: Scope, target: bytes) -> str | None:
    found: str | None = None
    for key, value in scope.get("headers", ()):
        if isinstance(key, bytes) and isinstance(value, bytes) and key.lower() == target:
            decoded = value.decode("latin-1")
            if found is not None:
                return ""
            found = decoded
    return found


def _is_trusted_proxy(client_ip: str, trusted: tuple[str, ...]) -> bool:
    if not trusted or not client_ip:
        return False
    if "*" in trusted:
        return True
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return client_ip in trusted
    for entry in trusted:
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def _client_ip(scope: Scope, settings: Settings) -> str:
    client = scope.get("client")
    peer = str(client[0]) if isinstance(client, tuple) and client else "unknown"
    if _is_trusted_proxy(peer, settings.trusted_proxies):
        xff = _extract_header(scope, b"x-forwarded-for")
        if xff:
            first = xff.split(",", 1)[0].strip()
            if first:
                return first
    return peer


class _SlidingWindowLimiter:
    """In-memory per-IP 60-second sliding-window rate limiter."""

    def __init__(self, limit_per_minute: int) -> None:
        self._limit = max(1, limit_per_minute)
        self._buckets: dict[str, deque[float]] = {}

    def check(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - 60.0
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) > 2048:
                stale = [k for k, q in self._buckets.items() if not q or q[-1] < cutoff]
                for k in stale:
                    self._buckets.pop(k, None)
            bucket = deque()
            self._buckets[key] = bucket

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= self._limit:
            retry_after = max(1, math.ceil(60.0 - (now - bucket[0])))
            return False, retry_after

        bucket.append(now)
        return True, 0


async def _send_response(
    send: Send,
    status: int,
    body: bytes = b"",
    *,
    content_type: str | None = "application/json",
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    headers: list[tuple[bytes, bytes]] = []
    if content_type is not None:
        headers.append((b"content-type", content_type.encode("latin-1")))
    headers.append((b"content-length", str(len(body)).encode("ascii")))
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def _send_json_error(
    send: Send,
    status: int,
    message: str,
    *,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body = json.dumps({"message": message}).encode("utf-8")
    await _send_response(send, status, body, extra_headers=extra_headers)


class ProtectedMcpAsgiApp:
    """ASGI wrapper enforcing Host, Origin/CORS, rate limit, ceiling, and fail-closed Bearer auth."""

    def __init__(self, inner: ASGIApp, settings: Settings, store: StateStore) -> None:
        self._inner = inner
        self._settings = settings
        self._store = store
        self._limiter = _SlidingWindowLimiter(settings.mcp_rate_limit_per_minute)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._inner(scope, receive, send)
            return

        if not self._store.is_mcp_web_enabled():
            await _send_json_error(send, 404, "Garmin MCP web endpoint is disabled.")
            return

        host = _extract_header(scope, b"host")
        if not is_host_allowed(host, self._settings):
            await _send_json_error(send, 421, "Untrusted Host header.")
            return

        origin = _extract_header(scope, b"origin")
        cors_headers: list[tuple[bytes, bytes]] = []
        if origin is not None:
            if not is_origin_allowed(origin, self._settings):
                await _send_json_error(send, 403, f"Origin {origin!r} is not allowed.")
                return
            cors_headers = [
                (b"access-control-allow-origin", origin.encode("latin-1")),
                (b"access-control-expose-headers", _CORS_EXPOSE_HEADERS.encode("latin-1")),
                (b"vary", b"Origin"),
            ]

        method = str(scope.get("method", "GET")).upper()
        if method == "OPTIONS":
            preflight_headers = [
                *cors_headers,
                (b"access-control-allow-methods", _CORS_ALLOW_METHODS.encode("latin-1")),
                (b"access-control-allow-headers", _CORS_ALLOW_HEADERS.encode("latin-1")),
                (b"access-control-max-age", b"600"),
            ]
            await _send_response(send, 204, b"", content_type=None, extra_headers=preflight_headers)
            return

        allowed, retry_after = self._limiter.check(_client_ip(scope, self._settings))
        if not allowed:
            await _send_json_error(
                send,
                429,
                "MCP rate limit exceeded.",
                extra_headers=[
                    *cors_headers,
                    (b"retry-after", str(retry_after).encode("ascii")),
                ],
            )
            return

        if not self._store.has_mcp_token():
            await _send_json_error(
                send,
                401,
                f"MCP bearer token is not configured. Set MCP_TOKEN or generate one at {self._settings.app_url}.",
                extra_headers=[
                    *cors_headers,
                    (b"www-authenticate", b'Bearer realm="mcp", error="invalid_token"'),
                ],
            )
            return

        auth_header = _extract_header(scope, b"authorization")
        token: str | None = None
        if auth_header and auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()

        if not self._store.verify_mcp_token(token):
            await _send_json_error(
                send,
                401,
                "Invalid or missing MCP bearer token.",
                extra_headers=[
                    *cors_headers,
                    (b"www-authenticate", b'Bearer realm="mcp", error="invalid_token"'),
                ],
            )
            return

        if not cors_headers:
            await self._inner(scope, receive, send)
            return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                headers.extend(cors_headers)
                message = {**message, "headers": headers}
            await send(message)

        await self._inner(scope, receive, send_with_cors)
