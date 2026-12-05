"""Environment-backed configuration with fail-closed security ceilings."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

WriteMode = Literal["enabled", "staged_only"]

_LOGGER = logging.getLogger(__name__)
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off", ""}
_ENABLED_WRITE_MODES = {"", "enabled", "true", "1", "on"}
_STAGED_WRITE_MODES = {"staged_only", "staged", "web_only", "false", "0", "off", "disabled"}


def parse_bool_env(name: str, default: bool) -> bool:
    """Parse a boolean environment variable, failing closed on invalid values."""
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    return False


def parse_int_env(name: str, default: int, *, minimum: int = 0) -> int:
    """Parse an integer environment variable safely."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, value)


def parse_write_mode(raw: str | None) -> WriteMode:
    """Parse GARMIN_WRITE_MODE ceiling, failing closed to 'staged_only' on unknown values."""
    if raw is None:
        return "enabled"
    normalized = raw.strip().lower()
    if normalized in _ENABLED_WRITE_MODES:
        return "enabled"
    if normalized in _STAGED_WRITE_MODES:
        return "staged_only"
    _LOGGER.warning(
        "Unrecognized GARMIN_WRITE_MODE=%r; failing closed to 'staged_only'.",
        raw,
    )
    return "staged_only"


def parse_csv_env(name: str) -> tuple[str, ...]:
    """Parse a comma-separated environment variable into trimmed non-empty strings."""
    raw = os.getenv(name, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def normalize_http_origin(raw: str) -> str | None:
    """Normalize an HTTP/HTTPS origin, dropping default ports (:80/:443)."""
    try:
        parsed = urlparse(raw.strip())
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def parse_timezone_env() -> str:
    """Resolve display timezone from TIMEZONE or TZ, falling back to UTC."""
    for var in ("TIMEZONE", "TZ"):
        raw = os.getenv(var, "").strip()
        if raw:
            try:
                ZoneInfo(raw)
                return raw
            except Exception:
                _LOGGER.warning("Invalid %s=%r; falling back to UTC.", var, raw)
    return "UTC"


def default_data_dir() -> Path:
    """Resolve the default persistent data directory."""
    env_dir = os.getenv("DATA_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir.strip()).expanduser()
    if Path("/data").is_dir() and os.access("/data", os.W_OK):
        return Path("/data")
    return Path.cwd() / "data"


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable runtime settings resolved from environment variables."""

    app_url: str = "http://localhost:8081"
    splitline_url: str = "http://localhost:8080"
    host: str = "127.0.0.1"
    port: int = 8081
    timezone: str = "UTC"
    data_dir: Path = field(default_factory=default_data_dir)
    write_mode: WriteMode = "enabled"
    write_pacing_ms: int = 500
    library_soft_limit: int = 480
    library_hard_limit: int = 500
    mcp_enabled: bool = True
    mcp_web_enabled: bool = True
    mcp_token: str | None = None
    mcp_allowed_origins: tuple[str, ...] = ()
    mcp_rate_limit_per_minute: int = 120
    trusted_proxies: tuple[str, ...] = ()
    session_secure_cookie: bool = False
    mfa_ttl_seconds: int = 600

    @classmethod
    def from_env(cls) -> Settings:
        """Build settings from current process environment variables."""
        raw_token = os.getenv("MCP_TOKEN")
        token = raw_token.strip() if raw_token and raw_token.strip() else None
        raw_app_url = os.getenv("APP_URL", "http://localhost:8081").strip().rstrip("/")
        app_url = raw_app_url if normalize_http_origin(raw_app_url) else "http://localhost:8081"
        raw_splitline = os.getenv("SPLITLINE_URL", "http://localhost:8080").strip().rstrip("/")
        splitline_url = (
            raw_splitline if normalize_http_origin(raw_splitline) else "http://localhost:8080"
        )
        default_secure = app_url.lower().startswith("https://")
        return cls(
            app_url=app_url,
            splitline_url=splitline_url,
            host=os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=parse_int_env("PORT", 8081, minimum=1),
            timezone=parse_timezone_env(),
            data_dir=default_data_dir(),
            write_mode=parse_write_mode(os.getenv("GARMIN_WRITE_MODE")),
            write_pacing_ms=parse_int_env("GARMIN_WRITE_PACING_MS", 500, minimum=0),
            library_soft_limit=parse_int_env("GARMIN_LIBRARY_SOFT_LIMIT", 480, minimum=1),
            library_hard_limit=parse_int_env("GARMIN_LIBRARY_HARD_LIMIT", 500, minimum=1),
            mcp_enabled=parse_bool_env("MCP_ENABLED", True),
            mcp_web_enabled=parse_bool_env("MCP_WEB_ENABLED", True),
            mcp_token=token,
            mcp_allowed_origins=parse_csv_env("MCP_ALLOWED_ORIGINS"),
            mcp_rate_limit_per_minute=parse_int_env("MCP_RATE_LIMIT", 120, minimum=1),
            trusted_proxies=parse_csv_env("TRUSTED_PROXIES"),
            session_secure_cookie=parse_bool_env("SESSION_SECURE_COOKIE", default_secure),
            mfa_ttl_seconds=parse_int_env("GARMIN_MFA_TTL_SECONDS", 600, minimum=60),
        )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.sqlite"

    @property
    def tokenstore_dir(self) -> Path:
        return self.data_dir / "garmin_tokens"

    @property
    def mcp_endpoint_url(self) -> str:
        return f"{self.app_url}/mcp"

    @property
    def is_env_token_weak(self) -> bool:
        return self.mcp_token is not None and len(self.mcp_token) < 32

    @property
    def trusted_origins(self) -> set[str]:
        """Normalized HTTP/HTTPS origins trusted for Web UI and /mcp Origin checks."""
        origins: set[str] = set()
        app_origin = normalize_http_origin(self.app_url)
        if app_origin:
            origins.add(app_origin)
        for raw in self.mcp_allowed_origins:
            if raw == "*":
                continue
            normalized = normalize_http_origin(raw)
            if normalized:
                origins.add(normalized)
        return origins

    @property
    def allowed_hosts(self) -> list[str]:
        """Hostnames permitted in Host headers (loopback + APP_URL + MCP_ALLOWED_ORIGINS)."""
        hosts: set[str] = {"localhost", "127.0.0.1", "[::1]", "testserver"}
        for candidate in (self.app_url, *self.mcp_allowed_origins):
            if candidate == "*":
                continue
            try:
                parsed = urlparse(candidate)
            except ValueError:
                continue
            if parsed.hostname:
                host = parsed.hostname.lower()
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                hosts.add(host)
        return sorted(hosts)
