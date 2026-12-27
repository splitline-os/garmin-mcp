"""Domain modules and shared domain exceptions for Splitline Garmin MCP."""

from __future__ import annotations


class WriteBlockedError(PermissionError):
    """Raised when a Garmin write is blocked by write-mode policy."""
