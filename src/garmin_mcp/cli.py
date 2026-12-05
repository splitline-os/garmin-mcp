"""Command-line interface for Splitline Garmin MCP."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import uvicorn

from . import __version__
from .auth.manager import GarminAuthFlowError
from .config import Settings
from .runtime import build_container
from .web.app import create_app


def _configure_stderr_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _prompt_stderr(prompt: str) -> str:
    sys.stderr.write(prompt)
    sys.stderr.flush()
    line = sys.stdin.readline()
    return line.strip()


def _cmd_serve(args: argparse.Namespace) -> int:
    _configure_stderr_logging(args.log_level)
    settings = Settings.from_env()
    host = args.host or settings.host
    port = args.port or settings.port
    app = create_app(build_container(settings=settings))
    uvicorn.run(app, host=host, port=port, log_level=args.log_level.lower(), ws="none")
    return 0


def _cmd_stdio(args: argparse.Namespace) -> int:
    # Stdio MCP speaks JSON-RPC on stdout; send all logs to stderr.
    _configure_stderr_logging(args.log_level)
    settings = Settings.from_env()
    if not settings.mcp_enabled:
        print("MCP_ENABLED=false; refusing to start stdio MCP server.", file=sys.stderr)
        return 1
    container = build_container(settings=settings)
    container.mcp_server.run(transport="stdio")
    return 0


def _cmd_login(args: argparse.Namespace) -> int:
    _configure_stderr_logging("WARNING")
    base_settings = Settings.from_env()

    use_temp = bool(args.export) and not os.getenv("DATA_DIR")
    temp_ctx = tempfile.TemporaryDirectory(prefix="garmin-mcp-login-") if use_temp else None
    try:
        settings = (
            replace(base_settings, data_dir=Path(temp_ctx.name))
            if temp_ctx is not None
            else base_settings
        )
        container = build_container(settings=settings)

        email = args.email or _prompt_stderr("Garmin Connect email: ")
        password = getpass.getpass("Garmin Connect password: ", stream=sys.stderr)

        try:
            outcome = container.auth.start_login(email, password, is_cn=bool(args.cn))
            if outcome.status == "needs_mfa":
                if not outcome.mfa_session_id:
                    raise GarminAuthFlowError("Garmin requested MFA without a valid session ID.")
                code = _prompt_stderr("Garmin MFA code: ")
                outcome = container.auth.complete_mfa(outcome.mfa_session_id, code)
        except GarminAuthFlowError as exc:
            print(f"Login failed: {exc}", file=sys.stderr)
            return 1

        if args.export and container.auth.token_file.is_file():
            token_text = container.auth.token_file.read_text(encoding="utf-8")
            print(
                f"Authenticated as {outcome.full_name or outcome.display_name or 'Garmin user'}.",
                file=sys.stderr,
            )
            print(token_text)
        else:
            print(
                f"Authenticated as {outcome.full_name or outcome.display_name or 'Garmin user'} "
                f"(saved to {container.auth.token_file}).",
                file=sys.stderr,
            )
        return 0
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def _cmd_status(_args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    container = build_container(settings=settings)
    auth = container.auth.status()
    payload = {
        "version": __version__,
        "data_dir": str(settings.data_dir),
        "app_url": settings.app_url,
        "timezone": settings.timezone,
        "write_mode": container.store.effective_write_mode(),
        "mcp_enabled": container.store.is_mcp_enabled(),
        "mcp_web_enabled": container.store.is_mcp_web_enabled(),
        "has_mcp_token": container.store.has_mcp_token(),
        "garmin_authenticated": auth.authenticated,
        "garmin_display_name": auth.display_name,
        "garmin_region": "garmin.cn" if auth.is_cn else "garmin.com",
        "managed_plans": len(container.store.list_plans()),
    }
    print(json.dumps(payload, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="garmin-mcp",
        description="Splitline Garmin Connect workout and training-plan MCP server.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the Web UI and Streamable HTTP /mcp server.")
    serve.add_argument("--host", default=None, help="Bind host (default: HOST env or 127.0.0.1).")
    serve.add_argument("--port", type=int, default=None, help="Bind port (default: PORT env or 8081).")
    serve.add_argument("--log-level", default="INFO", help="Uvicorn/logging level.")
    serve.set_defaults(func=_cmd_serve)

    stdio = sub.add_parser("stdio", help="Run the MCP server over stdio (for local/Docker exec).")
    stdio.add_argument("--log-level", default="WARNING", help="Stderr log level.")
    stdio.set_defaults(func=_cmd_stdio)

    login = sub.add_parser(
        "login",
        help="Interactively sign in to Garmin Connect (supports MFA and --export for remote Docker hosts).",
    )
    login.add_argument("--email", default=None, help="Garmin Connect email address.")
    login.add_argument("--cn", action="store_true", help="Use Garmin China (garmin.cn).")
    login.add_argument(
        "--export",
        action="store_true",
        help="Print garmin_tokens.json to stdout without leaving local files behind.",
    )
    login.set_defaults(func=_cmd_login)

    status = sub.add_parser("status", help="Print local configuration and auth status as JSON.")
    status.set_defaults(func=_cmd_status)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    code = int(args.func(args))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
