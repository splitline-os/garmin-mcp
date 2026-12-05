"""Splitline Garmin MCP Server."""

from __future__ import annotations

import os

_RAW_VERSION = os.getenv("APP_VERSION", "").strip()
__version__ = _RAW_VERSION.lstrip("v") if _RAW_VERSION else "0.1.2"
