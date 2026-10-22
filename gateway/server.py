"""MCP gateway: one MCP endpoint for agents, in front of several upstream MCP servers.

Agents see one merged tool list (notes__search_notes, fs__write_file, ...) and every call
is routed to the upstream named by its prefix. Built on the SDK's low-level Server, because
the tools aren't Python functions here: they're only known at runtime, from the upstreams.
"""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from gateway import config
from gateway.upstreams import Upstreams

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

upstreams = Upstreams(config.load(Path(os.environ.get("GATEWAY_CONFIG", "gateway/upstreams.toml"))))


@asynccontextmanager
async def lifespan(_: Server) -> AsyncIterator[None]:
    # Entered once when the gateway starts (not once per agent), so each upstream gets
    # exactly one long-lived connection, shared by every agent.
    async with anyio.create_task_group() as tg:
        tg.start_soon(upstreams.run)
        yield
        tg.cancel_scope.cancel()


async def list_tools(ctx, params: PaginatedRequestParams | None) -> ListToolsResult:
    return ListToolsResult(tools=upstreams.list_tools())


async def call_tool(ctx, params: CallToolRequestParams) -> CallToolResult:
    return await upstreams.call_tool(params.name, params.arguments or {})


async def health(request: Request) -> JSONResponse:
    # The gateway itself is healthy even when an upstream is down; it keeps serving the others.
    return JSONResponse({"status": "ok", "upstreams": upstreams.status()})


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
    uvicorn.run(app, host=host, port=8000, log_level="info")
