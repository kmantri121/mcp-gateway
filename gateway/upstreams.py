"""Connections from the gateway to its upstream MCP servers.

Each upstream gets one long-lived Client, owned by its own background task. That task
pings the upstream every 10 seconds, so a dead upstream is noticed before an agent trips
over it. If the connection dies, only its task fails: the upstream is marked down and
reconnects with growing gaps, while calls to it fail fast with a clear error.
"""

import logging
import re

import anyio
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, INVALID_PARAMS, CallToolResult, TextContent, Tool

from gateway.config import UpstreamConfig

log = logging.getLogger("gateway.upstreams")

SEPARATOR = "__"
# The stricter of the model APIs' rules (OpenAI: 64 characters; Claude allows 128).
_VALID_TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
CALL_TIMEOUT_SECONDS = 30
HEALTH_CHECK_SECONDS = 10
PING_TIMEOUT_SECONDS = 5
RECONNECT_WAIT_SECONDS = 5
BACKOFF_MAX_SECONDS = 30


class UpstreamUnavailable(Exception):
    """The upstream is down, and the call was not sent."""


class OutcomeUnknown(Exception):
    """The call was sent but no answer came back, so it may or may not have run."""


def _session_expired(exc: MCPError) -> bool:
    # A server that has forgotten our session rejects the request without running it, so
    # it's safe to reconnect and retry. Supergateway reports this as -32001 "Session not
    # found", but -32001 also means REQUEST_TIMEOUT in this SDK, so the code alone isn't
    # enough. Our own timer handles timeouts (below), and the message must name the session.
    return exc.error.code in (-32001, -32600) and "session" in exc.error.message.lower()


def _describe(exc: BaseException) -> str:
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"


class Upstream:
    def __init__(self, config: UpstreamConfig):
        self.name = config.name
        self.url = config.url
        self.client: Client | None = None
        self.tools: dict[str, Tool] = {}
        self._ready = anyio.Event()  # set while a connection is open
        self._lost = anyio.Event()  # set to make run() drop the current connection

    async def run(self) -> None:
        """Keep a connection open for the life of the gateway."""
        delay = 0.0
        while True:
            try:
                # No list_roots_callback: the client never offers Roots, so no agent can
                # change which folders an upstream may use.
                async with Client(self.url) as client:
                    tools = (await client.list_tools()).tools
                    self.tools = {tool.name: tool for tool in tools}
                    self._lost = anyio.Event()
                    self.client = client
                    self._ready.set()
                    log.info("upstream %s: connected, %d tools", self.name, len(tools))
                    delay = 0.0
                    await self._watch(client)
            except Exception as exc:  # includes the ExceptionGroup a dying connection raises
                log.warning("upstream %s: down (%s)", self.name, _describe(exc))
            self._mark_down()
            await anyio.sleep(delay)
            delay = min(max(delay * 2, 1.0), BACKOFF_MAX_SECONDS)

    async def _watch(self, client: Client) -> None:
        """Return when this connection should be replaced: a call dropped it, or a ping failed."""
        while True:
            with anyio.move_on_after(HEALTH_CHECK_SECONDS):
                await self._lost.wait()
                return
            try:
                with anyio.fail_after(PING_TIMEOUT_SECONDS):
                    await client.send_ping()
            except Exception as exc:
                log.warning("upstream %s: ping failed (%s)", self.name, _describe(exc))
                return

    def _mark_down(self) -> None:
        if self._ready.is_set():
            self._ready = anyio.Event()
        self.client = None
        self.tools = {}

    def _replace(self, client: Client) -> None:
        # Drop this connection, unless run() has already moved on to a newer one.
        if self.client is client:
            self._mark_down()
            self._lost.set()

    async def _wait_until_up(self) -> bool:
        with anyio.move_on_after(RECONNECT_WAIT_SECONDS):
            await self._ready.wait()
            return True
        return False

    async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
        for attempt in (1, 2):
            client = self.client
            if client is None:
                raise UpstreamUnavailable(f"Upstream '{self.name}' is unavailable. The call was not sent.")
            try:
                # Our own timer, so a timeout can never be mistaken for "session expired".
                with anyio.fail_after(CALL_TIMEOUT_SECONDS):
                    return await client.call_tool(name, arguments)
            except TimeoutError as exc:
                raise OutcomeUnknown(
                    f"Upstream '{self.name}' did not answer within {CALL_TIMEOUT_SECONDS}s. "
                    "The call may or may not have run."
                ) from exc
            except MCPError as exc:
                if _session_expired(exc):
                    # Rejected without running: reconnect and retry once.
                    self._replace(client)
                    if attempt == 1 and await self._wait_until_up():
                        continue
                    raise UpstreamUnavailable(f"Upstream '{self.name}' is unavailable. The call did not run.") from exc
                if exc.error.code == CONNECTION_CLOSED:
                    self._replace(client)
                    raise OutcomeUnknown(
                        f"Lost the connection to upstream '{self.name}'. The call may or may not have run."
                    ) from exc
                raise  # an ordinary error answer from the upstream: pass it on unchanged
            except Exception as exc:  # the connection broke mid-call
                self._replace(client)
                raise OutcomeUnknown(
                    f"Lost the connection to upstream '{self.name}'. The call may or may not have run."
                ) from exc
        raise AssertionError("unreachable")


class Upstreams:
    def __init__(self, configs: list[UpstreamConfig]):
        self._by_name = {config.name: Upstream(config) for config in configs}

    async def run(self) -> None:
        async with anyio.create_task_group() as tg:
            for upstream in self._by_name.values():
                tg.start_soon(upstream.run)

    def status(self) -> dict[str, str]:
        return {name: "up" if u.client else "down" for name, u in self._by_name.items()}

    def list_tools(self) -> list[Tool]:
        """Every tool from every connected upstream, renamed with its upstream's prefix.

        Only the name changes; description, schemas, and hint labels pass through as the
        upstream wrote them. A down upstream contributes nothing.
        """
        merged = []
        for upstream in self._by_name.values():
            for tool in list(upstream.tools.values()):
                name = f"{upstream.name}{SEPARATOR}{tool.name}"
                if not _VALID_TOOL_NAME.fullmatch(name):
                    log.warning("upstream %s: skipping tool %r, name not valid for model APIs", upstream.name, name)
                    continue
                merged.append(tool.model_copy(update={"name": name}))
        return merged

    async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
        upstream_name, _, tool_name = name.partition(SEPARATOR)
        upstream = self._by_name.get(upstream_name)
        if upstream is None or not tool_name:
            raise MCPError(code=INVALID_PARAMS, message=f"Unknown tool: {name}")
        if upstream.client is not None and tool_name not in upstream.tools:
            # Only forward tools the upstream actually listed.
            raise MCPError(code=INVALID_PARAMS, message=f"Unknown tool: {name}")
        try:
            return await upstream.call_tool(tool_name, arguments)
        except (UpstreamUnavailable, OutcomeUnknown) as exc:
            # A tool error, not a protocol error, so the agent's model reads the reason.
            return CallToolResult(is_error=True, content=[TextContent(type="text", text=str(exc))])
