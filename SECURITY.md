# Security Policy

## Reporting a Vulnerability

Report security vulnerabilities privately via [GitHub Security Advisories](https://github.com/splitline-php/garmin-mcp/security/advisories/new) rather than opening a public issue. Include steps to reproduce, affected versions or commits, and potential impact.

## Deployment Security

Splitline Garmin MCP holds auto-refreshing Garmin Connect OAuth tokens that can read and modify workouts and schedules on your Garmin account. When self-hosting, you are responsible for securing access to your instance:

- **Authentication & TLS**: The Web UI (`/`) has no built-in login and serves plain HTTP on port `8081`. Never expose port `8081` directly to the public internet; terminate HTTPS and enforce authentication upstream (Tailscale, Cloudflare Access, Authelia, Authentik, or reverse-proxy forward-auth).
- **Port Isolation**: The default `compose.yaml` binds loopback only (`127.0.0.1:8081:8081`) for a host-local reverse proxy. When running a containerized proxy on a shared internal Docker network, remove `ports:` entirely and proxy to `http://garmin-mcp:8081`.
- **Reverse Proxy Headers**: Behind HTTPS termination, set `APP_URL`, `TRUSTED_PROXIES`, and `SESSION_SECURE_COOKIE=true` in `.env`. Prefer your proxy's specific IP/CIDR for `TRUSTED_PROXIES`; only use `TRUSTED_PROXIES=*` when the container is network-isolated behind your proxy so clients cannot spoof `X-Forwarded-For` to bypass `MCP_RATE_LIMIT`.
- **Host & CSRF Protection**: The server validates `Host` headers against `APP_URL` and loopback, enforces `Sec-Fetch-Site` / `Origin` checks plus a `SameSite=Strict` double-submit CSRF cookie on all Web UI POST requests, and serves Web UI HTML with `Cache-Control: no-store`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, and `Content-Security-Policy: default-src 'self'`.
- **Garmin Credentials**: Passwords are never stored on disk. OAuth tokens live under `/data/garmin_tokens/garmin_tokens.json` (`0600`) in a `0700` directory, and `/data/state.sqlite` is created `0600`. Treat the `/data` volume as a secret and encrypt offsite backups. Outbound requests honor standard `HTTP_PROXY` / `HTTPS_PROXY` environment variables.

## MCP Server Security

- **Bearer Token Authority**: The Streamable HTTP `/mcp` endpoint fails closed (`401 Unauthorized`) whenever no token is configured and returns `404` when disabled. Tokens generated in the Web UI (`sgm_...`) are stored only as SHA-256 hashes plus a masked last-4 preview (`sgm_••••xxxx`). When `GARMIN_WRITE_MODE=enabled`, anyone holding the Bearer token can execute Garmin write tools. Set `GARMIN_WRITE_MODE=staged_only` (or toggle off **Allow MCP Writes to Garmin** in the UI) if you want all pushes gated on manual clicks in the Web UI.
- **Environment Hard Ceilings**: `MCP_ENABLED=false`, `MCP_WEB_ENABLED=false`, and `GARMIN_WRITE_MODE=staged_only` act as hard ceilings that cannot be loosened from the Web UI. Unrecognized `GARMIN_WRITE_MODE` values fail closed to `staged_only`.
- **Origin, CORS & Rate Limiting**: `/mcp` validates `Host` and `Origin` headers against loopback, `APP_URL`, and `MCP_ALLOWED_ORIGINS` (never set `*`), answers validated `OPTIONS` preflights cleanly, and enforces per-IP rate limiting via `MCP_RATE_LIMIT` (default `120` req/min).
- **Do Not Place HTTP Basic Auth in Front of `/mcp`**: HTTP Basic Auth consumes the `Authorization` header and breaks `Authorization: Bearer <token>`. Protect `/*` behind forward-auth and exempt only `/mcp` over HTTPS.
