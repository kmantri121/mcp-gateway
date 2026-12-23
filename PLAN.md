# PLAN: MCP Gateway

A gateway that sits between AI agents and the MCP servers they use, so every tool call is authenticated, permission-checked, rate-limited, and logged.

## How a tool call flows

1. The agent connects to the gateway only, over Streamable HTTP.
2. The gateway checks the agent's API key.
3. It checks that this agent is allowed to use this tool.
4. It checks the agent's rate limit.
5. It forwards the call to the right upstream MCP server, with a timeout.
6. It writes an audit record.

## Stack

- Python 3.12, managed with uv
- MCP Python SDK (pinned to one exact version) and FastAPI
- PostgreSQL: agents, API key hashes, upstream servers, policies, audit log
- Redis: rate-limit buckets
- Docker Compose for local development
- GitHub Actions for CI, GitHub Container Registry for images
- One AWS EC2 instance for the deployed version

## Timeline

Phases run in order; each item gets its date when it's done.

| Phase | What it delivers | Status |
| --- | --- | --- |
| 1. Gateway core | Two upstreams in Docker, the gateway routing between them, the database schema | Done 23 Oct |
| 2. Access control | Settings in PostgreSQL, API keys, permissions, rate limits, audit log, idempotency keys | Done 14 Dec |
| 2b. Any MCP server | Every page of tools and credentials for upstreams; resources, prompts, and questions mid-call after Phase 4 | Must-haves done 15 Dec |
| 3. Testing and CI | Unit, integration, and concurrency tests; GitHub Actions | Done 15 Dec |
| 4. Deploy and measure | EC2 with HTTPS, a k6 load test, the final README | In progress: live over HTTPS 18 Dec, Claude Code connected 21 Dec, load-tested and README rewritten 22 Dec |
| Later | Kafka audit service, Kubernetes, OAuth | Not started |

## Phase 1: Gateway core

- [x] Setup: public repo with MIT license, `.env` in `.gitignore`, secret scanning with push protection, MCP SDK pinned to one version
  - [x] MIT license, `.env` in `.gitignore`, `mcp==2.3.0` pinned (5 Oct)
  - [x] Repo public, secret scanning with push protection turned on (22 Oct)
- [x] Two upstream MCP servers in Docker: a small notes server (add and search tools) written for this project, and one open-source reference server
  - [x] Notes server (`add_note`, `search_notes`) in Docker, tested with MCP Inspector (5 Oct)
  - [x] Notes server: `delete_note`, ids never reused, tool hint labels, notes saved to a volume (18 Oct)
  - [x] Open-source reference server: official Filesystem server behind Supergateway, limited to an `exports` volume (18 Oct)
  - [x] Both containers locked down: non-root, read-only filesystem, no Linux capabilities, 256 MB cap (18 Oct)
- [x] The gateway: agents connect over Streamable HTTP; the gateway connects to both upstreams, merges their tool lists with a prefix per server (`notes__search_notes`), and routes each tool call to the right upstream
  - [x] Built and tested in Docker; prefixes use `__` (`notes__search_notes`) because model APIs don't allow dots in tool names; reconnects, retries only when a call never ran, 30 s timeout (22 Oct)
- [x] PostgreSQL schema for agents, API keys (hashes only), upstream servers, policies, and the audit log, managed with versioned SQL migration files
  - [x] PostgreSQL 18, six tables (plus an `events` table for every change), dbmate migrations, two logins: the gateway's can only add to the logs (23 Oct)
- [x] Docker Compose starts everything with one command; tested with MCP Inspector
  - [x] `docker compose up -d --build` starts all three; upstream ports closed, so the gateway is the only way in (22 Oct)
  - [x] Checked through the gateway with MCP Inspector (22 Oct)

Design questions: Why prefix tool names by server? What should listing tools return if one upstream is down? Why store only hashes of API keys?

## Phase 2: Access control

- [x] The gateway reads its settings from PostgreSQL (asyncpg, a pool of 5). Upstreams moved out of the TOML file into the database, reread every 30 seconds with no restart. Short database outages are ridden out on an in-memory copy and a write queue; past 5 minutes or 10,000 queued rows it fails closed (27 Oct)
- [x] API-key authentication on every request: `Authorization: Bearer gw_...`, checked against an in-memory copy of key hashes (refreshed every 30 seconds); keys created, listed, and revoked with an admin command that records who did it (28 Oct)
- [x] The log queue is flushed on shutdown: the writer finishes its batch, then writes what's left within 5 seconds; requests still in progress get at most 3 seconds first, inside Docker's 10-second stop window (5 Dec)
- [x] Per-agent allow and deny rules for each tool, stored in PostgreSQL and checked against the gateway's in-memory copy (refreshed every 30 seconds, like the keys; Redis dropped here, see DECISIONS.md). No rule: read-only tools allowed, everything else denied; deny beats allow. Each agent's tool list is filtered, and a denied call looks like an unknown tool. Rules are changed with the admin command (5 Dec)
- [x] Upstream health check fixed: `tools/list` every 10 seconds instead of `ping`, which the 2026-07-28 MCP protocol removed (the notes server had been reconnecting every 10 seconds since Phase 1); the answer also keeps each tool's labels current (6 Dec)
- [x] Token-bucket rate limiting per agent and per tool in Redis, made atomic with a Lua script so simultaneous calls cannot slip past the limit
  - [x] The limits: two buckets per call (agent overall, agent on one tool), in calls per minute; defaults 120 and 60; per-agent overrides in a `rate_limits` table, loaded with the other settings and changed with the admin command (13 Dec)
  - [x] The buckets in Redis 8: one Lua script takes from both or neither; a limited call gets a tool error with the exact wait; Redis down means calls go through (fail open), and outages and restarts are logged (13 Dec)
- [x] An audit row for every call (agent, tool, decision, status, latency), with secrets in arguments redacted and each row storing a hash of the previous row so tampering is detectable
  - [x] Every call audited, even denials, with the real reason; secrets cut out by field name and by key shape; one hash chain, a batch at a time under a database lock; `admin verify-audit` names the first broken row (13 Dec)
  - [x] Crash safety: a call to any tool that isn't read-only is sent only after its "started" row is saved; tested by killing the gateway mid-call, after which `verify-audit` listed the call as "may or may not have run" (13 Dec)
- [x] Timeouts on every upstream call, so one slow server cannot hang an agent
  - [x] Done in Phase 1 (22 Oct): the gateway's own 30-second timer on every forwarded call; tested with a frozen server, which gave up after 30.03 s
- [x] Idempotency keys: an agent may send a key with a write and reuse it on retry; the gateway claims it in PostgreSQL with the call's "started" row, so a retry waits for the first call, gets its saved answer, or, if the outcome is unknown, is refused instead of resent. Works for every upstream, with no change to it (14 Dec; first planned as notes-server-only, see DECISIONS.md)

Design questions: What goes wrong if the rate limiter is not atomic? How do cached permissions stay fresh? What does the hash chain catch, and what can it not protect against?

## Phase 2b: Any MCP server

Added 14 Dec after checking what kinds of server the gateway can front. Nothing in the gateway names a server, but it only passes tools through, and some servers need more. In order:

- [x] Read every page of an upstream's tool list (a server with many tools lost all but the first page)
- [x] Credentials for upstreams: the row names an `UPSTREAM_` variable, the token lives in `upstream-secrets.env`, sent as a header (15 Dec)
- [ ] After Phase 4 (moved 15 Dec: agents mostly use tools, and CI and the deploy matter more to a reviewer):
  - [ ] Resources and prompts passed through, with permissions, like tools
  - [ ] Questions from a server in the middle of a call (elicitation, the 2026-07-28 "input required" result) passed to the agent and back
- [ ] Known limit, documented: upstreams must speak Streamable HTTP; a stdio-only server runs behind an adapter, as Filesystem does with Supergateway

## Phase 3: Testing and CI

- [x] Unit tests for the policy checks and the rate limiter
  - [x] Done with each feature: permissions (5 Dec), rate limits with a fake Redis (13 Dec)
- [x] An integration test that starts the Compose stack and makes real MCP calls through the gateway
  - [x] Done early as a regression suite (23 Oct): 55 fast tests and 19 full-system tests against a throwaway copy of the stack; found and fixed a reused-id bug and a gap in noticing dead upstreams
- [x] A concurrency test that fires many simultaneous calls at an agent with a small limit and checks that exactly the allowed number succeed
  - [x] Done with rate limits (13 Dec): 25 calls at once on a limit of 10, exactly 10 through, against real Redis
- [x] GitHub Actions: run all tests on every pull request; on merge to main, build the image for `linux/amd64` and `linux/arm64` with `docker buildx` and push it to GitHub Container Registry
  - [x] Written (15 Dec): `.github/workflows/ci.yml`, fast tests, then system tests, then the image on main; no stored secrets
  - [x] First run all green on GitHub (15 Dec)

Design questions: Why test the limiter under real concurrency instead of in sequence? What runs on a pull request versus on main? How is a bad image rolled back?

## Phase 4: Deploy and measure

- [x] AWS budget alert first, then one free-tier EC2 instance running the Compose stack
  - [x] Account with MFA on the root login, and a zero-spend budget alert (17 Dec)
  - [x] EC2 `t4g.small` (ARM, Ubuntu 24.04, 20 GB, 2 GB swap), only port 443 open, terminal through Session Manager; stack healthy (18 Dec)
- [x] HTTPS through Caddy with a free DuckDNS subdomain (live 18 Dec: /health 404 outside, /mcp 401 without a key, ports 80 and 8000 closed); only port 443 open; secrets in a `.env` file on the server, never in the repo
- [x] Monitoring: `/metrics` on the gateway, Prometheus and Grafana with a dashboard as code; Grafana at `/grafana/` on the server behind a Caddy password and its own login (20 Dec; live on the server the same day, Grafana about 320 MB)
- [x] A k6 load test measuring the gateway's added latency (p50 and p95 against calling an upstream directly) and the limiter's accuracy under load: about 6.5 ms added at p50 up to 100 calls/s; 119 of 601 allowed against 60/min (22 Dec)
- [x] README with the architecture diagram, key design decisions, a short threat model, and measured numbers (22 Dec)
- [ ] Optional: a short demo video for the README
- [x] A real MCP client connected to the deployed gateway: Claude Code, as agent `claude-code` with read-only tools plus `add_note` (21 Dec; first found the Host 421 bug)

Design questions: How is the deployment secured? What dominates the gateway's latency? Do rate limits still hold with two gateway copies? (They should, because the counters live in Redis.)

## If short on time

Cut in this order: the demo video, then the hash chain (keep a plain audit log), then the public deployment (demo locally). (The Redis permission cache was already dropped: rules are read from PostgreSQL.) Never cut the rate limiter, the concurrency test, or CI, and never expose the gateway without HTTPS.

## Rules for this project

- Never commit secrets. If a key leaks, rotate it immediately; deleting the commit is not enough.
- Expose the gateway only over HTTPS, with only port 443 open. SSH by key only, from one IP.
- Treat tool arguments as untrusted input. Demo upstream servers get no access to real files or anything sensitive.
- Pin the MCP SDK version and note the MCP spec version in the README. Upgrade on purpose.
- No admin UI yet; Swagger docs and SQL are enough.
- One feature per commit, with tests.

## Cost

- Set an AWS budget alert of about $1 before launching anything, and check the current free-tier terms and expiry.
- AWS charges hourly for public IPv4 addresses, so stop the instance when not in use. Stopping can change the IP, so keep the DuckDNS record updated.
- Free-tier instances have about 1 GB of memory: use low memory settings and a swap file, and keep Kafka and Kubernetes local.
- Avoid anything billed by the hour: load balancers, NAT gateways, managed Kafka, managed Kubernetes, managed databases beyond the free allowance.

| Need | Free option | Watch out for |
| --- | --- | --- |
| Code hosting and CI | Public GitHub repo and GitHub Actions | Actions minutes are only unlimited for public repos |
| Container registry | GitHub Container Registry | Keep the image public |
| Database and cache | PostgreSQL and Redis in Docker | Nothing, as long as they run in your own containers |
| Hosting | One AWS free-tier EC2 instance | IPv4 charges, 1 GB memory, credits expiring |
| HTTPS and a domain | DuckDNS subdomain with Caddy (Let's Encrypt) | The IP changing after a stop and start |
| Kafka and Kubernetes (later) | Docker and kind on the laptop | Do not run them on the EC2 instance |
| Load testing | k6 on the server, inside its Docker network | Only test your own servers |
| MCP testing | MCP Inspector | Nothing |
| LLM usage | None needed; the gateway never calls an LLM | Nothing |

## Development machine (MacBook M1, 8 GB)

- OrbStack instead of Docker Desktop, with memory capped at about 4 GB.
- Keep at least 15 GB of disk free; run `docker system prune` every week or two.
- The Mac builds ARM images and many EC2 instances are x86, so CI builds both architectures (or deploy to an ARM Graviton instance).
- For Kafka and Kubernetes later, run one at a time, use a single-node Kafka (or Redpanda) and a single-node kind cluster, and stop other containers first.

## Later: faster revocation

- [ ] A Redis pub/sub "refresh now" signal after each admin change, so a revoked key or permission stops working within about a second. The 30-second poll stays as the backup (see "Refresh signal" in DECISIONS.md)
- [ ] A test that a missed signal is still picked up by the next poll

## Later: Kafka, microservices, and Kubernetes

### Step 1: separate audit service fed by Kafka

- [ ] The gateway publishes audit events to Kafka instead of writing to PostgreSQL on every call
- [ ] A separate audit service consumes the events, stores them, and serves a usage API: calls, denials, and latency per agent and per tool
- [ ] An idempotent consumer keyed by event ID, so a redelivered event is never counted twice
- [ ] A documented, tested decision for when Kafka is down: buffer locally, block tool calls, or drop events and alert
- [ ] Stop the audit service, send traffic, restart it, and show that no events were lost

Design questions: What is gained and risked by moving auditing off the request path? How is double counting avoided with at-least-once delivery? If the audit system cannot record a call, should the gateway still allow it?

### Step 2: Kubernetes

- [ ] Every service on a local kind cluster with Deployments, Services, ConfigMaps, Secrets, health probes, and resource limits
- [ ] Three gateway replicas, with a test showing rate limits still hold across all of them
- [ ] A HorizontalPodAutoscaler on the gateway, scaled under a k6 load test

Design questions: Pod versus Deployment versus Service? Readiness versus liveness probes? Why does keeping state in Redis make scaling the gateway safe?

### Step 3: further

- Replace API keys with OAuth-based authorization, following the MCP authorization specification.
- A small admin page for managing agents and policies.
