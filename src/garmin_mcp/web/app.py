"""Starlette ASGI application hosting the Web UI, static assets, /health, and /mcp."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..mcp.auth import ProtectedMcpAsgiApp
from ..runtime import AppContainer, build_container
from .routes import FlashStore, build_web_routes
from .security import WebSecurityMiddleware

_STATIC_DIR = Path(__file__).parent / "static"


def create_app(container: AppContainer | None = None) -> Starlette:
    """Build the unified Starlette ASGI app serving the Web UI, /health, and /mcp."""
    ctx = container or build_container()
    flashes = FlashStore()

    mcp_http_app = ctx.mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=None,
        host="0.0.0.0",
    )
    protected_mcp = ProtectedMcpAsgiApp(mcp_http_app, ctx.settings, ctx.store)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with ctx.mcp_server.session_manager.run():
            yield

    routes = [
        *build_web_routes(ctx, flashes),
        Mount("/static", app=StaticFiles(directory=str(_STATIC_DIR)), name="static"),
        Route(
            "/mcp",
            endpoint=protected_mcp,
            methods=["GET", "POST", "DELETE", "OPTIONS"],
        ),
    ]

    app = Starlette(
        debug=False,
        routes=routes,
        middleware=[Middleware(WebSecurityMiddleware, settings=ctx.settings)],
        lifespan=lifespan,
    )
    app.state.container = ctx
    app.state.flashes = flashes
    return app
