# Changelog

## 1.0.0 (22 Dec 2026)

First release: the gateway is complete, deployed, and measured.

- **Gateway:** one MCP endpoint over Streamable HTTP in front of several MCP servers, with one merged tool list (`notes__search_notes`), routing by prefix, reconnects, retries, and timeouts.
- **Access control:** hashed API keys; per-agent permissions (read-only tools allowed by default, writes need a rule); per-agent and per-tool rate limits in Redis; idempotency keys.
- **Audit log:** every call, hash-chained and append-only in PostgreSQL, with secrets blanked.
- **Any MCP server:** paged tool lists and upstream tokens that agents never see.
- **Operations:** Docker Compose, CI on GitHub Actions with multi-arch images, HTTPS through Caddy, Prometheus and Grafana, and k6 load tests.
- **Measured:** about 6.5 ms added per call at p50, flat up to 100 calls a second; the limiter was exact under a 10x flood.
