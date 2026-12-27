"""HTTP, Web UI, CSRF, Host, CORS, rate-limit, and end-to-end Streamable HTTP MCP tests."""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

from starlette.testclient import TestClient

from garmin_mcp.config import Settings
from garmin_mcp.runtime import build_container
from garmin_mcp.web.app import create_app
from tests.fakes import FakeGarminGateway, make_api_error


def _make_app(
    tmp_path: Path,
    *,
    mcp_token: str | None = None,
    mcp_web_enabled: bool = True,
    allowed_origins: tuple[str, ...] = (),
    rate_limit: int = 120,
) -> tuple[TestClient, FakeGarminGateway]:
    settings = Settings(
        app_url="http://localhost:8081",
        data_dir=tmp_path,
        write_mode="enabled",
        write_pacing_ms=0,
        mcp_token=mcp_token,
        mcp_web_enabled=mcp_web_enabled,
        mcp_allowed_origins=allowed_origins,
        mcp_rate_limit_per_minute=rate_limit,
    )
    fake = FakeGarminGateway()
    ctx = build_container(settings=settings, gateway=fake)
    app = create_app(ctx)
    return TestClient(app, base_url="http://localhost:8081"), fake


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


def test_health_static_assets_and_security_headers(tmp_path: Path) -> None:
    client, _ = _make_app(tmp_path)
    with client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        page = client.get("/")
        assert page.status_code == 200
        assert "Splitline" in page.text
        assert "fonts.bunny.net" not in page.text
        assert "no-store" in page.headers.get("cache-control", "")
        assert page.headers.get("x-frame-options") == "DENY"
        assert page.headers.get("referrer-policy") == "same-origin"
        assert "default-src 'self'" in page.headers.get("content-security-policy", "")

        assert client.get("/favicon.svg").status_code == 200
        assert client.get("/static/app.css").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/fonts/instrument-sans-400.woff2").status_code == 200


def test_host_header_and_csrf_protection(tmp_path: Path) -> None:
    client, _ = _make_app(tmp_path, mcp_token="a" * 40)
    with client:
        # Untrusted Host rejected with 421 on UI and /mcp
        assert client.get("/", headers={"Host": "attacker.example"}).status_code == 421
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={"Host": "attacker.example", "Authorization": f"Bearer {'a' * 40}"},
            ).status_code
            == 421
        )

        # Cross-site POST without CSRF rejected with 403
        bad = client.post(
            "/mcp-settings/writes",
            data={"writes_enabled": "false"},
            headers={"Origin": "https://evil.example"},
        )
        assert bad.status_code == 403

        # Valid same-origin POST with CSRF succeeds
        home = client.get("/")
        csrf = _extract_csrf(home.text)
        ok = client.post(
            "/mcp-settings/writes",
            data={"csrf_token": csrf, "writes_enabled": "false"},
            headers={"Origin": "http://localhost:8081"},
            follow_redirects=False,
        )
        assert ok.status_code == 303
        # No flash token leaked in URL query string
        assert "?" not in ok.headers["location"]

        # Origin: null is rejected without Sec-Fetch-Site: same-origin, allowed when same-origin + CSRF valid
        null_bad = client.post(
            "/mcp-settings/writes",
            data={"csrf_token": csrf, "writes_enabled": "true"},
            headers={"Origin": "null"},
        )
        assert null_bad.status_code == 403

        null_same = client.post(
            "/mcp-settings/writes",
            data={"csrf_token": csrf, "writes_enabled": "true"},
            headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"},
            follow_redirects=False,
        )
        assert null_same.status_code == 303


def test_mcp_auth_cors_origin_and_rate_limit(tmp_path: Path) -> None:
    client, _ = _make_app(tmp_path, rate_limit=3)
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        },
    }
    headers = {"Accept": "application/json, text/event-stream"}

    with client:
        # CORS preflight succeeds for allowed origin and rejects untrusted origin
        pre_ok = client.options("/mcp", headers={"Origin": "http://localhost:5173"})
        assert pre_ok.status_code == 204
        assert pre_ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
        assert client.options("/mcp", headers={"Origin": "https://evil.example"}).status_code == 403

        # Non-HTTP localhost scheme rejected
        assert client.options("/mcp", headers={"Origin": "ftp://localhost"}).status_code == 403

        # No token configured yet -> 401 fail closed
        r = client.post("/mcp", json=init_body, headers=headers)
        assert r.status_code == 401
        assert "Bearer" in r.headers.get("www-authenticate", "")

        # Generate token via Web UI using CSRF
        home = client.get("/")
        csrf = _extract_csrf(home.text)
        rot = client.post(
            "/mcp-settings/token/rotate",
            data={"csrf_token": csrf},
            headers={"Origin": "http://localhost:8081"},
            follow_redirects=True,
        )
        match = re.search(r'id="revealed-token"[^>]*>([^<]+)<', rot.text)
        assert match is not None
        token = match.group(1).strip()
        assert token.startswith("sgm_")

        # Valid token + trusted localhost origin -> 200 JSON-RPC initialize
        r_ok = client.post(
            "/mcp",
            json=init_body,
            headers=headers | {"Authorization": f"Bearer {token}", "Origin": "http://localhost:8081"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["result"]["serverInfo"]["name"] == "Splitline Garmin"
        assert r_ok.headers.get("access-control-allow-origin") == "http://localhost:8081"

        # Rate limit (3/min) triggers 429 on 4th request
        client.post("/mcp", json=init_body, headers=headers | {"Authorization": f"Bearer {token}"})
        r_429 = client.post("/mcp", json=init_body, headers=headers | {"Authorization": f"Bearer {token}"})
        assert r_429.status_code == 429
        assert "retry-after" in r_429.headers


def test_mcp_web_disabled_returns_404(tmp_path: Path) -> None:
    token = "a" * 40
    client, _ = _make_app(tmp_path, mcp_token=token, mcp_web_enabled=False)
    with client:
        r = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 404


def test_end_to_end_kebab_mcp_stage_web_diff_and_error_handling(tmp_path: Path) -> None:
    token = "sgm_test_bearer_token_for_end_to_end_check"
    client, fake = _make_app(tmp_path, mcp_token=token)
    mcp_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
    }
    target_date = (date.today() + timedelta(days=5)).isoformat()

    with client:
        tools_resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers=mcp_headers,
        )
        assert tools_resp.status_code == 200
        tool_names = {t["name"] for t in tools_resp.json()["result"]["tools"]}
        assert {
            "get-connection-status",
            "list-workouts",
            "get-workout",
            "list-scheduled-workouts",
            "search-strength-exercises",
            "get-activity-exercise-sets",
            "stage-plan",
            "update-staged-plan",
            "push-plan",
            "unschedule-workout",
            "delete-plan",
            "list-badge-challenges",
            "get-badge-challenge",
            "join-badge-challenge",
            "leave-badge-challenge",
            "get-running-physiology",
            "get-heart-rate-zones",
            "update-heart-rate-zones",
            "list-gear",
            "get-activity-gear",
            "assign-activity-gear",
            "list-race-events",
            "create-race-event",
            "delete-race-event",
            "create-calendar-note",
            "delete-calendar-note",
            "list-courses-and-pacepro",
            "import-course",
            "list-jetlag-trips",
            "create-jetlag-trip",
            "delete-jetlag-trip",
        } == tool_names

        stage_resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "stage-plan",
                    "arguments": {
                        "name": "Weekend Speed",
                        "workouts": [
                            {
                                "key": "sat-cruise",
                                "name": "4x1km Cruise",
                                "sport": "running",
                                "scheduled_date": target_date,
                                "steps": [
                                    {"kind": "warmup", "duration": "10m"},
                                    {
                                        "kind": "repeat",
                                        "iterations": 4,
                                        "steps": [
                                            {
                                                "kind": "interval",
                                                "distance_m": 1000,
                                                "target": {"pace_min_per_km": ["4:25", "4:15"]},
                                            },
                                            {"kind": "recovery", "duration": "90s"},
                                        ],
                                    },
                                    {"kind": "cooldown", "duration": "10m"},
                                ],
                            }
                        ],
                    },
                },
            },
            headers=mcp_headers,
        )
        assert stage_resp.status_code == 200
        structured = stage_resp.json()["result"]["structuredContent"]
        plan_id = structured["plan_id"]
        assert len(fake.workouts) == 0

        # Unknown plan returns clean HTML 404 (not raw JSON)
        not_found = client.get("/plans/99999")
        assert not_found.status_code == 404
        assert "Plan Not Found" in not_found.text

        # Detail page shows pending changes diff before push
        detail_page = client.get(f"/plans/{plan_id}")
        assert detail_page.status_code == 200
        assert "Pending Changes to Apply on Push" in detail_page.text
        assert "4x1km Cruise" in detail_page.text
        csrf = _extract_csrf(detail_page.text)

        # Garmin failure flashes cleanly instead of returning HTTP 500
        fake.fail_next_upload = make_api_error("Garmin rate limited")
        err_push = client.post(
            f"/plans/{plan_id}/push",
            data={"csrf_token": csrf},
            headers={"Origin": "http://localhost:8081"},
            follow_redirects=True,
        )
        assert err_push.status_code == 200
        assert "Push failed" in err_push.text

        # Retry succeeds
        push_resp = client.post(
            f"/plans/{plan_id}/push",
            data={"csrf_token": csrf},
            headers={"Origin": "http://localhost:8081"},
            follow_redirects=True,
        )
        assert push_resp.status_code == 200
        assert "Pushed plan" in push_resp.text
        assert len(fake.workouts) == 1
        assert len(fake.schedules) == 1
