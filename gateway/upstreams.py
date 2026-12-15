"""Connections from the gateway to its upstream MCP servers.

Each upstream gets one long-lived Client, owned by its own background task. Every 10 seconds
that task asks the upstream for its tool list, so a dead upstream is noticed before an agent
trips over it, and a tool that was added, removed, or relabelled is picked up. If the
connection dies, only its task fails: the upstream is marked down and reconnects with growing
gaps, while calls to it fail fast with a clear error.

The list of upstreams comes from the database and can change while the gateway runs:
apply() starts new upstreams and stops removed or disabled ones, without a restart.
"""

import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

import anyio
import anyio.abc
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, INVALID_PARAMS, CallToolResult, Tool

log = logging.getLogger("gateway.upstreams")

SEPARATOR = "__"
# The stricter of the model APIs' rules (OpenAI: 64 characters; Claude allows 128).
_VALID_TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
CALL_TIMEOUT_SECONDS = 30
HEALTH_CHECK_SECONDS = 10
CHECK_TIMEOUT_SECONDS = 5
RECONNECT_WAIT_SECONDS = 5
BACKOFF_MAX_SECONDS = 30
# A server whose cursors never end would keep the gateway paging forever.
MAX_TOOL_PAGES = 100


async def list_all_tools(client: Client, cache_mode: str = "use") -> list[Tool]:
    """Every tool the server has. tools/list is paged: a server with many tools sends the
    first page plus a cursor, and the rest only when asked for with that cursor."""
    tools: list[Tool] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(MAX_TOOL_PAGES):
        page = await client.list_tools(cursor=cursor, cache_mode=cache_mode)
        tools.extend(page.tools)
        cursor = page.next_cursor
        if cursor is None:
            return tools
        if cursor in seen:
            raise RuntimeError(f"tools/list sent cursor {cursor!r} twice")
        seen.add(cursor)
    raise RuntimeError(f"tools/list still had more pages after {MAX_TOOL_PAGES}")


@dataclass(frozen=True)
class UpstreamConfig:
    # The name is also the tool prefix (notes__search_notes). The database's check
    # constraint keeps it to lowercase letters, digits, and single underscores.
    name: str
    url: str


# Called with (upstream name, "up" or "down", reason) when an upstream changes state.
OnChange = Callable[[str, str, str | None], None]
# Called with (upstream name, the upstream's own Tool): may this caller use it?
Allowed = Callable[[str, Tool], bool]
# Runs after the permission check, right before a call is sent, with the upstream's name and
# its own Tool. A result means "don't send it, answer with this instead" (the rate limit and the
# audit's "started" row, in gateway/server.py).
BeforeSend = Callable[[str, Tool], Awaitable[CallToolResult | None]]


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
    def __init__(self, config: UpstreamConfig, on_change: OnChange | None = None):
        self.name = config.name
        self.url = config.url
        self.client: Client | None = None
        self.tools: dict[str, Tool] = {}
        self._ready = anyio.Event()  # set while a connection is open
        self._lost = anyio.Event()  # set to make run() drop the current connection
        self._on_change = on_change
        self._reported: str | None = None
        self._scope: anyio.CancelScope | None = None  # cancelled by stop()
        self._stopped = False

    async def run(self) -> None:
        """Keep a connection open until stop() is called."""
        if self._stopped:  # stopped before this task got to run
            return
        with anyio.CancelScope() as self._scope:
            delay = 0.0
            while True:
                reason = "connection closed"
                try:
                    # No list_roots_callback: the client never offers Roots, so no agent can
                    # change which folders an upstream may use.
                    async with Client(self.url) as client:
                        tools = await list_all_tools(client)
                        self.tools = {tool.name: tool for tool in tools}
                        self._lost = anyio.Event()
                        self.client = client
                        self._ready.set()
                        log.info("upstream %s: connected, %d tools", self.name, len(tools))
                        self._report("up", None)
                        delay = 0.0
                        await self._watch(client)
                except Exception as exc:  # includes the ExceptionGroup a dying connection raises
                    reason = _describe(exc)
                    log.warning("upstream %s: down (%s)", self.name, reason)
                self._mark_down()
                self._report("down", reason)
                await anyio.sleep(delay)
                delay = min(max(delay * 2, 1.0), BACKOFF_MAX_SECONDS)

    def stop(self) -> None:
        """Close the connection for good: the upstream was removed or disabled."""
        self._stopped = True
        if self._scope:
            self._scope.cancel()
        self._mark_down()

    def _report(self, state: str, reason: str | None) -> None:
        # Only changes, so a server that stays down while reconnecting is reported once.
        if state != self._reported:
            self._reported = state
            if self._on_change:
                self._on_change(self.name, state, reason)

    async def _watch(self, client: Client) -> None:
        """Return when this connection should be replaced: a call dropped it, or a health check failed.

        The check is tools/list, not ping: the 2026-07-28 protocol removed ping, and our
        upstreams speak different versions (notes 2026-07-28, filesystem 2025-11-25).
        tools/list works on every version, and its answer keeps self.tools current, which
        matters because permissions depend on each tool's read-only label.
        """
        while True:
            with anyio.move_on_after(HEALTH_CHECK_SECONDS):
                await self._lost.wait()
                return
            try:
                with anyio.fail_after(CHECK_TIMEOUT_SECONDS):
                    # bypass: the SDK may cache tool lists, and a cached answer proves nothing.
                    tools = await list_all_tools(client, cache_mode="bypass")
            except Exception as exc:
                log.warning("upstream %s: health check failed (%s)", self.name, _describe(exc))
                return
            if self.client is client:  # still the current connection
                latest = {tool.name: tool for tool in tools}
                if latest != self.tools:
                    log.info("upstream %s: tool list changed, now %d tools", self.name, len(latest))
                    self.tools = latest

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
    def __init__(self, configs: Iterable[UpstreamConfig] = (), on_change: OnChange | None = None):
        self._on_change = on_change
        self._by_name = {config.name: Upstream(config, on_change) for config in configs}
        self._tg: anyio.abc.TaskGroup | None = None

    async def run(self, *, task_status: anyio.abc.TaskStatus = anyio.TASK_STATUS_IGNORED) -> None:
        async with anyio.create_task_group() as tg:
            self._tg = tg
            for upstream in self._by_name.values():
                tg.start_soon(upstream.run)
            task_status.started()
            await anyio.sleep_forever()  # keeps the group open even with no upstreams

    def apply(self, configs: Iterable[UpstreamConfig]) -> None:
        """Match the running upstreams to the list from the database.

        New names are started, missing ones (removed or disabled) are stopped, and one
        whose URL changed is restarted. Unchanged upstreams keep their connection.
        """
        wanted = {config.name: config for config in configs}
        for name, upstream in list(self._by_name.items()):
            if name not in wanted or wanted[name].url != upstream.url:
                upstream.stop()
                del self._by_name[name]
                log.info("upstream %s: removed", name)
        for name, config in wanted.items():
            if name not in self._by_name:
                upstream = self._by_name[name] = Upstream(config, self._on_change)
                if self._tg:
                    self._tg.start_soon(upstream.run)
                log.info("upstream %s: added (%s)", name, config.url)

    def status(self) -> dict[str, str]:
        return {name: "up" if u.client else "down" for name, u in self._by_name.items()}

    def list_tools(self, allowed: Allowed | None = None) -> list[Tool]:
        """Every tool from every connected upstream that `allowed` lets through, renamed with
        its upstream's prefix.

        Only the name changes; description, schemas, and hint labels pass through as the
        upstream wrote them. A down upstream contributes nothing.
        """
        merged = []
        for upstream in self._by_name.values():
            for tool in list(upstream.tools.values()):
                if allowed is not None and not allowed(upstream.name, tool):
                    continue
                name = f"{upstream.name}{SEPARATOR}{tool.name}"
                if not _VALID_TOOL_NAME.fullmatch(name):
                    log.warning("upstream %s: skipping tool %r, name not valid for model APIs", upstream.name, name)
                    continue
                merged.append(tool.model_copy(update={"name": name}))
        return merged

    async def call_tool(self, name: str, arguments: dict, allowed: Allowed | None = None,
                        before_send: BeforeSend | None = None) -> CallToolResult:
        upstream_name, _, tool_name = name.partition(SEPARATOR)
        upstream = self._by_name.get(upstream_name)
        if upstream is None or not tool_name:
            raise MCPError(code=INVALID_PARAMS, message=f"Unknown tool: {name}")
        if upstream.client is not None:
            # Only forward tools the upstream actually listed. A denied tool gets the same
            # answer, so an agent can't find out what exists by trying names.
            # (A down upstream has no tool list to check against; its call is never sent.)
            tool = upstream.tools.get(tool_name)
            if tool is None or (allowed is not None and not allowed(upstream.name, tool)):
                raise MCPError(code=INVALID_PARAMS, message=f"Unknown tool: {name}")
            if before_send is not None and (answer := await before_send(upstream.name, tool)):
                return answer
        # UpstreamUnavailable and OutcomeUnknown go up to gateway/server.py, which records which
        # one it was and turns it into a tool error for the agent.
        return await upstream.call_tool(tool_name, arguments)
