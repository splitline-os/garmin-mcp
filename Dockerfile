# syntax=docker/dockerfile:1.7

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm AS runtime

LABEL org.opencontainers.image.title="Splitline Garmin MCP" \
      org.opencontainers.image.description="Self-hosted Garmin Connect workout and training-plan MCP server for Splitline." \
      org.opencontainers.image.source="https://github.com/splitline-php/garmin-mcp" \
      org.opencontainers.image.licenses="MIT"

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid appuser --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data

WORKDIR /app

COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv

ARG APP_VERSION=dev

ENV PATH="/app/.venv/bin:${PATH}" \
    APP_VERSION=${APP_VERSION} \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    HOST=0.0.0.0 \
    PORT=8081 \
    APP_URL=http://localhost:8081 \
    GARMIN_WRITE_MODE=enabled \
    OTEL_SDK_DISABLED=true \
    OTEL_PROPAGATORS=none

USER appuser
EXPOSE 8081
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8081\")}/health', timeout=3)" || exit 1

CMD ["garmin-mcp", "serve"]
