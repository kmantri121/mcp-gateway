"""MCP gateway: one MCP endpoint for agents, in front of several upstream MCP servers.

Agents see one merged tool list (notes__search_notes, fs__write_file, ...) and every call
is routed to the upstream named by its prefix. Built on the SDK's low-level Server, because
the tools aren't Python functions here: they're only known at runtime, from the upstreams.

The list of upstreams comes from PostgreSQL (see gateway/db.py). At startup the gateway waits
for the database; after that it rides out short outages on its in-memory copy.

Each agent sees and can call only the tools its permissions allow (gateway/permissions.py),
and each call it's allowed is then checked against its rate limits (gateway/ratelimits.py).
"""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams, TextContent, Tool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from gateway.auth import ApiKey, RequireApiKey
from gateway.db import Database
from gateway.ratelimits import Buckets
from gateway.upstreams import SEPARATOR, Upstreams

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("gateway")

# Part of the shutdown budget inside Docker's 10 seconds; the flush gets 5 (gateway/db.py).
CONNECTIONS_GRACE_SECONDS = 3

db = Database()
upstreams = Upstreams(on_change=db.on_upstream_change)
buckets = Buckets(on_change=db.on_redis_change)


@asynccontextmanager
async def lifespan(_: Server) -> AsyncIterator[None]:
    # Entered once when the gateway starts (not once per agent), so each upstream gets
    # exactly one long-lived connection, shared by every agent.
    # On shutdown the task group closes first (upstreams, refresh), then db.writing()
    # flushes the log queue, then the pool closes.
    async with db.writing(), anyio.create_task_group() as tg:
        await db.start()  # no copy of the settings yet, so wait for the database
        upstreams.apply(db.upstreams)
        await tg.start(upstreams.run)
        tg.start_soon(db.refresh_forever, upstreams.apply)
        tg.start_soon(buckets.check_forever)
        yield
        tg.cancel_scope.cancel()
    await buckets.close()
    await db.close()


def _caller(ctx) -> ApiKey | None:
    # Set by RequireApiKey before the request reached the MCP app.
    return ctx.request.state.api_key if ctx and ctx.request else None


def _who(caller: ApiKey | None) -> str:
    return f"{caller.agent} ({caller.label})" if caller else "unknown"


def _may_list(caller: ApiKey | None):
    def allowed(upstream: str, tool: Tool) -> bool:
        return caller is not None and db.permissions.decide(caller.agent_id, upstream, tool).allowed
    return allowed


def _may_call(caller: ApiKey | None):
    def allowed(upstream: str, tool: Tool) -> bool:
        if caller is None:  # can't happen behind RequireApiKey; refuse if it ever does
            return False
        decision = db.permissions.decide(caller.agent_id, upstream, tool)
        if not decision.allowed:
            # The real reason stays here; the agent only hears "Unknown tool".
            log.warning("refused %s%s%s for %s: %s", upstream, SEPARATOR, tool.name, _who(caller), decision.reason)
        return decision.allowed
    return allowed


def _limit(caller: ApiKey):
    async def before_send(upstream: str, tool: str) -> CallToolResult | None:
        agent = caller.agent_id
        refusal = await buckets.take(agent, upstream, tool,
                                     db.limits.overall(agent), db.limits.per_tool(agent, upstream, tool))
        if refusal is None:
            return None
        name, wait = f"{upstream}{SEPARATOR}{tool}", refusal.retry_after_seconds
        log.warning("rate-limited %s for %s: %s limit, retry in %ds", name, _who(caller), refusal.limit, wait)
        # A tool error, not a protocol error, so the agent's model reads it and can wait.
        too_many = f"calls to {name}" if refusal.limit == "tool" else "calls in total"
        return CallToolResult(
            is_error=True,
            content=[TextContent(type="text", text=f"Rate limited: too many {too_many}. "
                                                   f"Try again in {wait} second{'' if wait == 1 else 's'}.")],
            structured_content={"error": "rate_limited", "limit": refusal.limit, "retry_after_seconds": wait},
        )
    return before_send


async def list_tools(ctx, params: PaginatedRequestParams | None) -> ListToolsResult:
    return ListToolsResult(tools=upstreams.list_tools(_may_list(_caller(ctx))))


async def call_tool(ctx, params: CallToolRequestParams) -> CallToolResult:
    # Fail closed: a call the gateway can't check or record is refused, never sent.
    if reason := db.refuse_reason():
        return CallToolResult(is_error=True, content=[TextContent(
            type="text", text=f"The gateway can't verify access right now ({reason}). "
                              "The call was not sent. Try again shortly.",
        )])
    caller = _caller(ctx)
    log.info("call %s by %s", params.name, _who(caller))
    return await upstreams.call_tool(params.name, params.arguments or {}, _may_call(caller),
                                     _limit(caller) if caller else None)


async def health(request: Request) -> JSONResponse:
    # The gateway itself is healthy even when an upstream is down; it keeps serving the others.
    return JSONResponse({"status": "ok", "upstreams": upstreams.status(), "database": db.status(),
                         "redis": buckets.status()})


server = Server(
    "mcp-gateway",
    version="0.1.0",
    instructions="Tools from several MCP servers. Each tool name starts with its server's name, e.g. notes__search_notes.",
    lifespan=lifespan,
    on_list_tools=list_tools,
    on_call_tool=call_tool,
)


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    app = server.streamable_http_app(
        host=host,
        # Same reason as the notes server: binding to 0.0.0.0 turns off the SDK's automatic
        # DNS-rebinding protection, so turn it back on for local callers.
        transport_security=TransportSecuritySettings(
            allowed_hosts=["localhost:*", "127.0.0.1:*"],
            allowed_origins=["http://localhost:*", "http://127.0.0.1:*"],
        ),
        custom_starlette_routes=[Route("/health", health, methods=["GET"])],
    )
    # Every request except /health must carry a valid API key.
    # On shutdown, wait at most 3 seconds for agent requests still in progress. With no limit, one
    # call still in progress (say, to a frozen upstream) would use up Docker's 10 seconds and the
    # log queue would never be flushed. Idle connections are closed at once and don't count.
    uvicorn.run(RequireApiKey(app, db), host=host, port=8000, log_level="info",
                timeout_graceful_shutdown=CONNECTIONS_GRACE_SECONDS)
