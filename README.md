# mcp-gateway

[![CI](https://github.com/kmantri121/mcp-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/kmantri121/mcp-gateway/actions/workflows/ci.yml)

**One control point for AI agents' tool calls.** Agents connect to the gateway instead of to each MCP server. Every tool call is authenticated, checked against that agent's permissions, rate-limited, forwarded with a timeout, and written to a tamper-evident audit log.

![How the gateway works: an allowed call, a denied call, and a rate-limited call](docs/demo/flow.svg)

**Live:** `https://kmantri-mcp.duckdns.org/mcp` (needs an API key), with a Grafana dashboard at `/grafana/` behind two passwords.

![Demo: an agent's calls through the gateway](docs/demo/demo.svg)

*Real output of [`docs/demo/demo.py`](docs/demo/demo.py): no key is refused, a write the agent may use goes through, a tool it may not use is treated as unknown, and back-to-back calls hit the rate limit.*

## Architecture

```mermaid
flowchart LR
    A[AI agent<br/>e.g. Claude Code] -->|HTTPS + API key| C[Caddy]
    C --> G
    subgraph G[Gateway]
        direction LR
        K[1. API key] --> P[2. Permission] --> R[3. Rate limit] --> F[4. Forward<br/>with timeout] --> L[5. Audit log]
    end
    F --> N[Notes MCP server]
    F --> FS[Filesystem MCP server]
    G -.->|keys, rules, audit rows| DB[(PostgreSQL)]
    G -.->|token buckets| RD[(Redis)]
    PR[Prometheus + Grafana] -.->|/metrics every 5 s| G
```

## Results

- **About 6.5 ms added per call** at p50 (8.7 ms through the gateway, 2.2 ms direct), flat from 10 to 100 calls a second, 0 failures in about 18,000 calls. Measured with k6 on the live server ([details](#load-test-k6)).
- **An exact limiter under a 10x flood:** 119 of 601 calls allowed against 60 a minute, which is a full bucket of 60 plus 59 seconds of refill.
- **199 fast tests and 49 full-system tests** run on every push (GitHub Actions); the image is published for amd64 and arm64.
- **Used by a real client:** Claude Code calls the live gateway as its own agent, with read-only tools plus one write.

## What it does

- **API keys:** stored only as SHA-256 hashes, shown once, revocable by label.
- **Permissions per agent:** read-only tools are allowed by default, writes need a rule, destructive tools need explicit approval, even if a server mislabels its own tools. Tools an agent can't use are left out of its tool list.
- **Rate limits:** token buckets in Redis, per agent and per tool, taken in one Lua script so simultaneous calls can't both get the last token. If Redis is slow (over 0.1 s), calls go ahead, so the limiter's outage isn't the gateway's.
- **Audit log:** every call, hash-chained, with secrets blanked; the gateway's database login can only append.
- **Idempotency keys:** a retried write returns the first result instead of running twice.
- **Any MCP server:** one merged tool list (`notes__search_notes`), paged tool lists, and upstream tokens that agents never see.
- **Monitoring:** calls, latency, refusals, and upstream health in Prometheus and Grafana, dashboard kept as code.

**Built with:** Python 3.12, the MCP Python SDK, PostgreSQL 18, Redis, Docker Compose, Caddy, AWS EC2 (ARM), GitHub Actions, Prometheus, Grafana, k6.

## Threat model

**Assumed hostile:** anyone on the internet, any agent (a key holder may misbehave or be compromised), and what upstream servers say about their own tools.

- **Only one way in:** port 443 is the only open port, Caddy forwards only `/mcp`, and every request needs a key. The upstream servers, PostgreSQL, and Redis have no published ports.
- **A stolen database can't log in:** keys are stored as SHA-256 hashes.
- **A misbehaving agent is contained:** it gets only the tools its rules allow (writes are off by default), its calls are rate-limited, and each one is in the audit log.
- **A lying server is contained:** a tool's read-only label can only open the safe default; a deny rule always wins.
- **Upstream tokens stay server-side:** the gateway adds them to its own requests; agents never see them.
- **Tampering shows:** the audit log is hash-chained, and the gateway's database login can only append to it.
- **Browser attacks:** a Host allow-list blocks DNS rebinding.
- **Containers:** non-root, read-only filesystems, no Linux capabilities, memory caps.

**Not covered:** a stolen key works until it is revoked (there is no expiry yet); the limiter fails open if Redis is unreachable; tool results are passed through unchanged, so prompt injection inside a note or file reaches the agent; and one server is a single point of failure.

Every design decision, with its trade-offs, is in [DECISIONS.md](DECISIONS.md); the timeline is in [PLAN.md](PLAN.md).

## Status

Phases 1 to 4 are done: gateway core, access control, any-server support, CI, and the deploy with monitoring and a load test (a demo video is optional and not made yet). Next: MCP resources and prompts, and questions from a server mid-call. See [PLAN.md](PLAN.md).

## Requirements

- Docker with Compose (developed on OrbStack)
- [uv](https://docs.astral.sh/uv/) for local Python work (Python 3.12, MCP Python SDK pinned to `mcp==2.3.0`)

## Run it

First time only, create `.env` with the two database passwords and the Redis password (it's git-ignored):

```bash
cp .env.example .env
# then replace every "change-me" value, e.g. with: python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Then:

```bash
docker compose up -d --build
```

This also runs any pending database migrations (the `migrate` service runs them and exits).

Agents connect to the gateway at `http://localhost:8000/mcp` (Streamable HTTP), bound to the Mac's loopback only. It's the only way in: the upstream servers have no published ports.

### API keys

Every request to `/mcp` needs `Authorization: Bearer gw_...`; anything else gets 401. Create an agent and a key with the admin command (it never runs with `up`):

```bash
docker compose run --rm admin create-agent research-bot --owner karan
docker compose run --rm admin create-key research-bot   # prints the key once
docker compose run --rm admin list-keys                 # labels and status, never keys
docker compose run --rm admin revoke-key gw_Q3v9k       # by the 8-character label
```

The gateway picks up a new or revoked key within 30 seconds. Only a SHA-256 hash and the first 8 characters of each key are stored, and every admin change is recorded in the `events` table with who made it.

### Permissions

With no rules, an agent may use only the tools their server labels read-only (`readOnlyHint`). Writes and destructive tools need an allow rule, and a deny rule beats everything, including the label:

```bash
docker compose run --rm admin allow research-bot notes add_note     # one tool
docker compose run --rm admin allow research-bot fs                 # every tool on fs
docker compose run --rm admin deny research-bot notes delete_note
docker compose run --rm admin remove-rule research-bot notes add_note
docker compose run --rm admin list-rules
```

Each agent's tool list shows only what it may call, and a denied call gets the same "Unknown tool" answer as a tool that doesn't exist; the real reason is in the gateway's log. Changes apply within 30 seconds. After changing the admin code, rebuild it with `docker compose build admin` (`up --build` skips it).

### Rate limits

Every call takes a token from two buckets: the agent's overall bucket and its bucket for that tool. A limit is calls per minute; the bucket holds that many and refills at that rate. The defaults are 120 a minute overall and 60 per tool (`RATE_LIMIT_PER_MINUTE`, `RATE_LIMIT_PER_TOOL_PER_MINUTE`). Overrides for one agent:

```bash
docker compose run --rm admin limit research-bot 30/min                 # overall
docker compose run --rm admin limit research-bot notes add_note 5/min   # one tool
docker compose run --rm admin remove-limit research-bot notes add_note
docker compose run --rm admin list-limits
```

The buckets live in Redis. One Lua script takes a token from both or neither, and Redis runs it as a single step, so calls arriving at the same moment can't slip past the limit. Only calls that pass the permission check and are actually sent spend a token.

A limited call gets a tool error the agent's model can read: `Rate limited: too many calls to notes__add_note. Try again in 4 seconds.` (also as data: `{"error": "rate_limited", "limit": "tool", "retry_after_seconds": 4}`).

If Redis is down or takes more than 0.1 seconds, calls go through without limits (fail open); the gateway logs it, records an event, and shows it in `/health`. A Redis restart (all buckets back to full) is logged too.

Already running the stack from before rate limits? Add `REDIS_PASSWORD` to your `.env` first (see `.env.example`).

### Audit log

Every call gets a row in `audit_log`: who, which tool, allowed or denied (with the real reason), the result, and how long it took. Secrets in the arguments are blanked, by field name (`password`, `api_key`, ...) and by shape (`gw_...` keys, `Bearer ...`, private keys), and text over 1 KB is stored as its size and hash.

A call to a tool that isn't read-only is only sent once its "started" row is saved, so a crash can't lose the record of a change. Each row also stores the previous row's hash. To check that nothing was edited or deleted, and to list calls that started but never finished:

```bash
docker compose run --rm admin verify-audit
```

### What kinds of MCP server work

Any MCP server reachable over Streamable HTTP, added as a row in `upstreams`; nothing in the gateway is specific to notes or files. The gateway reads every page of a server's tool list (up to 100 pages; a server whose pages never end, or that repeats a cursor, is marked down). A server that needs its own token works too (see Upstream credentials below). Known limits, being worked on in order (see PLAN.md, Phase 2b): only tools pass through, not resources or prompts; a server's questions in the middle of a call don't reach the agent. A server that only speaks stdio needs an adapter in front, as Filesystem has.

### Upstream credentials

For a server that needs its own token (GitHub's, an API key), put the token in `upstream-secrets.env` (git-ignored; copy `upstream-secrets.env.example`), restart the gateway, and name the variable in the server's row:

```bash
echo 'UPSTREAM_GITHUB_TOKEN=ghp_...' >> upstream-secrets.env
docker compose up -d gateway
# then, as migrator:
UPDATE upstreams SET auth_env = 'UPSTREAM_GITHUB_TOKEN' WHERE name = 'github';
```

- The database holds only the variable's name, never the token, so a dump or a leaked database login doesn't expose it.
- The token goes as `Authorization: Bearer <token>`, or as is in another header if `auth_header` is set (`X-API-Key`).
- Names must start with `UPSTREAM_`, so a row can't make the gateway send its own `PGPASSWORD` to a server. Headers the MCP connection needs (`Host`, `Mcp-Session-Id`, ...) are refused.
- Only the gateway container reads that file, not the other passwords in `.env`. Headers an agent sends are never forwarded upstream.
- A missing token, or a server answering 401 or 403, marks only that upstream down, with a reason that says which (`credential rejected (HTTP 401)`). A new token needs a gateway restart.

### Idempotency keys

An agent that may retry a write can send a key in the call's `_meta`, and the same key with each retry:

```python
await client.call_tool("notes__add_note", {"text": "Buy milk"}, meta={"idempotency-key": "add-milk-7f3a"})
```

The gateway sends a call with a given key at most once, whatever the upstream. A retry gets the first call's answer (waiting for it if it's still running), and is refused if the first call's outcome is unknown, because it may have run. The same key with different arguments is refused as a mistake. Keys count for 24 hours, and read-only tools ignore them.

`GET http://localhost:8000/health` shows whether each upstream is connected, for example `{"status": "ok", "upstreams": {"notes": "up", "fs": "up"}, "database": {"status": "up", "settings_age_seconds": 12, "queued_rows": 0}, "redis": "up"}`.

- `docker compose down` stops everything and keeps saved notes and exported files.
- `docker compose down -v` also deletes them, and the database (the `notes-data`, `exports`, and `pgdata` volumes).

### Monitoring: Prometheus and Grafana

The gateway serves numbers at `/metrics`: calls by upstream, tool, and outcome (ok, tool_error, denied, rate_limited, unavailable, unknown), call latency as a histogram, 401s, and whether each upstream, PostgreSQL, and Redis is up, plus the audit queue. Prometheus reads them every 5 seconds and Grafana draws them on a ready-made dashboard (`deploy/monitoring/`).

```bash
# add GRAFANA_ADMIN_PASSWORD to .env, then:
docker compose -f compose.yaml -f compose.monitoring.yaml up -d
open http://localhost:3000            # user admin; the "MCP Gateway" dashboard opens first
```

- **Opt-in:** a separate file, so the everyday stack stays as light as before. Prometheus keeps 7 days (256 MB cap); Grafana 512 MB.
- **`/metrics` is never public:** no key needed, but Caddy forwards only `/mcp`, and on the Mac the port is on 127.0.0.1.
- **On the server, Grafana is at `/grafana/` behind two locks:** a Caddy password (stored as a base64 bcrypt hash), then Grafana's own login. No sign-up, no anonymous viewers.
- **Labels stay bounded:** a tool name an agent made up is counted as `unknown`, and there's no agent label (per-agent detail is in the audit log).

### Load test (k6)

Two k6 scripts in `loadtest/` run as a throwaway container inside the stack's Docker network, so no internet delay is mixed into the numbers and nothing is installed.

```bash
A="docker compose run --rm admin"
$A create-agent loadtest --owner me
$A limit loadtest 1000000/min && $A limit loadtest notes search_notes 1000000/min   # so the limiter stays out of the way
$A create-key loadtest
$A create-agent limittest --owner me && $A limit limittest notes search_notes 60/min && $A create-key limittest
# wait 30 seconds for the gateway to load them, then:
K6="docker run --rm --network mcp-gateway_default -v $PWD/loadtest:/scripts:ro grafana/k6:2.4.0"
$K6 run -e GATEWAY_KEY=gw_... /scripts/gateway.js   # loadtest's key
$K6 run -e GATEWAY_KEY=gw_... /scripts/limit.js     # limittest's key
```

- **`gateway.js`, the gateway's cost:** the same `search_notes` call sent straight to the notes server and through the gateway, at 10, 50, and 100 calls a second for a minute each. The difference is what the gateway adds.
- **`limit.js`, the limiter's accuracy:** 10 calls a second for a minute against a 60-a-minute limit. A full bucket (60) plus a minute of refill (60) should let about 120 through.
- **Results** (22 Dec, on the live `t4g.small`: 2 ARM CPUs, k6 on the same machine):

| Calls/s | Path | p50 | p95 | p99 | Calls | Failed |
|---|---|---|---|---|---|---|
| 10 | direct | 2.2 ms | 2.9 ms | 4.7 ms | 601 | 0 |
| 10 | gateway | 8.7 ms | 12.9 ms | 28.8 ms | 601 | 0 |
| 50 | direct | 2.2 ms | 2.9 ms | 4.8 ms | 3,001 | 0 |
| 50 | gateway | 8.5 ms | 12.8 ms | 56.5 ms | 3,001 | 0 |
| 100 | direct | 2.1 ms | 3.0 ms | 352 ms | 5,948 | 0 |
| 100 | gateway | 8.8 ms | 67.8 ms | 206 ms | 5,992 | 0 |

  The gateway adds about **6.5 ms at p50**, flat from 10 to 100 calls a second, with no failures in about 18,000 calls. At 100 a second the small server itself strains (even direct calls had a 1.2 s worst case, and k6 couldn't send about 50 on time), so the p95 rise there is the machine, not only the gateway.
- **Limiter under a flood:** 601 calls in a minute against 60 a minute: **119 allowed** (a full bucket of 60, plus 59 seconds of refill), 482 refused, 0 errors.

### Test with MCP Inspector

```bash
npx @modelcontextprotocol/inspector
```

Open the link it prints, set **Transport Type** to **Streamable HTTP** (not STDIO, which starts a separate local server), set the URL to `http://localhost:8000/mcp`, add the header `Authorization` with the value `Bearer gw_...` (your key), then **Connect** and open **Tools**.

Without the browser:

```bash
npx @modelcontextprotocol/inspector --cli http://localhost:8000/mcp --transport http --method tools/list \
  --header "Authorization: Bearer gw_..."
```

## Gateway

- **One tool list.** Every upstream tool appears with its upstream's name as a prefix: `notes__search_notes`, `fs__write_file`. A double underscore, because model APIs allow only `a-z A-Z 0-9 _ -` in tool names. Descriptions, schemas, and hint labels pass through unchanged.
- **Routing.** A call goes to the upstream named by its prefix, and only for tools that upstream listed. Anything else is refused as an unknown tool.
- **Upstreams** are rows in the database's `upstreams` table; the name becomes the prefix. The gateway rereads the table every 30 seconds, so adding, changing, or disabling one needs no restart:
  `docker compose exec postgres psql -U migrator -d gateway -c "update upstreams set disabled_at = now() where name = 'fs'"`
- **Database outages.** Settings are a copy in memory, and log rows wait in an in-memory queue, so agents keep working through a short outage. After 5 minutes without a refresh, or with 10,000 rows waiting, the gateway fails closed and refuses calls. At startup it waits for the database.
- **Clean shutdown.** On `docker compose stop` or a restart, the gateway gives agent requests still in progress up to 3 seconds, then writes every waiting log row (up to 5 seconds), all inside Docker's 10-second stop window. Rows it couldn't save, for example with the database down, are counted in the log. A sudden kill (out of memory, power loss) can still lose rows that were waiting.
- **One long-lived connection per upstream,** shared by every agent call, each in its own background task so one failing connection can't affect the rest.
- **Health check.** The gateway asks each upstream for its tool list every 10 seconds (5 s to answer), so a dead upstream is noticed before an agent trips over it, and a tool that was added, removed, or relabelled is picked up. Not a ping: the 2026-07-28 MCP protocol removed it. The checks also keep the Filesystem server's 30-minute idle session alive.
- **When an upstream is down** the gateway still starts, hides that upstream's tools, fails its calls at once with a clear message, and reconnects in the background (1 s, 2 s, 4 s ... up to 30 s apart).
- **Retries.** A call is retried once, after reconnecting, only when the upstream said it never ran it (an expired session). After a timeout or a dropped connection it's reported as "may or may not have run", and not retried.
- **Timeouts.** Each forwarded call gets 30 seconds.
- **Roots** are never offered to upstreams, so no agent can change which folders the Filesystem server may use.
- **Access:** every request needs an API key, each call is checked against the agent's permissions and rate limits (see below), and the gateway is reachable only from this Mac.

## Notes MCP server

A small upstream written for this project.

| Tool | Input | Returns | Kind |
| --- | --- | --- | --- |
| `search_notes` | `query`: 1 to 200 characters; `limit`: 1 to 50, default 10 | Notes containing the query, case-insensitive, newest first | Read |
| `add_note` | `text`: 1 to 2000 characters, not blank | The saved note: `id`, `text`, `created_at` | Write |
| `delete_note` | `note_id`: 1 or more | The deleted note | Destructive |

- Each tool carries MCP hint labels (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`). The gateway will use them as defaults, not as the final word.
- Notes are saved to `/data/notes.json` on the `notes-data` volume after every change. The file is written to a temp file and renamed into place, so a crash never leaves it half-written. A corrupt file stops the server at startup instead of being overwritten.
- Ids only go up, so an id is never reused after a delete or a restart. The next id is saved in the file with the notes (`{"next_id": ..., "notes": [...]}`); files in the older plain-list format still load and are converted on the next save.
- Invalid input returns a tool error (`isError: true`) with the reason, rather than crashing the server.
- Requests whose `Host` isn't on its allow-list are rejected with HTTP 421 (DNS-rebinding protection). `ALLOWED_HOSTS` in `compose.yaml` adds `notes:*`, the name the gateway uses inside Docker.
- `GET /health` returns `{"status": "ok"}` and backs the container's healthcheck.

## Filesystem MCP server

The official [`@modelcontextprotocol/server-filesystem`](https://www.npmjs.com/package/@modelcontextprotocol/server-filesystem) (1.0.0), an upstream this project did not write.

- It speaks stdio only, so [Supergateway](https://github.com/supercorp-ai/supergateway) (4.2.0) runs it as a child process and serves it over Streamable HTTP, in stateful mode so each session keeps one server process.
- Its only allowed directory is `/projects/exports`, the `exports` volume. It cannot see the Mac's files or the notes volume.
- 14 tools: reads such as `read_text_file` and `list_directory`, writes such as `create_directory`, and destructive ones: `write_file`, `edit_file`, `move_file`. Each has hint labels.
- Supergateway's logs are off by default, because at its `info` level it logs every request and response body, file contents included (there is no errors-only level). To debug, run `FS_LOG_LEVEL=info docker compose up -d filesystem`; a plain `docker compose up -d` turns logs off again and recreating the container discards the debug logs.
- It has no write size limit, and Supergateway has no Host-header check. Both are reasons the gateway, not the upstream, will enforce limits and be the only way in.
- Both packages and their 165 dependencies are pinned in `servers/filesystem/package-lock.json` and installed with `npm ci --ignore-scripts`.

## Database

PostgreSQL 18 in its own container, with no published port. To look inside:

```bash
docker compose exec postgres psql -U migrator -d gateway
```

| Table | What it holds |
| --- | --- |
| `agents` | The agents allowed to use the gateway. Disabled by stamping a date, never deleted |
| `api_keys` | A SHA-256 hash of each agent's keys, never the key itself. Several per agent, for rotation |
| `upstreams` | The MCP servers behind the gateway; the name is the tool prefix. The gateway rereads it every 30 seconds. `auth_env` names a server's token variable, never the token |
| `policies` | Allow or deny per agent, upstream, and tool (blank tool: all of them). Deny beats allow |
| `audit_log` | One row per agent call, including denials and failures, with secrets blanked. Large arguments are stored as size plus hash. Each row stores the previous row's hash, so `admin verify-audit` finds any edit. A write also gets a "started" row before it's sent |
| `events` | Every change, by a person or detected by the gateway (for example an upstream going down) |
| `idempotency_keys` | Each idempotency key in use, its call's status, and the saved answer, for 24 hours |

- **Two logins.** `migrator` owns the tables and is used only for migrations. `gateway` can read the settings tables and only add rows to `audit_log` and `events`: the database refuses any change or delete, so the logs can't be erased even through a compromised gateway. The one table it may change is `idempotency_keys`, which isn't a log.
- **Migrations** are plain SQL files in `db/migrations`, run in order by [dbmate](https://github.com/amacneil/dbmate). Each has an `up` and a `down` part. After every run dbmate writes the full current schema to `db/schema.sql`.
  - Run pending migrations: `docker compose run --rm migrate`
  - Undo the latest one: `docker compose run --rm migrate rollback`
- **Passwords** come from `.env`. Compose refuses to start if one is missing. The `gateway` login is created by `db/init/01-gateway-login.sh` the first time the volume is initialized.
- **Sized for a small machine:** 64 MB of cache, at most 20 connections, 384 MB memory cap.

## Tests

```bash
uv run pytest            # fast tests: a few seconds, no Docker
uv run pytest -m system  # full-system tests: about 9 minutes
```

- **Fast tests** (`tests/test_*.py`) check each piece on its own: the notes server (run in-process with a temporary file), tool naming, routing, the retry, timeout, and health-check rules, adding and removing upstreams while running (with a fake upstream connection), the database layer's copy, queue, and fail-closed limits (with a fake connection pool), the API-key check and key format, the permission rules and how the gateway applies them, which rate limit applies and how the admin command reads it, the audit log's redaction, hash chain, and "started" rows, and idempotency keys.
- **Full-system tests** (`tests/system/`) start a throwaway copy of the whole stack (Compose project `mcp-gateway-test`, gateway on port 18000, fresh volumes and random passwords), check that healthy upstreams keep their connections, replay real failures (restarts, a stopped server, a frozen server, 50 concurrent calls, escape attempts, database permission attacks, disabling an upstream with SQL, stopping the database, requests without a key, revoking a key, disabling an agent, permission rules changing while agents are connected, the admin command, the database refusing a duplicate rate limit, every call reaching the audit log, `verify-audit` catching an edited and a deleted row, killing the gateway mid-write, retried and simultaneous writes with one idempotency key, and an upstream that needs a token: missing, wrong, then right, never written to a log), then delete it, even if a test fails. The everyday stack and its data are never touched.
- pytest is a development-only dependency; the Docker images don't include it.

## Deploy (one server)

The live copy runs on one AWS EC2 `t4g.small` (ARM, Ubuntu 24.04) with Docker. Only port 443 is open; the terminal is AWS Session Manager, so there is no SSH port and no key file.

```bash
# on the server, once: .env with new random passwords, plus DOMAIN=<name>.duckdns.org
docker compose -f compose.yaml -f compose.prod.yaml up -d --build
# with monitoring (Grafana at https://<name>.duckdns.org/grafana/):
docker compose -f compose.yaml -f compose.prod.yaml -f compose.monitoring.yaml up -d --build
```

- **Caddy** (`deploy/Caddyfile`) gets a free Let's Encrypt certificate and renews it by itself, proving the name over 443 alone, so port 80 stays closed.
- **Only `/mcp` is public.** `/health` and everything else answer 404 from outside; check health from the server with `curl 127.0.0.1:8000/health`.
- **Every service restarts by itself** after a crash or a reboot (production file only).
- **Keep the shell's umask at 022 when pulling.** Caddy runs with no capabilities, so it can't read a `Caddyfile` that `git pull` wrote as owner-only (found on the first deploy); `.env` alone stays private.

## Container hardening

All containers run as a non-root user, with a read-only filesystem (only their data volume and an in-memory `/tmp` are writable), no Linux capabilities, `no-new-privileges`, and a memory cap (256 MB; PostgreSQL 384 MB; the migration runner 128 MB).

## Layout

```
compose.yaml                         Services for local development
compose.prod.yaml                    The server's additions: Caddy on 443, restart rules
compose.monitoring.yaml              Optional: Prometheus and Grafana
deploy/monitoring/                   Prometheus config, Grafana data source and dashboard (as code)
deploy/Caddyfile                     HTTPS and the one public path, /mcp
loadtest/                            k6 scripts: the gateway's cost, and the limiter under a flood
docs/demo/                           The README animations: flow.svg (how a call goes through), and the demo script, its real output, and the SVG built from it
gateway/server.py                    The gateway's MCP endpoint: merged tool list, routing, /health
gateway/upstreams.py                 Connections to upstreams: reconnects, retries, timeouts
gateway/db.py                        PostgreSQL: settings copy, log-row queue, fail-closed limits
gateway/auth.py                      API keys: the format, and the check in front of /mcp
gateway/permissions.py               Permission rules: which agent may use which tool
gateway/ratelimits.py                Rate limits: which limit applies, and the token buckets in Redis (Lua)
gateway/admin.py                     Admin command: agents, keys, permission rules, and rate limits
gateway/Dockerfile                   Two-stage image, like the notes server's
servers/notes/server.py              Notes MCP server
servers/notes/Dockerfile             Two-stage image: uv installs the locked deps, slim runtime runs them
servers/filesystem/package.json      Pinned Filesystem server and Supergateway
servers/filesystem/package-lock.json Every Node dependency, locked
servers/filesystem/Dockerfile        Node image that runs Supergateway in front of the Filesystem server
db/migrations/                       Numbered SQL migrations, one per table, run by dbmate
db/schema.sql                        The full current schema, written by dbmate after each run
db/init/01-gateway-login.sh          Creates the gateway's database login on first start
.env.example                         Template for .env (the database and Redis passwords)
upstream-secrets.env.example         Template for upstream tokens (only the gateway reads it)
tests/                               Fast tests; tests/system/ has the full-system tests
pyproject.toml, uv.lock              One locked set of Python dependencies for the whole repo
PLAN.md                              The plan: phases, timeline, and progress
DECISIONS.md                         Every design decision, its trade-offs, and interview notes
```

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) to run the tests and send a change, and [SECURITY.md](SECURITY.md) to report a vulnerability privately. Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

MIT, see [LICENSE](LICENSE).
