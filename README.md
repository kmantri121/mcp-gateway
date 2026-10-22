# mcp-gateway

A gateway that sits between AI agents and the MCP servers they use, so every tool call is authenticated, permission-checked, rate-limited, and logged. See [PLAN.md](PLAN.md) for the full plan and [DECISIONS.md](DECISIONS.md) for every design decision and why it was made.

## Status

Week 1 is in progress. The gateway routes agents' calls to both upstream MCP servers. Authentication, permissions, rate limits, and auditing come in week 2.

| Component | State |
| --- | --- |
| Gateway (`gateway/`) | Running in Docker: one merged tool list, routing by prefix, reconnects to upstreams |
| Notes MCP server (`servers/notes`) | Running in Docker, notes saved to a volume, reachable only through the gateway |
| Filesystem MCP server (`servers/filesystem`) | Running in Docker behind Supergateway, limited to an `exports` volume, reachable only through the gateway |
| PostgreSQL schema | Not started |

## Requirements

- Docker with Compose (developed on OrbStack)
- [uv](https://docs.astral.sh/uv/) for local Python work (Python 3.12, MCP Python SDK pinned to `mcp==2.3.0`)

## Run it

```bash
docker compose up -d --build
```

Agents connect to the gateway at `http://localhost:8000/mcp` (Streamable HTTP), bound to the Mac's loopback only. It's the only way in: the upstream servers have no published ports.

`GET http://localhost:8000/health` shows whether each upstream is connected, for example `{"status": "ok", "upstreams": {"notes": "up", "fs": "up"}}`.

- `docker compose down` stops everything and keeps saved notes and exported files.
- `docker compose down -v` also deletes them (the `notes-data` and `exports` volumes).

### Test with MCP Inspector

```bash
npx @modelcontextprotocol/inspector
```

Open the link it prints, set **Transport Type** to **Streamable HTTP** (not STDIO, which starts a separate local server), set the URL to `http://localhost:8000/mcp`, then **Connect** and open **Tools**.

Without the browser:

```bash
npx @modelcontextprotocol/inspector --cli http://localhost:8000/mcp --transport http --method tools/list
```

## Gateway

- **One tool list.** Every upstream tool appears with its upstream's name as a prefix: `notes__search_notes`, `fs__write_file`. A double underscore, because model APIs allow only `a-z A-Z 0-9 _ -` in tool names. Descriptions, schemas, and hint labels pass through unchanged.
- **Routing.** A call goes to the upstream named by its prefix, and only for tools that upstream listed. Anything else is refused as an unknown tool.
- **Upstreams** are listed in `gateway/upstreams.toml`. The table name becomes the prefix.
- **One long-lived connection per upstream,** shared by every agent call, each in its own background task so one failing connection can't affect the rest.
- **When an upstream is down** the gateway still starts, hides that upstream's tools, fails its calls at once with a clear message, and reconnects in the background (1 s, 2 s, 4 s ... up to 30 s apart).
- **Retries.** A call is retried once, after reconnecting, only when the upstream said it never ran it (an expired session). After a timeout or a dropped connection it's reported as "may or may not have run", and not retried.
- **Timeouts.** Each forwarded call gets 30 seconds.
- **Roots** are never offered to upstreams, so no agent can change which folders the Filesystem server may use.
- **No authentication yet** (week 2); the gateway is reachable only from this Mac.

## Notes MCP server

A small upstream written for this project.

| Tool | Input | Returns | Kind |
| --- | --- | --- | --- |
| `search_notes` | `query`: 1 to 200 characters; `limit`: 1 to 50, default 10 | Notes containing the query, case-insensitive, newest first | Read |
| `add_note` | `text`: 1 to 2000 characters, not blank | The saved note: `id`, `text`, `created_at` | Write |
| `delete_note` | `note_id`: 1 or more | The deleted note | Destructive |

- Each tool carries MCP hint labels (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`). The gateway will use them as defaults, not as the final word.
- Notes are saved to `/data/notes.json` on the `notes-data` volume after every change. The file is written to a temp file and renamed into place, so a crash never leaves it half-written. A corrupt file stops the server at startup instead of being overwritten.
- Ids only go up, so an id is never reused after a delete or a restart.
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

## Container hardening

All three containers run as a non-root user, with a read-only filesystem (only their data volume and an in-memory `/tmp` are writable), no Linux capabilities, `no-new-privileges`, and a 256 MB memory cap.

## Layout

```
compose.yaml                         Services for local development
gateway/server.py                    The gateway's MCP endpoint: merged tool list, routing, /health
gateway/upstreams.py                 Connections to upstreams: reconnects, retries, timeouts
gateway/config.py                    Reads gateway/upstreams.toml
gateway/upstreams.toml               The upstream servers and their prefixes
gateway/Dockerfile                   Two-stage image, like the notes server's
servers/notes/server.py              Notes MCP server
servers/notes/Dockerfile             Two-stage image: uv installs the locked deps, slim runtime runs them
servers/filesystem/package.json      Pinned Filesystem server and Supergateway
servers/filesystem/package-lock.json Every Node dependency, locked
servers/filesystem/Dockerfile        Node image that runs Supergateway in front of the Filesystem server
pyproject.toml, uv.lock              One locked set of Python dependencies for the whole repo
PLAN.md                              The 4-week plan and progress
DECISIONS.md                         Every design decision, its trade-offs, and interview notes
```

## License

MIT, see [LICENSE](LICENSE).
