# mcp-gateway

A gateway that sits between AI agents and the MCP servers they use, so every tool call is authenticated, permission-checked, rate-limited, and logged. See [PLAN.md](PLAN.md) for the full plan and [DECISIONS.md](DECISIONS.md) for every design decision and why it was made.

## Status

Week 1 is in progress. Both upstream MCP servers run in Docker. The gateway itself is not built yet.

| Component | State |
| --- | --- |
| Notes MCP server (`servers/notes`) | Running in Docker, notes saved to a volume |
| Filesystem MCP server (`servers/filesystem`) | Running in Docker behind Supergateway, limited to an `exports` volume |
| Gateway | Not started |
| PostgreSQL schema | Not started |

## Requirements

- Docker with Compose (developed on OrbStack)
- [uv](https://docs.astral.sh/uv/) for local Python work (Python 3.12, MCP Python SDK pinned to `mcp==2.3.0`)

## Run it

```bash
docker compose up -d --build
```

| Server | URL (Streamable HTTP) |
| --- | --- |
| Notes | `http://localhost:8001/mcp` |
| Filesystem | `http://localhost:8002/mcp` |

Both ports are bound to the Mac's loopback only, and will be closed once the gateway is the only way in.

- `docker compose down` stops everything and keeps saved notes and exported files.
- `docker compose down -v` also deletes them (the `notes-data` and `exports` volumes).

### Test with MCP Inspector

```bash
npx @modelcontextprotocol/inspector
```

Open the link it prints, set **Transport Type** to **Streamable HTTP**, enter one of the URLs above, then **Connect** and open **Tools**.

Without the browser:

```bash
npx @modelcontextprotocol/inspector --cli http://localhost:8001/mcp --transport http --method tools/list
```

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
- Requests whose `Host` or `Origin` header is not local are rejected with HTTP 421 (DNS-rebinding protection).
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

Both upstream containers run as a non-root user, with a read-only filesystem (only their data volume and an in-memory `/tmp` are writable), no Linux capabilities, `no-new-privileges`, and a 256 MB memory cap.

## Layout

```
compose.yaml                         Services for local development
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
