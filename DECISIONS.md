# Decisions

Every design decision in this project, why it was made, what it cost, and how to explain it in an interview. Read it top to bottom before an interview; each section stands on its own if you only have five minutes.

Last updated: 18 Dec 2026 (live over HTTPS on one EC2 server).

## Contents

1. [The pitch](#1-the-pitch)
2. [What exists today](#2-what-exists-today)
3. [Project setup](#3-project-setup)
4. [Notes server](#4-notes-server)
5. [Second upstream: the Filesystem server](#5-second-upstream-the-filesystem-server)
6. [Containers and security](#6-containers-and-security)
7. [Stories worth telling](#7-stories-worth-telling)
8. [Likely interview questions](#8-likely-interview-questions)
9. [Terms to know](#9-terms-to-know)
10. [Gateway: connecting to upstreams](#10-gateway-connecting-to-upstreams)
11. [Database](#11-database)
12. [Regression tests](#12-regression-tests)
13. [Access control: database, API keys, permissions, and rate limits](#13-access-control-database-api-keys-permissions-and-rate-limits)
14. [Still to decide](#14-still-to-decide)

---

## 1. The pitch

**Why this project (about 30 seconds):**

> Companies are starting to let AI agents use real tools through MCP: databases, ticketing, internal APIs. The open problem is control: who is this agent, is it allowed to use this tool, is it calling too often, and what did it do?
>
> So I built a gateway that sits between agents and their MCP servers. Every tool call goes through five steps: API key, permission, rate limit, forward with a timeout, and an audit log.
>
> The hard parts are concurrency, authorization, and latency, and I measured them: it adds about 6.5 ms per call on a 2-CPU server, and under a 10x flood the rate limiter let through exactly what it should.

**What it sits in front of (about 15 seconds):**

> Two MCP servers. One I wrote, a small notes server, so I control it completely. The other is the official Filesystem server from the MCP project, so the gateway is tested against code I didn't write. Together they give me read, write, and destructive tools to write permission rules for.

**The one-line policy story:**

> Agents can read freely, need permission to write, and can't run destructive tools without explicit approval, and the gateway enforces that even if a server mislabels its own tools.

---

## 2. What exists today

```
The live server (AWS EC2 t4g.small, only port 443 open)
  │
  └─ https://<name>.duckdns.org/mcp ──▶ container "caddy"   (Let's Encrypt, only /mcp passed on)
                                          └─▶ the same stack as below

Your Mac
  │
  └─ 127.0.0.1:8000 ──▶ container "gateway"        (Python, MCP SDK 2.3.0, low-level Server)
                         17 tools: notes__* (3) + fs__* (14), routed by prefix
                         │
                         ├─ http://notes:8001 ──▶ container "notes"
                         │    uvicorn → Host check → MCPServer
                         │    search_notes, add_note, delete_note
                         │    saves to volume notes-data
                         │
                         └─ http://filesystem:8001 ──▶ container "filesystem"   (Node 24)
                              Supergateway (HTTP → stdio, stateful)
                              → official Filesystem server 1.0.0, 14 tools
                              allowed directory: volume exports

  container "postgres"   PostgreSQL 18, no published port, volume pgdata
                         8 tables; the gateway reads its settings here
                         (upstreams, keys, rules, rate limits) and records changes
  container "redis"      Redis 8.12, no published port, memory only
                         the rate-limit buckets, taken by one Lua script per call
  container "migrate"    dbmate: runs pending migrations, then exits
```

- Only the gateway has a published port. The upstreams are reachable only over Compose's internal network.
- All five containers (and the one-off `migrate` job): non-root, read-only filesystem, no Linux capabilities, `no-new-privileges`, memory caps (256 MB; PostgreSQL 384 MB; Redis 64 MB).
- The gateway checks both upstreams every 10 seconds by asking for their tool list (a ping until 6 Dec; see section 13).
- Regression tests: `uv run pytest` (199 fast tests, a few seconds) and `uv run pytest -m system` (49 full-system tests, about 11 minutes, on a throwaway copy of the stack).
- Measured: gateway about 60 MB of RAM, notes about 57 MB, filesystem about 78 MB with the gateway's session open. Images: gateway and notes 259 MB each, filesystem 429 MB.
- PostgreSQL uses about 23 MB of its 384 MB cap; Redis about 27 MB of its 64 MB.
- Every request needs an API key (`Authorization: Bearer gw_...`); keys are made with `docker compose run --rm admin`.
- Every call is written to `audit_log`, secrets blanked, in one hash chain; `admin verify-audit` checks it. A write is sent only after its "started" row is saved.
- Idempotency keys: an agent may send `idempotency-key` in a write's `_meta`; a retry with it is never sent twice, for any upstream.
- Upstreams that need a token: the row names an `UPSTREAM_` variable; the token stays in `upstream-secrets.env`, never in the database.
- Phase 2 is done, and Phase 2b's must-haves (all tool pages, upstream credentials). CI runs every test on every push (green since 15 Dec). Live over HTTPS on one EC2 server since 18 Dec. Next: a real MCP client, then the k6 load test; resources, prompts, and questions mid-call after Phase 4.

---

## 3. Project setup

### OrbStack instead of Docker Desktop
- **Why:** lighter VM and less memory on an 8 GB M1 Mac. Docker Desktop was already installed; it was kept but quit, so the two VMs don't compete.
- **Cost:** one more tool to explain; the `docker` command still comes from Docker Desktop's CLI, which works fine against OrbStack's engine.

### uv, Python 3.12, one lockfile for the whole repo
- **Why:** `uv.lock` records the exact version of every package, so every machine and every image installs the same thing. One lockfile keeps all Python services on the same versions.
- **Cost:** each Python image installs the whole repo's dependencies, so the notes image also carries FastAPI, which it doesn't use.

### MCP SDK pinned to `mcp==2.3.0`
- **Why:** the plan's rule is "pin the SDK, upgrade on purpose". MCP is moving fast, and an unplanned upgrade can change behavior under you.
- **Interview detail:** in 2.x, `FastMCP` was renamed `MCPServer`, and fields went to snake_case (`input_schema`, `is_error`). Most tutorials online are for 1.x, so I read the installed SDK's source instead of guessing.

---

## 4. Notes server

`servers/notes/server.py`, written for this project.

### Tools are `async def`
- **Why:** the SDK runs sync tools in a thread pool. Two `add_note` calls could then interleave and hand out the same id, or overwrite each other's save. Async tools all run on one event loop thread, and none of them awaits in the middle of an update, so each update is atomic without a lock.
- **Cost:** any slow blocking work inside a tool (like the file save) briefly blocks the loop. Fine at this size.

### Limits in the type signature
`text: Annotated[str, Field(min_length=1, max_length=2000)]`, `limit: Field(ge=1, le=50)`
- **Why:** the limits appear in the tool's input schema, so clients can see them, and the SDK rejects bad input before my code runs. Tool arguments are untrusted input; without a maximum, anyone could fill the server's memory.
- **Also:** a `.strip()` check, because `"   "` passes `min_length=1`.

### `ToolError` for expected failures
- **Why:** the SDK hides the message of any unexpected exception ("Error executing tool add_note") so internals don't leak. `ToolError` means "I expected this", so the caller sees the reason and the server logs it without a traceback.
- **Found by testing:** my first version used `ValueError`, and the test showed the message was being hidden.

### `delete_note`, and ids from a counter
- **Why delete:** the policy work needs a destructive tool on a server I control.
- **The bug it would have caused:** ids were `len(notes) + 1`. Add 1, 2, 3, delete 2, and the next id is `len + 1 = 3`, which is still in use. A counter only goes up, like a database `SERIAL`, and is saved in the file with the notes. (It first restarted from the highest saved id, which reused a deleted note's id after a restart; the regression tests caught that, see section 12.)
- **Notes are a `dict[int, Note]`:** delete by id is a direct lookup, and dicts keep insertion order, so "newest first" search still works.

### Deleting a missing id is an error
- **Why:** reporting success would hide the agent's mistake, and the audit log would record a fake success. An error tells the agent its id was wrong.

### Hint labels on every tool
| Tool | read-only | destructive | idempotent | open-world |
|---|---|---|---|---|
| `search_notes` | yes | | | no |
| `add_note` | no | no | no | no |
| `delete_note` | no | yes | yes | no |
- **Idempotent** means calling it twice has the same effect as once. Deleting the same note twice leaves the same state, so a retry is safe. Adding twice creates two notes, so a retry isn't.
- **Interview point:** the gateway will use hints as defaults, but must not trust them. A server can lie about its own tools. The gateway's policy always wins.

### Notes saved to a JSON file on their own volume
- **Options considered:** keep in memory (simplest, lost on restart), JSON file (chosen), SQLite (real database, but more code and I'm already learning PostgreSQL for the gateway).
- **Atomic save:** write `notes.json.tmp`, `fsync` it to disk, then `os.replace` it over `notes.json`. A rename within one filesystem is atomic, so a crash leaves the old file or the new one, never half a file. The temp file sits in the same folder because a rename is only atomic within one filesystem.
- **Save first, then change memory.** If the save fails, memory is untouched, so memory and file never disagree. (My first draft changed memory first and rolled back on failure, which put a restored note at the end of the dict and broke "newest first". Saving first needs no rollback.)
- **A corrupt file stops the server.** Starting empty would overwrite the real notes on the next save. Failing loudly protects the data.
- **Own volume (`notes-data`):** the Filesystem server can't see it. Each upstream owns its data; the gateway is the only path between them.
- **Cost:** the whole file is rewritten on every change. Fine for hundreds of notes, not for millions.

### Explicit Host/Origin allow-list
- **Why:** in Docker the server must listen on `0.0.0.0`. I read the SDK source and found its DNS-rebinding protection only turns on automatically for `127.0.0.1` or `localhost`, so binding to `0.0.0.0` silently turns it off. I turn it back on with an allow-list. Requests with any other `Host` get HTTP 421.
- **DNS rebinding:** a malicious web page makes your browser send requests to a server on your own machine. Checking the `Host` header stops it.
- **For the gateway:** it calls `http://notes:8001`, so the Host is `notes:8001`. Compose adds `notes:*` to the list through `ALLOWED_HOSTS`; without it the gateway would get 421.
- **Behind Caddy (found 21 Dec, connecting Claude Code):** requests arrive addressed to the public name, so the live gateway answered 421 to every call with a valid key. My earlier live checks only tried missing or wrong keys, which are refused before this check. Fix: the server's `DOMAIN` reaches the gateway as `PUBLIC_HOST`, which adds that one name (and its `https://` origin) to the list; protection stays on. Lesson: check one real call end to end, not only the refusals.

### `/health` endpoint and healthcheck
- **Why:** "running" only means the process exists; "healthy" means it answers. Compose can make the gateway wait for `service_healthy`. The slim image has no curl, so the check uses Python's standard library instead of adding a tool just for a probe.

---

## 5. Second upstream: the Filesystem server

### Which server
- **Options considered:**
  - Everything: the official test server, speaks HTTP natively, but has no real-world story.
  - Time: tiny, but tests almost nothing.
  - Memory: has state, but no risky action.
  - Fetch: reaches the internet, an SSRF risk.
  - Email to a fake inbox: the best story, but I'd write it myself.
  - Hosted public servers: no RAM cost, but outside Docker and flaky in CI.
- **Chosen:** the official Filesystem server, limited to an empty `exports` volume.
- **Why:** it's code I didn't write; it has clear read, write, and destructive tools; and it pairs with notes ("find my notes about X, save them as x.md").

### Servers don't call each other
- The agent chains the calls: `notes.search_notes`, then `fs.write_file`. Both go through the gateway, so it can allow the read and block the write for the same agent. That's the demo.

### Adapter in its own container, not a gateway subprocess
- **Problem:** the Filesystem server only speaks stdio. I confirmed it from the published code: the only transport is `StdioServerTransport`.
- **Option A (chosen):** an adapter turns stdio into Streamable HTTP, in its own container.
- **Option B:** the gateway starts it as a child process.
- **Why A:**
  - **Isolation:** in B, third-party code would run in the gateway's container, next to the database password. In A, it only sees `exports`.
  - **One transport:** the gateway reaches every upstream over HTTP.
- **Cost:** one more third-party component and one more container.

### Supergateway, not mcp-proxy
- **Why:** Supergateway is Node, the same as the Filesystem server, so the image has one runtime. mcp-proxy is Python, so the image would need Node *and* Python, and it requires `mcp<2`, the old SDK.
- **Cost:** a dependency I can't read end to end. I pinned the exact version.

### Stateful mode
- **Why:** I read Supergateway's code. In its default stateless mode it starts a new Filesystem process for every request, adding Node's startup time to every call. Stateful keeps one process per session, and the gateway will hold one long-lived session per upstream.

### No tool filtering or prefixing in the adapter
- Supergateway can hide tools (`--tools`) and add prefixes (`--toolPrefix`). I don't use either.
- **Why:** all policy lives in one place, the gateway. If the adapter did part of it, rules would be split across two places. Upstreams just do the work.

### A Docker volume for exports, not a folder in the repo
- **Why:** the plan says demo upstreams get no access to real files. A volume holds nothing but the server's own output. It also works unchanged on EC2.
- **Cost:** you can't open the files in Finder. Read them through the server's own tools, or with `docker compose exec`.
- **Volumes survive `docker compose down`.** Only `down -v` deletes them.

### Pinned with a lockfile, installed with `npm ci --ignore-scripts`
- Two packages pull in **167 in total**. That's the real amount of third-party code being trusted.
- **`package-lock.json`** is the Node equivalent of `uv.lock`. `npm ci` installs exactly what it lists and fails if it's out of date.
- **`--ignore-scripts`** stops packages from running install scripts, a common supply-chain attack route.
- **Not `npx -y` at startup:** that would download code on every start and could pick up different versions.
- **The lockfile was generated in a throwaway Node container**, so no `node_modules` landed on the Mac.

### Findings that make the gateway's job concrete
- **No write size limit** in the Filesystem server, so the gateway will enforce one (for example 100 KB on `write_file`).
- **Roots:** the Filesystem server replaces its allowed folders with whatever the client sends through the Roots feature. The gateway must never pass an agent's Roots through to an upstream.
- **No Host check in Supergateway,** unlike the notes server. One more reason the upstream ports are closed and only the gateway is reachable.
- **Testing result:** seven escape attempts were all refused. They included `/etc/passwd`, `../` traversal, `/tmp`, and the notes volume's path.

---

## 6. Containers and security

### Two-stage image for the notes server
- **Stage 1** uses uv to install the locked dependencies. **Stage 2** copies only the virtual environment and `server.py` into a clean slim image.
- **Why:** no build tools in the runtime image. `uv sync --locked` fails the build if the lockfile is out of date.

### Exec-form `CMD` / `ENTRYPOINT`
- **Why:** the program is PID 1 and gets the stop signal directly, so `docker stop` shuts it down cleanly. With the shell form, the shell would get the signal and Docker would kill the program after 10 seconds.
- The Filesystem image keeps its fixed arguments in `ENTRYPOINT` and the log level in `CMD`. Docker appends `CMD` to `ENTRYPOINT`, so compose can change the log level without a shell wrapper.

### Lockdown for every container
| Setting | What it does | Why |
|---|---|---|
| Non-root user | The process runs as `app`, `node`, or `postgres` (uid 70, started as that user so it needs no capabilities) | A bug in the server doesn't get root inside the container |
| Code owned by root | The runtime user can run the code but not change it | A compromised process can't rewrite itself |
| `read_only: true` | Only the data volume and `/tmp` are writable | Even if a path check fails, there's nowhere else to write |
| `tmpfs: /tmp` | A small in-memory `/tmp` | Some libraries expect a writable temp folder |
| `cap_drop: [ALL]` | No special kernel powers | A file and HTTP server needs none |
| `no-new-privileges` | Can't gain privileges later | Blocks escalation through setuid programs |
| `mem_limit: 256m` | Memory cap | Protects the 8 GB Mac; one runaway container can't take it down |
| Ports on `127.0.0.1` only | Not reachable from the network | A bare `8001:8000` would expose it to the whole Wi-Fi |

- **Verified:** writes to `/app` are refused, `CapEff` is all zeros, and the Filesystem container has no `/data` at all.
- **Interview line:** "Two layers. The server's own checks, and a container that gives it nowhere to go if those checks fail."

### Internal ports: gateway 8000, upstreams 8001
- **What:** the gateway listens on 8000, and the notes and Filesystem servers each listen on 8001 inside their own containers. Only the gateway's 8000 is published, on `127.0.0.1`.
- **Why it works:** every container has its own network, so two containers can use the same port without clashing. Services find each other by name (`notes:8001`, `filesystem:8001`), not by port.
- **Why this layout:** everything at 8000 was confusing to read. Now 8000 always means "the way in", and 8001 always means "an internal server behind the gateway".
- **Interview line:** "Each container has its own network, so ports never clash. 8000 is the gateway, the only published port; upstreams listen on 8001 and are reached by service name inside Docker."

### Supergateway logs off by default
- **Found during Inspector testing:** at its default `info` level, Supergateway logs every request and response body, so a file an agent writes ends up in the container logs, even after the file is deleted. There is no errors-only level.
- **Options:**
  - Logs off: private, but hides errors too.
  - Logs on: easy debugging, but contents leak.
  - **Off by default, with a debug switch (chosen):** `FS_LOG_LEVEL=info docker compose up -d filesystem`.
- **Why:** logs are a data store too. The only record of tool traffic should be the gateway's audit log, where I control redaction.
- **Cost:** errors are hidden until the switch is turned on. Debug logs stay until the container is recreated.

### Healthchecks
- Notes uses Python's `urllib` against `/health`. Filesystem uses Node's built-in `fetch` against Supergateway's `/healthz`.
- **Supergateway's `--healthCheck gateway`**, not `server`, because `server` starts an extra Filesystem process every 10 seconds just to test it. The gateway's own error handling for upstreams will catch a broken server better.

---

## 7. Stories worth telling

Short, true stories that show how you work. Each one is a problem found by reading source or testing, not by luck.

1. **The silent security downgrade.** Binding to `0.0.0.0` for Docker turned off the SDK's DNS-rebinding protection without any warning. I found it by reading the SDK source, turned it back on explicitly, and tested that a bad `Host` gets 421.
2. **The id bug before it shipped.** `len + 1` ids hand out duplicate ids as soon as deletes exist. I switched to a counter before adding `delete_note`.
3. **Undo isn't free.** My rollback-on-failed-save put restored notes out of order. Saving first and changing memory second removed the need to undo anything.
4. **Read the code, not the README.** The adapter's default stateless mode starts a new process per request. That wasn't obvious from the docs, and it would have added startup time to every call.
5. **Logs leak.** Testing in Inspector showed Supergateway writing full file contents into logs. Logs are now off by default, with an explicit debug switch.
6. **Know what you're actually testing.** Inspector was quietly launching its own Filesystem server on the Mac over stdio. The `/private/tmp` in its answer gave it away, since that path only exists on macOS. Checking the container logs confirmed the requests never reached the container.
7. **Hidden error messages.** A `ValueError` from a tool reached the caller as a generic message. The SDK withholds unexpected exception text on purpose; `ToolError` is the right type for expected failures.
8. **Two failures, one error code.** A timeout and "session not found" both arrive as -32001. Retrying on the code alone would have retried calls that may have run. The gateway runs its own timer, so a -32001 can only come from the server.
9. **A dying connection spreads.** When an upstream vanished mid-call, the SDK tore down the whole connection and the teardown cancelled the calling code. Each upstream connection now lives in its own background task, so a failure stays there.
10. **The dot that would have broken every agent.** The plan said `notes.search`. Claude and OpenAI only allow `a-z A-Z 0-9 _ -` in tool names, so the gateway uses `notes__search_notes`.
11. **A data folder that moved.** PostgreSQL 18 keeps its data in `/var/lib/postgresql`, not `.../data` as in older versions and most tutorials. I inspected the image before writing the volume line, because the old path silently loses data on restart.
12. **Store what was done, not the data.** Logging a `write_file` call's arguments would have copied every file into the audit log. Large values are stored as size plus hash instead, which proves what was written without keeping it.
13. **Tests found what manual testing missed.** The first regression run caught ids being reused after a restart (when the highest note was deleted) and showed the gateway couldn't notice a stopped server until an agent hit it. Both fixed: a saved counter, and a 10-second ping.
14. **The first real client found what my checks missed.** Connecting Claude Code to the live server got HTTP 421 on every call: the Host allow-list only knew `localhost`, and my live checks had only tried missing or wrong keys, which are refused earlier. After the fix, I asked Claude Code to add 100 notes in 10 seconds. The limiter let 63 through (a full bucket of 60 plus about 3 refilled in 3.5 s), then refused the rest, and a few slipped through later as the bucket refilled. Claude Code also reported "there is no delete tool": the tool exists, but the gateway leaves tools an agent may not use out of its list.

---

## 8. Likely interview questions

**Why not let the upstream servers enforce permissions themselves?**
Because then every server needs its own auth, rules, and logging, and they'd all differ. The gateway puts policy in one place, and works with servers you can't change, like the Filesystem server.

**What if a server lies in its hint labels?**
The gateway treats hints as defaults only. Its own policy, stored in PostgreSQL, always wins. An unlabeled or mislabeled tool can be overridden per tool.

**Why is the notes server async but the file save blocking?**
The save must not interleave with another save. Running it in a worker thread would allow two saves at once. At this size, the brief block is cheaper than a lock.

**What happens if the notes container crashes mid-save?**
The temp file may be half-written, but `notes.json` is either the old version or the new one, because the rename is atomic. On restart the server loads whichever is there, and the next save overwrites the leftover temp file.

**How do you know the Filesystem server can't touch your Mac?**
Its container only has the `exports` volume mounted. There's no bind mount to the Mac. I tested seven escape attempts and all were refused, and even if its path check had a bug, the container's filesystem is read-only.

**Why two containers instead of one?**
Isolation and independence. Each upstream has its own data, memory cap, and failure domain. And it's how the gateway will meet real upstreams: as separate services over the network.

**Why does `docker compose down` keep your data?**
`down` removes containers and networks, not named volumes. `down -v` removes volumes too.

**Why not use the SDK's built-in multi-server helper?**
I read its code. It never reconnects, never refreshes tool lists, lets each server choose its own prefix, and fails startup if one server is down. A gateway needs all four, so I wrote a small manager on top of the SDK's `Client`.

**An upstream dies in the middle of a call. What does the agent see?**
"Lost the connection; the call may or may not have run." No automatic retry, because the server might have done it. The upstream's tools disappear from the list, the gateway reconnects in the background, and they come back on their own.

**Why `notes__search_notes` and not `notes.search_notes`?**
Model APIs only allow letters, digits, underscore, and hyphen in tool names, so a dot would break agents. Double underscore because tool names already contain single ones; the gateway splits at the first `__`.

**What happens with a million API calls?**
About half a gigabyte and 12 inserts a second, which PostgreSQL handles easily. Indexes keep searches fast. For real scale: monthly partitions, a retention period with archiving, and moving audit writes to Kafka.

**How can an append-only audit log be trusted?**
The gateway's database login can only insert, so even a compromised gateway can't edit or delete rows; the database refuses. Each row also stores the previous row's hash, so a change by someone with more access breaks the chain, and `admin verify-audit` names the first broken row.

**How do you test failures like a server crashing?**
The system tests start a throwaway copy of the whole stack and really restart, stop, and freeze containers while calls go through the gateway, then check what the agent sees. The copy is deleted afterwards, so real data is never touched.

**How does the gateway know a server is down?**
It asks every upstream for its tool list every 10 seconds, with 5 seconds to answer. A failed check marks it down and hides its tools before any agent hits it, and the answer keeps each tool and its labels current. (It was a ping until the 2026-07-28 protocol removed ping.) Before the regression tests, it only noticed when an agent's call failed.

**How do agents prove who they are?**
An API key in the standard `Authorization: Bearer` header on every request. The gateway hashes it and looks the hash up in its in-memory copy of the working keys; anything else gets 401 before MCP even starts. Only hashes are stored, and a key is shown once.

**What happens if the database goes down?**
Agents keep working for up to 5 minutes. The gateway keeps a copy of its settings in memory, refreshed every 30 seconds, and log rows wait in an in-memory queue that's written once the database is back. Past 5 minutes, or 10,000 waiting rows, it fails closed and refuses calls. At startup there's no copy yet, so it waits for the database.

**What would you change for production?**
- Keep a copy of the audit log's latest hash outside the database (say, daily), so rows cut off the end are caught too.
- Pin base images by digest, not just tag.
- Put the notes data in PostgreSQL.
- Ship logs centrally with redaction.
- Give the adapter an API key (`--apiKey`), so only the gateway can call it.

---

## 9. Terms to know

| Term | Meaning |
|---|---|
| **MCP** | Model Context Protocol: the standard way AI agents discover and call tools on a server |
| **stdio transport** | Client and server talk over a pipe: the client starts the server as a child process |
| **Streamable HTTP** | MCP over HTTP, so a server is a network service at a URL like `/mcp` |
| **Upstream** | A server the gateway forwards calls to |
| **Tool annotations / hints** | Labels a server puts on a tool: `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint` |
| **Idempotent** | Calling it twice has the same effect as once, so retries are safe |
| **Roots** | An MCP feature where the client tells the server which folders it may use |
| **DNS rebinding** | A web page tricking your browser into sending requests to a server on your own machine |
| **Atomic rename** | Replacing a file in one step that either fully happens or doesn't (`os.replace`) |
| **Named volume** | Storage managed by Docker that outlives containers |
| **Linux capabilities** | Fine-grained root powers (binding low ports, changing file owners). Containers get some by default; we drop all |
| **Lockfile** | Exact versions of every dependency (`uv.lock`, `package-lock.json`) for reproducible installs |
| **Migration** | A numbered SQL file that changes the database; a tool runs the missing ones in order |
| **Append-only** | Rows can be added but never changed or deleted |
| **Hash (SHA-256)** | A fixed-size fingerprint of some data; you can't get the data back from it |
| **Idempotency key** | A unique id per request, so a server that sees the same id twice returns the first result instead of acting again |
| **Health check** | A small "are you there?" request sent on a timer, so a dead server is noticed before a user hits it. Ours asks for the tool list; `ping` was removed from MCP in 2026-07-28 |
| **Supply-chain attack** | Malicious code arriving through a dependency, often via install scripts |

---

## 10. Gateway: connecting to upstreams

Approved and built 22 Oct 2026. Covers the connections, the tool names, and how the gateway is set up. The gateway is the receptionist between agents and the two servers; this is how it stays in touch with them.

### What research found
- **The two upstreams speak different MCP versions.** Notes negotiates 2026-07-28 (independent requests, no session). Filesystem negotiates 2025-11-25 (a session with an id and a handshake). The SDK's `Client` connected to both without extra code.
- **The Filesystem session expires after 30 idle minutes** (Supergateway's session timeout), so reconnecting must just work.
- **Each server reports its own name.** The Filesystem server calls itself `secure-filesystem-server`.

### Our own small connection manager, not the SDK's `ClientSessionGroup`
- **What the SDK helper gets wrong for a gateway** (from reading its code):
  1. It never reconnects, so after the 30-minute timeout every `fs.*` call would fail until a restart.
  2. It lists tools once and never refreshes them.
  3. It builds prefixes from the name each server reports, so a server picks its own prefix, and a malicious one could imitate another.
  4. If one server is down at startup, the gateway fails to start.
- **Ours:** about 100 to 150 lines on top of `Client`, one entry per upstream, keyed by a name from the gateway's config (`notes`, `fs`). It reconnects, refetches tools after reconnecting, and starts even if an upstream is down.
- **Cost:** more code to write and test.
- **Say it:** *"I read the SDK's group helper and outgrew it for four concrete reasons."*

### One long-lived connection per upstream
- Opened at startup and shared by every agent call.
- **Why:** reconnecting per call adds a handshake every time, and with Supergateway's stateful mode each new session starts a new Filesystem process.
- **To verify when built:** many agents' calls share one connection; MCP gives each request its own id, so they shouldn't block each other, but this gets a concurrency test.

### When an upstream is down
- **Noticed within about 10 seconds** by a health check to each upstream (a tool-list request; originally a ping) (added after the regression tests showed the gateway otherwise only noticed when an agent's call failed).
- The gateway still starts and keeps serving the other upstream, retrying the broken one in the background with growing gaps.
- Its tools are left out of the tool list until it's back. This answers the plan's design question: listing tools that can't work only leads agents into failed calls.
- A call to one of its tools fails at once with "upstream unavailable" instead of waiting for a timeout.
- When it returns, the gateway reconnects, refetches its tools, and they reappear.

### Retry only when we know the call never ran
- **Safe to retry once, after reconnecting:**
  - the connection was refused, so the request was never sent
  - the server answered "unknown session", rejecting it without running it
- **No automatic retry:** a timeout or a connection cut after the request was sent. The server may already have done it, and retrying `add_note` could create a duplicate. The agent is told the outcome is unknown.
- Hint labels aren't used for this, because hints are untrusted.
- **To verify when built:** that the Filesystem server really answers an expired session with a clear "unknown session" error. Let a session expire on purpose and check.
- **Say it:** *"Retry only when the server told you it didn't do it; any other failure means maybe it happened."*

### Later: idempotency keys (Phase 2)
- The real fix for "maybe it happened" is an order number per call, the way Stripe's API handles retries. The gateway sends a unique key; the notes server saves "this key is done" in the same atomic write as the change, and answers a repeat with the first result.
- It only works on servers that cooperate. Notes can; the third-party Filesystem server can't, so its calls are never retried blindly.
- **Why not now:** Phase 1 is about passing calls through. Phase 2 covers control and reliability (timeouts, audit), where this fits. Added to PLAN.md.
- **Not a real transaction:** MCP servers can't commit or roll back together with the gateway. The key gives the part that matters: do it at most once, even if asked twice.

### Tool names in the merged list
- **Prefix chosen by the gateway's config, joined with a double underscore:** `notes__search_notes`, `fs__write_file`. The gateway splits at the first `__` to route a call.
- **Why not a dot** (`notes.search_notes`, as the plan first said): agents often hand the tool list straight to a model API, and dots are not allowed there. Claude requires `^[a-zA-Z0-9_-]{1,128}$` (Anthropic's tool docs); OpenAI requires `^[a-zA-Z0-9_-]{1,64}$`. A dot would make the whole list unusable.
- **Why double:** tool names already contain single underscores (`search_notes`). Claude Code uses the same convention (`mcp__server__tool`).
- **Everything else passes through unchanged:** description, input schema, and hint labels, so the agent sees exactly what the server wrote.
- **A tool whose prefixed name breaks the rules is skipped with a warning,** using the stricter 64-character limit, so one bad tool can't break the list. The longest today, `fs__list_directory_with_sizes`, is 29.
- **Tools only for now:** neither upstream relies on resources or prompts, and the plan is about controlling tool calls.

### How the gateway is set up
- **Built on the SDK's low-level `Server`, not `MCPServer`.** `MCPServer` turns Python functions into tools; the gateway has no tools of its own, only ones learned from upstreams at runtime, so it hands the SDK a list and a call handler instead.
- **Upstreams were listed in `gateway/upstreams.toml` until 27 Oct.** TOML because Python reads it without a new dependency. It was a stand-in; the list now lives in the database (section 13).
- **Its own container,** locked down like the others, on `127.0.0.1:8000`.
- **The upstreams' ports are closed.** The gateway is the only way in, which matters most for Supergateway, which has no Host check.
- **The notes server allows Host `notes:*`** through an `ALLOWED_HOSTS` setting, because inside Docker the gateway calls it by that name.
- **30-second limit per forwarded call,** using the gateway's own timer.
- **Roots are never offered to upstreams:** the SDK client only advertises Roots when given a Roots handler, and the gateway gives none.
- **No authentication until 28 Oct.** Acceptable only while the gateway was reachable from this Mac alone. Every request now needs an API key (section 13).
- **Startup happens once, not per agent.** The SDK's HTTP manager enters the server's startup hook once (`streamable_http_manager.py`), so that's where the upstream connections open.

### What the experiments showed before building
| Experiment | Result | Consequence |
|---|---|---|
| 20 concurrent calls on one connection | All worked, 0.11 s | One shared connection per upstream is fine |
| Filesystem restarted | Every call: -32001 "Session not found"; the connection never recovers by itself | Reconnect, then retry once |
| Notes restarted | Kept working on the same connection | The 2026-07-28 protocol has no session to lose |
| Notes stopped mid-use | The call was cancelled, the connection died for good, and the error escaped the caller's code | Each connection in its own background task |
| Error codes | `REQUEST_TIMEOUT` is also -32001 | The gateway's own timer, plus "session" in the message, before retrying |

### Test results (in Docker)
- 17 tools listed with correct prefixes; hint labels unchanged; unknown or unprefixed names refused.
- Filesystem restarted: the next call reconnected and succeeded (0.30 s), with no error to the agent.
- Notes stopped: the in-flight call got "may or may not have run"; notes tools vanished from the list; later calls failed at once; fs unaffected; notes back 1 s after it started.
- Filesystem frozen (`docker pause`): gave up after 30.03 s with "may or may not have run", then worked again.
- 50 concurrent calls: 0 failures, 0.15 s.
- Gateway started with fs down: served notes alone, retried at 1, 2, 4 s, and listed all 17 tools 5 s after fs returned.
- Upstream ports 8001 and 8002 refuse connections; everything works through 8000.

---

## 11. Database

Decided one question at a time and built 23 Oct 2026. The gateway started using it in Phase 2 (27 Oct).

### Running PostgreSQL
| Choice | Why | Say it in an interview |
|---|---|---|
| **PostgreSQL 18** | The newest finished version; 19 was only a release candidate | "I picked the latest stable release, not the preview." |
| **Its own volume** (`pgdata`) | Survives restarts and `down`; only `down -v` wipes it | "The database's data is separate from the container, so restarting or rebuilding never loses it." |
| **No published port** | The most valuable data gets no open door; look inside with `docker compose exec postgres psql` | "The database isn't exposed at all; only the services that need it can reach it." |
| **Passwords in `.env`** | Never committed; `.env.example` shows what to fill in; Compose refuses to start without them | "Secrets live in an uncommitted env file; the repo only has an example with placeholders." |
| **Two logins** | `migrator` builds tables; `gateway` reads settings and can only *add* log rows | "The app's database user can add audit records but not change them, so the audit trail can't be erased even if the app is hacked." |
| **384 MB cap, small settings** | Tiny data, 8 GB Mac shared with everything | "I sized the database for the workload and capped it." |

- **Detail worth knowing:** PostgreSQL 18 moved its data folder to `/var/lib/postgresql`. Mounting the volume at the old `.../data` path is a known way to lose data on 18. I checked the image instead of copying an old example.
- Runs as its own `postgres` user from the start, so it needs no root step and no Linux capabilities, and its filesystem is read-only like the others.

### Migrations with dbmate
- **What a migration is:** a numbered SQL file that changes the database. A tool runs the ones that haven't run yet, in order, and records them, so every environment ends up identical.
- **Why dbmate:** plain SQL files with an `up` and a `down` part, a 34 MB image, actively maintained. Alembic writes migrations in Python and needs SQLAlchemy, which is more than this project needs.
- A one-off `migrate` service runs them and exits; it also writes `db/schema.sql`, the whole current schema in one readable file.
- **Say it:** *"Database changes are numbered SQL files in git, and a tool applies the missing ones in order, so every environment ends up identical."*

### The tables
| Table | What it holds | Key choice |
|---|---|---|
| `agents` | AI agents allowed to use the gateway | Disabled by stamping a date, never deleted; has an owner |
| `api_keys` | The agents' keys | Only a SHA-256 hash; first characters kept to tell keys apart; several per agent for rotation |
| `upstreams` | The MCP servers | Name is the tool prefix; the gateway rereads it every 30 seconds (since 27 Oct); `auth_env` names a token variable (15 Dec) |
| `policies` | Allow/deny per agent, server, and tool (blank: all tools) | Deny beats allow; no rule means safe defaults: read yes, write and delete no |
| `rate_limits` | Calls per minute for one agent, overall or on one tool (added 13 Dec) | Only overrides; no row means the defaults. Upstream and tool both set or both blank |
| `audit_log` | Every agent request, including denials and failures | Append-only; secrets blanked; large arguments stored as size plus hash; each row hashes the one before (since 13 Dec) |
| `events` | Every change, by a person or detected by the gateway | Append-only; who, what, why, before and after |
| `idempotency_keys` | Keys in use, their call's status, the saved answer (added 14 Dec) | The gateway may update and delete these (not a log); 24 hours |

- **Why SHA-256 for keys, not bcrypt:** bcrypt is slow on purpose to protect guessable human passwords. API keys are long and random, so they can't be guessed, and a fast hash lets the gateway look a key up on every call.
- **Current state vs history:** `disabled_at` answers "is it blocked now?" quickly; the `events` table keeps every change, so nothing is overwritten.
- **One events table, not two:** changes made by people and outages the gateway detects are both "something changed", told apart by the `actor` column. Only changes are recorded, not every reconnect attempt.
- **The audit log records what was done, not the data.** A `write_file` call's argument *is* the file; storing it would duplicate the file and possibly private text. Large values become `<1048576 bytes, sha256 a91f...>`, which proves what was written without keeping it.
- **At a million calls:** about 0.5 GB and 12 inserts a second, which PostgreSQL handles easily. Built now: indexes on time and on agent + time. The scale path, documented but not built: monthly partitions, a retention period with archiving, and Kafka for audit writes (already in the plan). Trade-off for the audit log: the hash chain forces one-at-a-time inserts, so at much larger scale you'd chain per day or per batch.
- **The database enforces the rules too:** unique names, allow/deny only, no `__` in server names, http(s) URLs only, one "all tools" rule per agent and server (`UNIQUE NULLS NOT DISTINCT`), and no "denied" row with a result.

### Test results
- Migrations: a second run did nothing; all six rolled back cleanly and re-applied.
- As the `gateway` login: reading settings and adding log rows worked. Changing, deleting, or emptying the logs, changing settings, giving itself a permission, creating or dropping tables, and a wrong password were all refused by the database.
- Every rule above rejected bad data.
- Data survived a restart. Memory: 23 MB of 384.

---

## 12. Regression tests

Added 23 Oct 2026, before Phase 2, so new work can't quietly break what already works.

| Choice | Why | Say it in an interview |
|---|---|---|
| **Two kinds of tests** | Fast ones catch logic bugs in seconds; full-system ones prove the pieces work together | "Fast unit tests catch logic bugs in seconds; full-stack tests replay real failures like a server crashing mid-call." |
| **pytest, development-only** | The standard tool; async tests use anyio's plugin, which was already installed | "Test tooling is a dev-only dependency, so it never ships in the production images." |
| **A throwaway copy of the stack** | Own project name, volumes, random passwords, port 18000; deleted afterwards even on failure | "Integration tests run against an isolated, throwaway copy of the stack, so they're repeatable and never touch real data." |
| **Fast by default** | `uv run pytest` takes seconds; `-m system` about 6 minutes | "Unit tests run by default; the slower system tests are one flag away and run before every commit, and in CI." |

- **What the fast tests cover (55):** notes tools, validation, ids, saving and the old file format (the notes server runs in-process with a temp file); config rules; tool naming and routing; and every retry, timeout, and health-check rule, using a fake upstream connection that can be told to fail in specific ways.
- **What the system tests cover (19):** only the gateway is exposed; all 17 tools; restarts, a stopped server, a frozen server, 50 concurrent calls; escape attempts; Supergateway logging no file contents; migrations; and the gateway's database login being refused every change.
- **Stable:** the full suite passed twice in a row before being called done.

### What the tests found on their first run
1. **A real bug: ids could be reused after a restart.** Add notes 1 and 2, delete 2, restart: the server derived the next id from the highest saved one, 1, and handed out 2 again. The manual test had only deleted a note that wasn't the highest. **Fix:** save the counter in the file with the notes, like a database sequence. The old file format still loads and converts on the next save; verified on the real data (next id 11 after highest-ever 10, then kept at 12 after deleting 11).
2. **A real gap: the gateway only noticed a dead upstream when an agent's call failed on it.** The notes server uses the newer protocol with no lasting connection, so nothing told the gateway it had stopped; its tools stayed listed. **Fix (approved):** the gateway pings each upstream every 10 seconds, with 5 seconds to answer, and hides it as soon as a ping fails. Side effect: the pings keep the Filesystem server's 30-minute idle session from expiring.
3. **Mistakes in the tests themselves,** which a second run also caught: waiting on the gateway's health page instead of the container after a restart, a stopped server not restarted when its test failed, and treating a still-running container's exit code 0 as "finished". Fixed, then two clean runs in a row.

- **Say it:** *"Writing the regression suite found a real id-reuse bug that manual testing missed, and showed the gateway couldn't notice a dead server until a user hit it, so I added a health check."*

---

## 13. Access control: database, API keys, permissions, and rate limits

Decided one question at a time. The database connection was built 27 Oct (`gateway/db.py`), API keys 28 Oct (`gateway/auth.py`, `gateway/admin.py`), permissions 5 Dec (`gateway/permissions.py`).

### asyncpg, with a pool of 5 connections
- **Why asyncpg:** the gateway is async from end to end, and asyncpg is built for that and fast. psycopg 3 also has an async mode, but it's a general-purpose driver.
- **What a pool is:** opening a connection is slow (handshake, password check), so 5 are opened at startup and reused. A request borrows a free one and hands it back. They're identical, like checkout lanes.
- **Why 5:** queries take about a millisecond, so 5 connections serve thousands a second. Each one is a PostgreSQL process with its own memory, and the server allows 20 in total: 5 per gateway leaves room for a second gateway copy, the migration job, and `psql`.
- **Login:** the standard `PGHOST`, `PGUSER`, `PGPASSWORD`, `PGDATABASE`, `PGSSLMODE` variables, which asyncpg reads itself (checked in its source). The password comes from `.env` through Compose and never appears in a URL or in code.
- **Interview line:** "The gateway is async, so I used asyncpg with a small pool of 5. Requests borrow a ready connection instead of opening one, and the pool stays well under PostgreSQL's connection limit."

### When the database is down: ride it out, then fail closed
- **Settings are a copy in memory,** refreshed every 30 seconds. If a refresh fails, the gateway keeps the last good copy.
- **Log rows go into an in-memory queue,** written in batches by a background task, oldest first. A row leaves the queue only after it's written, and a batch is all-or-nothing (asyncpg's `executemany`, checked in its source), so an outage loses nothing and keeps the order the hash chain will need. A call also no longer waits for its log write.
- **Two limits:** the copy is trusted for at most 5 minutes without a refresh, because a revoked key or disabled upstream isn't seen while the database is down. The queue holds at most 10,000 rows (about 10 MB of the gateway's 256 MB). Past either limit, calls are refused: "The gateway can't verify access right now. The call was not sent."
- **At startup** there's no copy yet, so the gateway waits for the database. It doesn't start from a snapshot on disk, because a snapshot could be hours old and let a revoked key back in. Compose already starts the gateway only after the migrations finish.
- **Cost:** rows still in the queue are lost if the gateway is killed suddenly (out of memory, power loss); a normal shutdown flushes them (next section). The next step would be a buffer file on a volume. Also, if a batch is written but the reply is lost, the retry writes it twice; rare, and visible.
- **Tested:** PostgreSQL stopped in the full system: calls kept working, an upstream going down was queued, and the row reached the database after PostgreSQL came back.
- **Interview line:** "Settings are cached and refreshed every 30 seconds, and audit rows go through a queue written in batches, so a short database outage doesn't stop agents. Both are capped, at 5 minutes and 10,000 rows, and past either cap the gateway fails closed, because an unchecked or unrecorded tool call is worse than a short outage."

### Shutdown: flush the log queue first
- **The gap:** on shutdown the writer was cancelled, so rows still in the queue were lost on every normal restart.
- **The fix:** on shutdown the writer finishes the batch it's on, then writes everything still queued, then the pool closes (`Database.writing()` in `gateway/db.py`). It isn't cancelled mid-batch, because then we couldn't tell whether that batch was saved, and writing it again could duplicate it.
- **A time budget inside Docker's 10 seconds** (after that, Docker kills the process): up to 3 seconds for agent requests still in progress (`timeout_graceful_shutdown` in uvicorn), up to 5 seconds for the flush, 2 spare. Past 5 seconds (database down), the gateway logs how many rows weren't confirmed written, so a loss is never silent.
- **Why the 3-second limit matters:** uvicorn runs the shutdown code only after every request in progress has finished, and by default it waits forever (checked in its source). One call still running, for example to a frozen or slow upstream, would use up all 10 seconds and the flush would never run. Idle connections don't count: uvicorn closes them at once (tested below).
- **What it can't cover:** a sudden kill (out of memory, power loss, `kill -9`) runs no code, so whatever is queued then is lost. PostgreSQL itself stays consistent: a half-written batch is rolled back, never kept halfway. Today the queue holds only upstream up/down events and is usually empty, so little is at risk; it matters once every call is audited (see Still to decide).
- **A bug found while planning the Docker test:** after a failed write, the writer pauses before retrying, up to 30 seconds. The shutdown signal only woke a writer waiting for new rows, not one in that pause, so if the database came back and the gateway was then stopped, the writer slept past the 5-second limit and the rows were lost. Fix: shutdown also ends the pause, and during shutdown retries come every half second. A unit test fails without the fix and passes with it.
- **Tested with the fake database:** rows left in the queue are written on shutdown; a batch in progress finishes and nothing is written twice; a retry pause is cut short; with the database down, shutdown gives up after the limit and logs the count.
- **Tested in Docker** (a throwaway copy of the stack): (1) PostgreSQL stopped, notes stopped so an `upstream_down` row was queued, PostgreSQL restarted, gateway stopped during the writer's retry pause: the row reached the `events` table and the log said "all log rows written". (2) An agent mid-call to a frozen notes server (`docker pause`): the gateway stopped in 3.6 seconds, uvicorn cancelled the call at 3 seconds, then the flush ran. (3) The same with the cap removed: 7.0 seconds, and only because the health ping happened to notice the frozen server and end the call. With a frozen server the ping can take up to 15 seconds, and a slow but alive server can hold a call for 30, past Docker's 10. An idle connected agent doesn't delay shutdown at all (0.7 seconds): only requests in progress do.
- **Interview line:** "On shutdown the gateway flushes its audit queue with a 5-second limit, inside Docker's 10-second grace period, after capping the wait for requests in progress at 3 seconds. Rows it couldn't save are logged, so a loss is never silent. A sudden kill can still lose queued rows, which is why every-call auditing will need a decision about writing before forwarding."

### The upstream list moved into the database
- **Before:** `gateway/upstreams.toml`, baked into the image. A change meant a rebuild and restart, and nothing recorded it.
- **Now:** rows in the `upstreams` table. The gateway rereads it every 30 seconds and adjusts without a restart: new names start, removed or disabled ones stop, a changed URL reconnects, and unchanged upstreams keep their connection.
- **Seeded by a migration** (`20261027000001_add_demo_upstreams.sql`), so a fresh stack starts with notes and fs.
- **Naming rule** (the name is the tool prefix): enforced by the table's check constraint, which the gateway's login can't change. The old config file's validation and its tests were removed; the database tests cover the same names.
- **Events:** the gateway records `upstream_down` and `upstream_up` in `events`, once per change, not once per reconnect attempt. Changes people make will be recorded by the admin API, when it exists; until then, changes made with plain SQL aren't recorded.
- **Tested:** disabling fs with one SQL statement removed its tools within 30 seconds, with no restart; re-enabling brought them back.
- **Interview line:** "Upstreams live in PostgreSQL with the rest of the settings. The gateway refreshes them every 30 seconds, so adding or disabling a server needs no restart."

### API keys: how they're sent
- **`Authorization: Bearer gw_...`** on every request: the standard header that MCP clients, curl, and Inspector already support. "Bearer" means whoever holds it gets in, like a cinema ticket.
- **Not in the URL** (`?key=`), because URLs end up in logs, history, and proxies. **Not a custom header** (`X-API-Key`), because every tool would have to be told about it.
- **401 before any MCP work** for a missing, unknown, or revoked key or a disabled agent, with the same message for each, so a caller learns nothing. The answer carries `WWW-Authenticate: Bearer`, as HTTP expects. Only `/health` is open, because Docker's healthcheck calls it and it shows status, not tools.
- **Plain ASGI middleware** (`gateway/auth.py`), not Starlette's `BaseHTTPMiddleware`, which is known to interfere with streaming responses; MCP streams.
- **The call handler knows who's calling:** the check puts the key's agent on the request, and the handler reads it from `ctx.request` (checked in the SDK source). Permissions and the audit log use it.
- **Interview line:** "Agents send their key in the standard Authorization: Bearer header. A missing or wrong key gets a 401 before anything else runs, so an unknown caller can't even see the tool list."

### API keys: what they look like
- **`gw_` plus 32 random bytes** from Python's `secrets` module, written as 43 URL-safe characters (each carries 6 bits: 256 ÷ 6 ≈ 43). 46 characters in all.
- **`gw_` at the front** so people and secret scanners can recognise a leaked key.
- **Stored:** only the SHA-256 hash and the first 8 characters, the label (like a card's last 4 digits). The label shows 5 random characters, about 30 of the 256 bits, so the rest is still unguessable. Logs and the admin command name keys by label.
- **Shown once,** at creation. A lost key is replaced, never recovered.
- **Interview line:** "Keys are a gw_ prefix plus 32 random bytes. The database keeps only a SHA-256 hash and the first 8 characters, so a key can be identified in logs but never recovered."

### API keys: how they're checked
- **Against the in-memory copy,** refreshed every 30 seconds with the upstream list, in one read-only transaction at REPEATABLE READ so both come from the same moment. Only working keys are loaded: not revoked, and their agent not disabled.
- **The copy holds hashes, never keys,** so a memory dump doesn't reveal a working key. Lookup is by hash in a dictionary, so response time can't reveal how much of a guess was right.
- **Cost:** a revoked key keeps working for up to 30 seconds. If the copy is more than 5 minutes old, every request gets 503 (fail closed).
- **Planned, not built:** a Redis "refresh now" signal, so every gateway copy drops a revoked key within about a second. See "Refresh signal" below. Redis would carry the signal, never the keys: checking keys there would add a network trip per request and a new single point of failure.
- **Interview line:** "Keys are checked against an in-memory table of SHA-256 hashes, refreshed every 30 seconds, so authentication never waits on the database. A revoked key works for up to 30 seconds; my planned fix is a Redis pub/sub signal, with the poll kept as a backup."

### API keys: how they're created
- **A small admin command,** `docker compose run --rm admin ...` (`gateway/admin.py`): `create-agent`, `create-key`, `revoke-key`, `list-keys`. A Compose service on the gateway's image that only runs when called (`profiles: [tools]`).
- **Builder login:** the gateway's own login can only read keys, so it can never create one.
- **Recorded:** each change and its `events` row are written in one transaction, both or neither, with the person's name (`ADMIN_ACTOR`, which Compose fills from your username).
- **Not plain SQL,** which would mean hashing by hand, keys in terminal history, and nothing recorded. **Not an admin web API yet:** it needs its own admin login, which is a topic of its own; it will reuse these functions.
- **Labels stay unique among working keys:** on the rare clash, a new key is drawn.
- **Tested:** a revoked key was refused within 30 seconds while the agent's other key kept working; disabling the agent shut out the other key too; `list-keys` never shows a key; the hash is all that's stored.
- **Interview line:** "Keys are created with a small admin command that uses a separate database login. It stores only the hash, prints the key once, and records who did it in the events table."

### Permissions: where the rules are kept
- **In the same in-memory copy** as the keys and upstreams, read in the same 30-second transaction, so all three come from the same moment. That takes REPEATABLE READ: at PostgreSQL's default, READ COMMITTED, each query sees its own moment, so an admin change landing between two queries could be half-loaded until the next refresh. The first version missed this; fixed on 11 Dec. Every call checks locally: no network trip, and it keeps working through a short database outage.
- **Not Redis,** although PLAN.md first said so. A Redis cache would add a network hop to every call and a second thing that can fail, for no gain at this size. PLAN's "if behind schedule" list already allowed dropping it.
- **Cost:** a rule change takes up to 30 seconds, like revoking a key. The planned refresh signal (below, not built yet) would fix both at once.
- **Interview line:** "Permissions are checked against an in-memory copy of the rules, refreshed every 30 seconds with the rest of the settings. No network hop per call, and it rides out short database outages. The cost is up to 30 seconds before a change applies; my planned fix is a Redis pub/sub signal, with the poll kept as a backup."

### Refresh signal: making a revoke near-instant (planned, not built)
- **Today:** each gateway polls PostgreSQL every 30 seconds, so staleness is bounded: a change applies within 30 seconds while the database is up. During an outage the last good copy is trusted for up to 5 minutes.
- **Why it matters:** a grant arriving late is only a delay. A revoke arriving late is a security gap, because a leaked key or a removed permission keeps working until the next poll.
- **Plan:** after an admin change commits, publish "refresh now" on a Redis channel. Every gateway subscribes and rereads its settings from PostgreSQL at once. The message carries no settings, so PostgreSQL stays the only source of truth.
- **The 30-second poll stays as the backup:** Redis pub/sub doesn't store messages, so a gateway that is disconnected at that moment misses the signal. The worst case is then the same as today.
- **Alternative, PostgreSQL `LISTEN`/`NOTIFY`:** needs no Redis, and the notification is sent only if the admin's transaction commits. But each gateway must hold one connection open just to listen, and a disconnected gateway misses notifications here too, so the poll would still be needed.
- **Why Redis first:** it already runs for the rate limits, and the signal doesn't use up a PostgreSQL connection per gateway.
- **Interview line:** "Each gateway polls Postgres every 30 seconds, which is fine for a grant but weak for a revoke. My planned fix is a Redis pub/sub signal that triggers an immediate refresh, with the poll kept as a backup because pub/sub can lose messages."

### Permissions: the order of the check
- **1. A deny rule** for this tool, or for every tool on its upstream: denied. Deny beats allow, whichever is more specific.
- **2. An allow rule** for this tool or for the whole upstream: allowed.
- **3. No rule:** allowed only if the upstream labels the tool read-only (`readOnlyHint: true`). A tool without the label counts as not read-only, which matches the MCP spec. So writes and destructive tools both need an allow rule.
- **Why trust the label at all:** it can only open the safe default (reads), and a deny rule overrides it. A server that labels `delete_note` read-only is fixed with one `deny`, without waiting for the server to be fixed.
- **Not "deny everything until allowed":** safer on paper, but every agent would need a rule for every read tool before doing anything, and deny rules already cover a lying server.
- **Interview line:** "By default the gateway allows only tools the server labels read-only; anything unlabelled is denied, and a deny rule in Postgres overrides the label. Labels are hints, so they can only open the safe defaults. My database has the final say."

### Permissions: what an agent sees and hears
- **A filtered tool list:** each agent's `tools/list` shows only the tools it may call, so a model doesn't waste a turn on a tool it will be refused, and doesn't learn what else sits behind the gateway.
- **And a check on every call,** because an agent can call a name it guessed or remembered from before a rule changed. The filtered list is the menu; the call check is the lock.
- **A denied call gets "Unknown tool",** the same answer as a tool that doesn't exist, so an agent can't map what's there by trying names. Same idea as one 401 for every bad key. The real reason ("denied by a rule", "not labelled read-only, and no rule allows it") goes to the gateway's log and the audit log.
- **Checked right before sending,** with no pause in between, so the upstream's tool list can't change between the check and the call.
- **A down upstream** has no tool list to check against, so its calls get the usual "unavailable" answer, whatever the rules. Nothing is sent either way.
- **Interview line:** "The tool list is filtered per agent, but the real enforcement is the check on every call, because a hidden tool can still be called by name. A denied call looks exactly like an unknown tool, so agents can't probe what exists; the reason is logged for the owner."

### Permissions: how rules are changed
- **Four more admin commands:** `allow`, `deny`, `remove-rule`, `list-rules`. Leaving out the tool name means every tool on that upstream.
- **One rule per agent, upstream, and tool** (the table's `UNIQUE NULLS NOT DISTINCT`), so `allow` on a denied tool flips it rather than adding a second rule. The current rule is read with `FOR UPDATE`, so two people changing the same rule at once take turns.
- **Recorded:** each change and its `events` row commit in one transaction, with who did it and the effect before and after (`policy_created`, `policy_changed`, `policy_removed`).
- **Tool names aren't checked against the upstream,** because the admin command doesn't talk to upstreams (and one may be down). A typo makes a rule that matches nothing; `list-rules` shows it.
- **Interview line:** "Rules are managed with the same admin command as keys. Each change and its audit event commit in one transaction, so there's always a record of who changed a permission and what it was before."

### Permissions: tested
- **Fast tests:** the order of the check (deny beats allow both ways, labels, unlabelled tools, rules scoped to one agent and one upstream), the filtered list, a denied call never sent and its reason logged, and rules surviving a database outage.
- **Full system:** a new agent with no rules saw `notes__search_notes` but not `add_note`, `delete_note`, or `fs__write_file`, and a call to `add_note` got "Unknown tool" and saved nothing. After `allow add_note` and `deny search_notes`, within 30 seconds the list flipped and so did the calls. The gateway's log had both reasons, and `events` had each change with its before and after.

### Found while testing permissions
- **The admin image was never rebuilt.** It's in the `tools` profile, so `docker compose up --build` skips it. The system tests had been running admin from a stale image without noticing, because the admin code hadn't changed. They now build it explicitly. Day to day the same applies: after changing admin code, run `docker compose build admin`.
- **OrbStack loses the port forward** when a new gateway container takes the IP address another container has just freed (seen with its Docker 29.4 engine). The startup-with-fs-down test therefore asks the gateway's health from inside its container, and the tests after it use only the database.
- **The health-check ping is gone from the protocol.** The MCP spec version dated 2026-07-28 removed `ping`, and the notes server answers it with `404 Method not found`. So every 10 seconds the gateway dropped a healthy connection and reconnected. It had been happening since Phase 1 and went unnoticed, because the reconnect takes milliseconds. Fixed 6 Dec (next section).

### Health check: ask for the tool list, not ping (6 Dec)
- **What we found:** our two upstreams speak different protocol versions. Notes (new SDK) agrees to 2026-07-28, where `ping` is gone but `server/discover` works. The Filesystem server (behind Supergateway) agrees to 2025-11-25, where `ping` works but `discover` doesn't. Tested from inside the gateway's container, twice each.
- **The check now:** every 10 seconds, `tools/list` with the SDK's cache bypassed (a cached answer proves nothing), 5 seconds to answer. It works on both versions, so there's one code path.
- **It proves more than "alive":** the server is doing real MCP work.
- **And it keeps the tool list current:** before, the gateway read each upstream's tools only when it connected, so a tool the server added, removed, or relabelled wasn't seen until a reconnect. That matters because permissions depend on each tool's read-only label. A check that lands on a connection that's already been replaced changes nothing.
- **Not `ping` on old servers and `discover` on new ones:** two code paths, and a third whenever the protocol changes again. **Not forcing the old protocol:** `ping` would work, but the gateway would be stuck on an outdated version.
- **Cost:** a tool list is a few KB instead of a tiny ping. Every 10 seconds for two servers, that's nothing.
- **Tested:** a new system test watches a healthy stack for 25 seconds (two checks) and fails on any reconnect. Against the old code it failed (2 reconnects); against the new code it passes. Fast tests: a failed check drops the connection, a changed tool list is picked up, a check on a replaced connection changes nothing.
- **Interview line:** "The 2026 MCP spec removed ping, and my two upstreams speak different protocol versions, so the health check asks each one for its tool list instead, the one request every version supports. It proves the server can do real work, and it keeps the gateway's copy of each tool's labels current, which matters because permissions depend on them."

### Rate limits: what a bucket counts (10 Dec)
- **Two buckets per call:** the agent's overall bucket and its bucket for that one tool. A call goes through only if both have a token, and one Lua script checks both, so a refused call doesn't spend a token from the other.
- **Why both:** the overall bucket keeps one agent from flooding the gateway; the per-tool bucket keeps it from hammering one expensive or risky tool while its total looks fine.
- **Not agent only:** an agent could spend its whole budget on writes. **Not tool only:** an agent with 20 tools would get 20 times the traffic.
- **Standard practice:** layered limits, like GitHub's main and secondary limits or Stripe's per-account and per-endpoint ones. The all-or-nothing check is a small extra: many systems check each limit separately and accept a wasted token.
- **Cost:** one Redis round trip either way, since both keys are in the same script. The second bucket adds microseconds of work inside Redis.
- **Interview line:** "Each call takes a token from the agent's overall bucket and from its bucket for that tool, like GitHub's primary and secondary limits. Both are checked in one Lua script: one round trip, all or nothing."

### Rate limits: the numbers (10-13 Dec)
- **One number, calls per minute.** The bucket holds that many and refills at that rate: `60/min` means a burst of up to 60, then one a second. A separate burst setting can be added later if a real need shows up.
- **Defaults 120 a minute overall and 60 per tool,** from `RATE_LIMIT_PER_MINUTE` and `RATE_LIMIT_PER_TOOL_PER_MINUTE`. An agent thinks between calls, so 120 doesn't get in its way, but it stops one stuck in a loop, the main danger with AI agents. Per tool is half, so one tool can't use the whole budget. A bad value stops the gateway at startup.
- **These are starting guesses,** to be tuned from the audit log's real traffic.
- **Not lower (30):** a busy legitimate agent would hit it, and annoying limits get switched off. **Not unlimited by default:** a new agent in a loop is exactly the case to stop.

### Rate limits: where overrides are kept (11-13 Dec)
- **Defaults for everyone, overrides per agent** in a `rate_limits` table, loaded into the in-memory copy with the upstreams, keys, and rules (the same 30-second, REPEATABLE READ load). A limit changes without a restart, and every change has an `events` row.
- **A row is one of the two buckets:** an agent's overall limit (upstream and tool blank) or its limit on one tool. No "every tool on an upstream" row, which would need a third bucket or an ambiguous meaning.
- **No duplicates, enforced by the database:** `UNIQUE NULLS NOT DISTINCT (agent, upstream, tool)`, because a plain UNIQUE treats blanks as different and would allow two overall limits for one agent; and a CHECK that upstream and tool are both set or both blank. Limits are 1 to 1,000,000 a minute; blocking a tool is what deny is for.
- **Admin commands:** `limit AGENT [UPSTREAM TOOL] N/min`, `remove-limit`, `list-limits`, with `rate_limit_created`, `rate_limit_changed`, and `rate_limit_removed` events (before and after). If two admins add the same limit at the same moment, the unique constraint lets one through and the other is told to run the command again.
- **Not a materialized view for the load:** the tables are tiny and the load runs in the background every 30 seconds, so there's nothing to speed up, and it would add a second layer of staleness.
- **Tested:** fast tests for which limit applies (defaults, an override touching only its own bucket, another agent, the same tool name on another upstream), the env settings, and the command's parsing. Full system: changes recorded with before and after; the database refuses a second overall limit and a half (upstream without tool) limit; the gateway's own login loads the table.
- **Interview line:** "Defaults from config, overrides per agent in Postgres, loaded with the rest of the settings so they change without a restart. A unique constraint with NULLS NOT DISTINCT makes a duplicate limit impossible at the database level."

### Rate limits: what a limited agent sees (13 Dec)
- **A tool error result** (`isError: true`), not a protocol error: `Rate limited: too many calls to notes__add_note. Try again in 4 seconds.` The same facts go in the structured content too, `{"error": "rate_limited", "retry_after_seconds": 4}`, so code can read them without parsing text.
- **Why:** the MCP spec puts errors the model should react to in the tool result. The agent is a model; if it sees the exact wait, it can wait or do something else. A protocol error is often handled by the client app and never reaches the model, which may then retry at once.
- **The wait is exact,** worked out from the tokens missing and the refill rate, and rounded up to whole seconds.
- **Not a protocol error:** that's for "this tool doesn't exist", and for denials, where hiding the tool is the point. Here the agent should understand and adapt. **Not HTTP 429:** one HTTP connection carries the whole MCP session, and many clients read a 429 as "server down", not "slow down on this one tool".
- **Interview line:** "A limited call gets a tool error result that says which limit was hit and exactly how many seconds to wait, as text for the model and structured data for code. A protocol error would often never reach the model."

### Rate limits: when Redis is down (13 Dec)
- **Fail open:** each check gets 0.1 seconds. If Redis is down or slow, the call goes ahead unlimited, the gateway logs a warning, and `/health` shows Redis as down.
- **Why:** the limiter protects the gateway; it isn't the gateway's job. Blocking every call would turn a Redis outage into a full outage. Permissions still apply, since they don't use Redis.
- **Not the same as the database rule, on purpose:** a stale database copy can let a revoked key keep working, a security risk, so that fails closed. Redis down only means an agent can go over its speed limit for a while.
- **The short timeout matters as much as the choice:** a slow Redis is worse than a dead one, because every call would wait on it.
- **Not fail closed:** Redis would become a single point of failure for every agent; worth it only where extra calls cost real money or security, like payments or logins. **Not a rough per-gateway limit in memory meanwhile:** a second limiter to build and test, inexact across several gateways.
- **Interview line:** "Fail open with a short timeout. The limiter protects the gateway, so its outage shouldn't become the gateway's outage. A stale key list is a security risk; a missing speed limit isn't."

### Redis: no saving to disk (13 Dec)
- **Memory only:** no snapshots, no append-only file, no volume. Redis runs with a read-only filesystem like the other containers.
- **Why:** buckets are short-lived; idle ones expire after their refill time anyway. After a restart every bucket comes back full, which is what an agent quiet for a minute gets too.
- **Cost:** right after a Redis restart, every agent may burst up to its full limit once. The restart is logged, so such a burst can be explained.
- **Not saving to disk:** that's for data you can't lose (sessions, queues). Here it would add disk writes and a volume to protect counters that refill in a minute.
- **Interview line:** "No persistence. A lost bucket comes back full, the same as an idle agent's, so persistence would cost disk writes and a volume for nothing."

### Redis: noticing a restart (13 Dec)
- **Every 10 seconds the gateway reads Redis's `run_id`** (`INFO server`), a random ID that's new each time Redis starts. If it changed, the gateway logs `redis: restarted, rate-limit buckets reset to full` and writes a `redis_restarted` event. No answer: `redis: down` in the log, the events table, and `/health`; the next answer: `redis: back up`.
- **Why the ID:** it catches every restart, even one that finishes between two checks, which is the usual case in Docker. Watching only for errors misses those. Watching uptime go down also works, but "the ID changed" is simpler to explain and harder to get wrong.
- **Cost:** 0.1 requests a second and 1-2 KB each, about a hundredth of the per-call limit checks at a modest 10 calls a second. The upstream health checks already do the same every 10 seconds with bigger answers.
- **Interview line:** "Every 10 seconds the gateway reads Redis's run_id, which is new on every start. If it changed, all buckets reset to full, so I log it and write an event. Even a one-second restart is caught."

### Redis and the call path: the defaults (13 Dec)
Standard choices, approved together:
- **Redis 8.12, the official Alpine image,** hardened like the other containers: non-root (uid 999), read-only filesystem, no Linux capabilities, 64 MB memory cap (it uses about 27 MB), no published port. Valkey would run the same commands and scripts unchanged.
- **A password from `.env`,** passed in on stdin (`redis-server -` reads settings from it), because command-line arguments are visible to anyone who runs `ps`.
- **32 MB of data, least recently used bucket dropped when full.** That holds well over 100,000 buckets, and a dropped bucket just comes back full.
- **Order:** API key, then permissions, then the rate limit, then send. A denied call never spends a token, and neither does a call to a down upstream, which is never sent. **Only tool calls count;** listing tools is free.
- **A token is spent when the call is sent,** even if the upstream then fails; otherwise an agent could hammer a broken upstream for free.
- **Key names:** `rl:{7}` (agent 7 overall) and `rl:{7}:notes:add_note`. `{7}` is a hash tag: if Redis is ever split across servers (Redis Cluster), both of an agent's keys stay on one server, which a two-key script needs.
- **The client:** redis-py, with a 0.1-second timeout and no automatic retries (its defaults are 5 seconds and three retries).

### Rate limits: how the script works (13 Dec)
- **One Lua script, two buckets, one round trip.** For each bucket it reads the tokens and when they were counted, adds what was earned since (lazy refill: nothing runs between calls), and caps it at the limit. If both have a whole token, it takes one from each; if not, it takes nothing and returns which bucket is empty and how many milliseconds until it has a token.
- **Redis's clock** (`TIME`), so gateways whose clocks differ still agree, and the elapsed time is never counted as negative.
- **Each bucket expires 60 seconds after its last use,** the time any bucket takes to refill completely, so an expired bucket and a new full one are the same.
- **The script is sent once and then called by its hash;** if Redis restarted and lost it, redis-py sends it again.
- **Tested:** fast tests with a fake Redis (the refusal, the rounding, the hash tag, failing open on errors and on a slow Redis, the restart check, a denied call or a down upstream spending nothing). Full system, against real Redis: 25 calls at once on a 10-a-minute tool limit let exactly 10 through, the rest said how long to wait, another tool was unaffected, and after that wait the bucket had refilled; an overall limit of 3 counted calls to different tools; with Redis stopped, calls went through and `/health` said so, and after it restarted the events showed `redis_down`, `redis_up`, `redis_restarted`, the buckets were full again, and the limit applied again.
- **Interview line:** "A Lua script reads both buckets, refills them for the time passed using Redis's clock, and takes a token from both or neither. Redis runs it as one step, so 25 simultaneous calls on a limit of 10 let exactly 10 through, which the system test checks against real Redis."

### Audit log: when a call's row is saved (13 Dec)
- **Read-only tools** (the server marks them `readOnlyHint`): the row goes into the in-memory queue after the call and is written in batches. The agent never waits on the database.
- **Every other tool** (writes, deletes, unlabelled or unknown): before the call is sent, the gateway saves a short "started" row and waits for PostgreSQL to confirm. The full row follows through the queue. An unknown kind of tool is treated like a write, the same safe default permissions use.
- **Why:** a change to data is never made without a saved record. A sudden kill can lose the record of a few reads, never of a change. Reads, usually most calls, stay fast.
- **Options considered:** queue everything (fastest, but a crash can lose the record of a write that happened); wait for every call (safest, but every read pays and nothing works while the database is down); a buffer file on a volume (survives a crash, but needs `fsync` and replay on restart); Redis (no gain: ours saves nothing to disk); Kafka (durable and shared, but about 1 GB of RAM and another service; kept for Later).
- **Cost:** about 1-3 ms more per write call (an estimate; the Phase 4 load test will measure it). While the database is down, write calls stop at once; reads keep working.
- **Write-heavy servers:** each write's insert runs in parallel on its own connection. "Started" rows stay out of the hash chain, so they never have to happen one at a time. If they ever became the bottleneck: group commit (one insert for the rows that arrive within a millisecond or two), as PostgreSQL's own write-ahead log does.
- **A check in the middle of a call** (MCP elicitation, where the server asks the agent a question) is still one call: "started" row before, full row after. The gateway doesn't pass those questions through yet.
- **Interview line:** "Reads are audited in the background, but anything that isn't read-only is only forwarded after its 'started' row is safely in PostgreSQL. A crash can lose the record of a read, never of a change."

### Audit log: the hash chain (13 Dec)
- **How:** each row stores `prev_hash` (the row before it) and `row_hash`, a SHA-256 of its own fields plus `prev_hash`. Editing or deleting an old row breaks every hash after it.
- **Who adds to the chain:** the background writer, one batch at a time. In one transaction it takes a PostgreSQL advisory lock, reads the last row's hash, works out the new rows' hashes, and inserts them. The lock is released when the transaction ends.
- **Why:** with two gateways running, batches still join one at a time, so there's one chain, not one per gateway. A batch, not a row, takes the lock, so the cost is one lock per batch of up to 500 rows.
- **Option considered:** one chain per gateway. Simpler, but there are several chains to check, and a gateway's chain can quietly stop.
- **"Started" rows stay out of the chain,** so writes never wait on the lock (see the previous section).
- **Going forward:** replicas copy the rows with their hashes, so nothing changes. Partitions (say, one a month) are still one table, one lock, one chain. Sharding breaks a single chain, because one lock across databases would make every write wait: each shard keeps its own chain, and the latest hash of each is saved in one place every so often, so all of them can still be checked.
- **Interview line:** "The writer takes an advisory lock, reads the last hash, and inserts its batch with each row hashing the one before, all in one transaction, so two gateways still produce one chain. If the database were sharded, I'd keep a chain per shard and periodically record each shard's latest hash."

### Audit log: what counts as a secret (13 Dec)
- **A value is stored as `[redacted]`** if its field name sounds secret (`password`, `token`, `secret`, `api_key`, `authorization` and similar, in any case or position, like `db_password`), or if the value itself looks like a key: our own `gw_...` keys, `Bearer ...`, or a private key block.
- **Why:** names catch most secrets cheaply; patterns catch one in an innocent-looking field, like a key pasted into a note.
- **Option considered:** store no arguments. Safest, but then the log can't show what an agent actually did.
- **Limit:** a secret with a harmless name and no known shape still gets through. Large values are also stored as size plus hash, so most of what an agent sends isn't kept at all.
- **Interview line:** "Arguments are redacted by field name and by known key patterns, so a token is blanked whether it's in a field called password or pasted into a note."

### Audit log: the defaults (13 Dec)
- **Every call gets a full row:** allowed (with its result), denied (with the real reason the agent never hears), rate limited, refused because the gateway can't check or record calls, or refused because its upstream is down. Requests with a bad API key are not audited: they're refused before any MCP work, and logging them would let anyone fill the table.
- **"Started" rows are in the same table,** with `decision = 'started'` and a `call_id` (a random UUID) that the call's full row repeats. One migration (`20261213000002_audit_started_rows.sql`) added the column and the checks: every full row has both hashes, no "started" row has either, and a "started" row always has a `call_id`.
- **Text over 1 KB** is stored as `<N bytes, sha256 ...>`, counted in bytes, not characters.
- **`admin verify-audit`** recomputes every hash, oldest first, and names the first row that doesn't match: "contents were changed" or "doesn't link to the row before it" (a row deleted or inserted). It also lists "started" rows with no full row: calls in flight when the gateway stopped, which may or may not have run.
- **Data PostgreSQL would refuse is made safe first** (the NUL character, NaN, Infinity), and tool names and reasons are cut at 200 characters. One bad row would otherwise make its whole batch fail on every retry, fill the queue, and shut the gateway (fail closed).
- **What the chain can't catch:** rows cut off the end (nothing comes after them to break), and a gateway that lies when it writes a row (its login can insert, so it could insert a false row with a correct hash). `verify-audit` prints the latest hash; keeping a copy elsewhere, say daily, catches the first. The second needs the audit written by something other than the gateway (the Kafka audit service in Later).
- **Interview line:** "Every call gets an audit row, even denials, with the real reason. A verify command recomputes the chain and names the first broken row, and it lists writes that started but never finished, so a crash shows up as 'this may have run' instead of silence."

### Found while testing the audit log: a cold Redis pool let a burst through (13 Dec)
- **Symptom:** the rate-limit concurrency test failed only when it ran after the new crash test (which kills and restarts the gateway): 25 calls on a limit of 10, and all 25 went through. It passed on its own.
- **Cause:** a restarted gateway has no open Redis connections, so 25 calls at once each open one. Measured inside the container: a new connection takes 5-25 ms on an idle Mac, an open one under 1 ms. On a busy machine some went past the 0.1-second limit, and the limiter failed open, as designed, but for the very burst it should have stopped.
- **Fix:** a fixed pool of 10 Redis connections, all opened when the gateway first reaches Redis, and again after an outage or a restart. A call that finds all 10 busy waits for one, within the same 0.1 seconds. No extra load in normal running: the pool is opened only when the state changes.
- **Why it matters beyond tests:** every deploy restarts the gateway, and the first burst after it would have skipped the limits.
- **Interview line:** "A test that killed the gateway exposed that a fresh process's first burst opened new Redis connections, slow enough to hit my 0.1-second fail-open timeout. I measured cold versus warm connections, then pre-opened a fixed pool on startup and after every Redis restart."

### Idempotency keys: what the gateway promises (14 Dec)
- **The limit, stated honestly:** after a timeout only the upstream knows whether the call ran, so no gateway can make every server run a call exactly once.
- **What works for every server, with no change to it:** the agent may send a key with a write. The gateway remembers the call by agent and key. A retry while the first is still running waits for it and gets the same answer. A retry after it finished gets the saved result, without being sent again. A retry after "may or may not have run" is refused ("check first"), never resent blindly. No key, no change.
- **Why:** duplicates caused by retries are blocked for every server without guessing; servers we write (notes) can still add full safety later by checking the key themselves.
- **Options considered:** the gateway retrying by itself for upstreams marked as supporting keys (safe, but only for servers that do the work); the agent retrying with its own key, checked only by the server (the Stripe way, but every server must support it).
- **Interview line:** "Exactly-once across a timeout is impossible without the server's help, so the gateway does what it can for every server: it deduplicates retries by key, returns the first result, and refuses to resend a call whose outcome is unknown."

### Idempotency keys: where results are kept (14 Dec)
- **PostgreSQL.** The key is claimed in the same transaction as the write's "started" row, which the call already waits for, and a primary key on agent plus key lets only one copy through, even across two gateways. Keys and saved results live in their own table, `idempotency_keys`.
- **Changed while building:** the plan was a column on the "started" row, but a key's row changes (running, then done) and is deleted after 24 hours, and audit rows never change. So the gateway's login may update and delete `idempotency_keys`, and still only add to the logs.
- **Why:** it survives restarts, and it adds no extra round trip to a write.
- **Option considered:** Redis. Faster, but ours keeps nothing after a restart, so a retry after one could be sent twice.
- **Interview line:** "The key rides on the 'started' row the write already waits for, and a unique index lets one copy through, so two gateways can't both send it."

### Idempotency keys: the defaults (14 Dec)
- **The key travels in the call's `_meta`**, MCP's standard place for extra information about a request, so tool arguments are untouched.
- **Results are kept for 24 hours**, as Stripe does.
- **Only calls to tools that aren't read-only use keys.** Reads are always safe to repeat.
- **The same key with different arguments is refused:** that's a mistake, not a retry.

### Upstream credentials: where tokens live (15 Dec)
- **The row names an environment variable; the token is in `upstream-secrets.env`.** The gateway reads it and sends it as a header.
- **Why:** the database never holds a token, so a dump or a leaked database login exposes none, and there's no encryption key to manage. The same idea as agentgateway (`$VAR` or a Kubernetes Secret) and Docker MCP Gateway (the OS keychain).
- **Options considered:** tokens encrypted in PostgreSQL, as IBM ContextForge does (no restart to change one, but an encryption key to guard and rotate, which ContextForge needs a stopped gateway and a script for); each user's own OAuth login to the upstream, as Zuplo and Pomerium offer (each agent acts as its own user, but many tokens to store and refresh: later, if needed).
- **Cost:** a new token needs a gateway restart.
- **Interview line:** "The database stores a pointer, not the secret. A leaked dump gives you the name UPSTREAM_GITHUB_TOKEN, not the token."

### Upstream credentials: the defaults (15 Dec)
- **`Authorization: Bearer <token>` by default;** `auth_header` sends it as is in another header, for servers that want `X-API-Key`.
- **Names must start with `UPSTREAM_`,** checked by the database and again by the gateway. Otherwise anyone who can edit the row could set `PGPASSWORD`, and the gateway would send its own password to that server. Headers the MCP connection needs (`Host`, `Mcp-Session-Id`) are refused too.
- **A separate file, read only by the gateway container,** so it never sees the other passwords in `.env`.
- **A missing token or a 401/403 marks only that upstream down,** with a reason naming which. The SDK reports a 401 only as "error response", so the gateway watches the HTTP status itself.
- **Nothing an agent sends is forwarded upstream.** ContextForge's CVE-2026-110279 came from forwarding an agent's header in place of the stored token.
- **Expiry:** each server says when its token is wrong (401), so there are no per-server timeout settings.

### Order: CI and the deploy before the rest of Phase 2b (15 Dec)
- **Resources, prompts, and questions mid-call move to after Phase 4.** Tool pages and credentials were must-haves (one a bug, and no real server like GitHub's works without a token); agents mostly use tools.
- **Why:** green tests on every push and a live URL with measured latency are what a reviewer checks first, and the plan never cuts CI.

### CI: the defaults (15 Dec)
- **Runs on every push to main and every pull request,** fast tests first, then the system tests; free and unlimited on a public repo, and it runs on GitHub's machines, so it never slows work on the Mac.
- **On main, after both pass, the gateway image is built for amd64 and arm64 and pushed to GitHub Container Registry,** tagged `latest` and with the commit, so a bad image is rolled back by deploying the previous commit's tag.
- **No stored secrets:** the system tests make random passwords; publishing uses the per-run `GITHUB_TOKEN`, which expires when the job ends.
- **Read-only by default;** only the publish job may write packages. `pull_request`, never `pull_request_target`, so a fork's pull request gets a read-only token and no secrets.
- **Every action pinned to a commit,** not a tag: a hijacked tag can't change what runs (the tj-actions attack of March 2025 worked by moving tags).
- **Interview line:** "CI holds no secrets: tests make their own passwords, the registry login is a token that dies with the job, and every action is pinned by commit."

### Gateway image: public on GitHub Container Registry (15 Dec)
- **Public,** so the server pulls it with no login to store.
- **Safe because:** the image holds only `pyproject.toml`, `uv.lock`, and `gateway/`; every password and token comes in through the environment when it runs. `.dockerignore` keeps `.env` and `upstream-secrets.env` out of the build, and CI builds from a fresh checkout that never has them.

### Server: the defaults (18 Dec)
- **One EC2 `t4g.small`** (ARM, 2 GB), Ubuntu 24.04, 20 GB disk, 2 GB swap so image builds can't run out of memory. The stack uses about 300 MB.
- **Only port 443 open; no SSH.** The terminal is AWS Session Manager, through a role that can do nothing else, so there's no port 22 to attack and no key file to lose.
- **Its own random passwords,** made on the server and never seen or copied.
- **Interview line:** "The only open port is 443. I get a shell through Session Manager, authenticated by my AWS login, so there's no SSH port to scan."

### HTTPS: the defaults (18 Dec)
- **Caddy in front,** with a free DuckDNS name and a Let's Encrypt certificate it renews by itself. In `compose.prod.yaml`, so the Mac setup doesn't change.
- **Port 80 closed:** Caddy proves the name over 443 (TLS-ALPN), so the firewall stays at one port.
- **Only `/mcp` is forwarded.** `/health` lists the upstreams, so outside it's a 404; it's checked from the server itself.
- **Caddy locked down like the rest:** read-only, no capabilities but binding 443, no admin API.
- **Options considered:** an AWS load balancer with a free AWS certificate (about $16 a month, too much for one server); Nginx with certbot (works, but renewal is a separate job to keep running).
- **Interview line:** "Caddy terminates TLS and renews its own certificate; only /mcp is routed, so the health page with internal names isn't public."
- **Found on the first deploy:** `git pull` under `umask 077` (set to make `.env` private) wrote the `Caddyfile` owner-only, and Caddy, with every capability dropped, couldn't read it. The lockdown worked as designed; the file was made world-readable, since it holds no secrets.

### Monitoring: what is measured (20 Dec)
- **Counted as they happen:** every tool call by upstream, tool, and outcome; call latency as a histogram (p50, p95, p99); 401s.
- **Read when Prometheus asks:** each upstream, PostgreSQL, and Redis up or down; audit rows waiting; settings age. Read from the same state as `/health`, so the two never disagree.
- **Counted in one place:** a `finally` around the call handler, from the same decision the audit row records, so every call is counted once however it ends.
- **Bounded labels:** a made-up tool name is counted as `unknown`, and there's no agent label, so no caller can grow Prometheus's memory with new label values. Per-agent detail is in the audit log.
- **Interview line:** "Metrics are counted from the same decision as the audit row, and every label value is one the gateway controls, so a caller can't blow up cardinality."

### Monitoring: Prometheus and Grafana (20 Dec)
- **Prometheus reads `/metrics` every 5 seconds;** Grafana draws a dashboard kept as JSON in the repo, with its data source, so a fresh start needs no clicking.
- **Opt-in file, `compose.monitoring.yaml`:** the everyday stack stays light. Prometheus keeps 7 days (256 MB cap, about 80 MB used); Grafana 512 MB (about 400 MB used with someone logged in).
- **`/metrics` needs no key but is never public:** Caddy forwards only `/mcp`, and on the Mac the port is on 127.0.0.1.
- **On the server, Grafana is at `/grafana/` behind two locks:** a Caddy password, then Grafana's own login; no sign-up, no anonymous access. Caddy removes its own password header before Grafana, which also has header logins off.
- **Found while building:** a bcrypt hash starts with `$2a$`, which Compose reads as variables in `.env`; Caddy also accepts the hash base64-encoded, which has no `$`.
- **Found on first real use:** with a browser logged in, Grafana at a 192 MB cap sat at 400–680% CPU and pages timed out. Raising the cap to 512 MB brought it to 2% CPU and 0.05 s pages. The idle test had measured only 110 MB.
- **Option considered:** keeping Grafana fully private behind a Session Manager tunnel (more secure, but needs AWS keys and tools on the Mac, and no phone access).
- **Interview line:** "Grafana is the only public page besides /mcp, and it has two independent locks."

### Dependency updates: Dependabot (22 Dec)
- **Weekly pull requests,** each tested by CI. Minor and patch updates come bundled, one pull request per package type; major versions come one at a time.
- **PostgreSQL and Node majors are skipped.** Its first run proposed PostgreSQL 18 to 19, and CI passed, but only because CI starts with an empty database: version 19 can't open the server's version-18 data without a dump and restore, so merging it would have taken the live gateway down. Node stays on the long-term-support line (24, not 25).
- **Interview line:** "A green CI isn't proof an upgrade is safe: my tests start from an empty database, so they can't catch a data-format change. That's why some upgrades stay manual."

### Load test: where and what (21 Dec)
- **k6 runs on the server, inside its Docker network,** as a throwaway container. Over the internet, 30-80 ms of travel would hide a few milliseconds of gateway; on the 8 GB Mac, k6 and the stack would fight for the CPU (a trial there showed load averages over 100, from macOS's own background work).
- **Same call both ways:** `search_notes` straight to the notes server, then through the gateway, at 10, 50 and 100 calls a second, a minute each. Short steps, because a t4g server only bursts to full CPU for a while.
- **Agent `loadtest` has limits far above the test's rate,** so the limiter doesn't decide the timing; **agent `limittest` (60 a minute) is flooded at 10 times that** to check the limiter lets through what it should.
- **Scripts in `loadtest/`, k6 pinned to 2.4.0;** results go in the README.
- **Found in the trial:** inside Docker the gateway is addressed as `gateway:8000`, which wasn't on its Host allow-list, so every call got 421. `INTERNAL_HOST` (set in compose.yaml) adds that one name. It is safe because the name only resolves inside the Docker network; a DNS-rebinding page always arrives under the attacker's own domain.
- **Option considered:** having k6 send `Host: localhost` (no gateway change, but the test would fake a header).
- **Results (22 Dec):** the gateway adds about 6.5 ms at p50 (8.7 against 2.2 ms), flat from 10 to 100 calls a second, 0 failures in about 18,000 calls. At 100 a second p95 rose to 68 ms, but direct calls also had a 1.2 s worst case, so the 2-CPU server shared with k6 is the limit there. The limiter let 119 of 601 through against 60 a minute: 60 in the bucket plus 59 seconds of refill, exactly as designed.
- **Interview line:** "The gateway costs about 6.5 ms per call: key check, permission, a Redis round trip for the limit, the audit row, and a second HTTP hop. Under a 10x flood the limiter was exact to the token."

---

## 14. Still to decide

Each will be added here once decided.

- Resources and prompts: how they're named and permitted (after Phase 4).
- Deploy credentials: how CI or a person reaches EC2 (Phase 4).

