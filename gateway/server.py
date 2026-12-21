"""MCP gateway: one MCP endpoint for agents, in front of several upstream MCP servers.

Agents see one merged tool list (notes__search_notes, fs__write_file, ...) and every call
is routed to the upstream named by its prefix. Built on the SDK's low-level Server, because
the tools aren't Python functions here: they're only known at runtime, from the upstreams.

The list of upstreams comes from PostgreSQL (see gateway/db.py). At startup the gateway waits
for the database; after that it rides out short outages on its in-memory copy.

Each agent sees and can call only the tools its permissions allow (gateway/permissions.py),
and each call it's allowed is then checked against its rate limits (gateway/ratelimits.py).
Every call gets an audit row (gateway/audit.py), and a call to a tool that isn't read-only
is only sent once its "started" row is saved. Such a call may carry an idempotency key, so a
retry is never sent twice (gateway/idempotency.py).
"""

import json
import logging
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams, TextContent, Tool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from gateway import idempotency
from gateway.audit import AuditRow, redact
from gateway.auth import ApiKey, RequireApiKey
from gateway import metrics
from gateway.db import Database
from gateway.idempotency import BadKey, Claim
from gateway.ratelimits import Buckets
from gateway.upstreams import SEPARATOR, OutcomeUnknown, Upstreams, UpstreamUnavailable

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("gateway")

# Part of the shutdown budget inside Docker's 10 seconds; the flush gets 5 (gateway/db.py).
CONNECTIONS_GRACE_SECONDS = 3

db = Database()
upstreams = Upstreams(on_change=db.on_upstream_change)
buckets = Buckets(on_change=db.on_redis_change)
metrics.register_state(lambda: (upstreams, db, buckets))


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


def _may_call(caller: ApiKey | None, audit: AuditRow):
    def allowed(upstream: str, tool: Tool) -> bool:
        if caller is None:  # can't happen behind RequireApiKey; refuse if it ever does
            audit.reason = "no API key"
            return False
        decision = db.permissions.decide(caller.agent_id, upstream, tool)
        if not decision.allowed:
            # The real reason stays here and in the audit log; the agent only hears "Unknown tool".
            log.warning("refused %s%s%s for %s: %s", upstream, SEPARATOR, tool.name, _who(caller), decision.reason)
            audit.reason = decision.reason
        return decision.allowed
    return allowed


def _error(text: str) -> CallToolResult:
    # A tool error, not a protocol error, so the agent's model reads the reason.
    return CallToolResult(is_error=True, content=[TextContent(type="text", text=text)])


@dataclass
class _Key:
    """A call's idempotency key, if it has one."""
    key: str | None
    request_hash: bytes | None
    claimed: bool = False  # this call holds the key, so it records the outcome there


def _refusal(text: str, error: str) -> CallToolResult:
    result = _error(text)
    result.structured_content = {"error": error}
    return result


async def _answer_retry(caller: ApiKey, audit: AuditRow, key: _Key, claim: Claim) -> CallToolResult:
    """Another call already holds this key. Wait for it if it's running, then answer from it.
    Nothing is sent."""
    audit.call_id = None  # no "started" row: this call never goes to the upstream
    with anyio.move_on_after(idempotency.WAIT_SECONDS):
        while claim is not None and claim.state == "running":
            await anyio.sleep(idempotency.POLL_SECONDS)
            claim = await db.key_claim(caller.agent_id, key.key, key.request_hash)
    if claim is None:  # the first call was released: it didn't run
        audit.finish("denied", reason="idempotency key: the earlier call didn't run; not sent")
        return _refusal("The earlier call with this idempotency key didn't run. Send it again.", "not_run")
    first = f"call {claim.call_id}"
    if claim.state == "mismatch":
        audit.finish("denied", reason=f"idempotency key already used by {first} for a different call")
        return _refusal("This idempotency key was already used for a different call. Use a new key.",
                        "idempotency_key_reused")
    if claim.state == "unknown":
        audit.finish("denied", reason=f"idempotency key: {first} has an unknown outcome; not sent")
        return _refusal("The call with this idempotency key may or may not have run, so it isn't sent again. "
                        "Check whether it happened, then use a new key if needed.", "outcome_unknown")
    if claim.state == "running":
        audit.finish("denied", reason=f"idempotency key: {first} is still running; not sent")
        return _refusal("A call with this idempotency key is still running. Try again shortly.", "in_progress")
    # Done: the same answer again, without sending the call.
    reason = f"idempotency key: answered with {first}'s saved result; not sent again"
    if "error" in claim.saved:
        audit.finish("allowed", "tool_error", reason)
        idempotency.replay(claim.saved)  # raises the saved error
    result = idempotency.replay(claim.saved)
    audit.finish("allowed", "tool_error" if result.is_error else "ok", reason)
    return result


async def _settle_key(caller: ApiKey, audit: AuditRow, key: _Key, status: str | None,
                      result: CallToolResult | None = None, error: MCPError | None = None) -> None:
    """Record the outcome on the key: done (with the answer), unknown, or released (status None:
    the call didn't run). If the database is down, the key stays "running" and later counts as
    unknown, so a retry is refused, never sent twice."""
    if not key.claimed:
        return
    try:
        if status is None:
            await db.release_key(caller.agent_id, key.key, audit.call_id)
        else:
            saved = json.dumps(idempotency.to_saved(result, error)) if status == "done" else None
            await db.finish_key(caller.agent_id, key.key, audit.call_id, status, saved)
    except Exception as exc:
        log.error("couldn't record the outcome for the idempotency key of call %s: %s", audit.call_id, exc)


def _before_send(caller: ApiKey, audit: AuditRow, key: _Key):
    """The last checks before a call is sent: the rate limit, then the "started" row (claiming
    the idempotency key, if there is one)."""
    async def before_send(upstream: str, tool: Tool) -> CallToolResult | None:
        agent, name = caller.agent_id, f"{upstream}{SEPARATOR}{tool.name}"
        refusal = await buckets.take(agent, upstream, tool.name,
                                     db.limits.overall(agent), db.limits.per_tool(agent, upstream, tool.name))
        if refusal is not None:
            wait = refusal.retry_after_seconds
            log.warning("rate-limited %s for %s: %s limit, retry in %ds", name, _who(caller), refusal.limit, wait)
            audit.finish("rate_limited", reason=f"{refusal.limit} limit, retry in {wait}s")
            too_many = f"calls to {name}" if refusal.limit == "tool" else "calls in total"
            result = _error(f"Rate limited: too many {too_many}. Try again in {wait} second{'' if wait == 1 else 's'}.")
            result.structured_content = {"error": "rate_limited", "limit": refusal.limit, "retry_after_seconds": wait}
            return result
        # Anything not labelled read-only may change something, so it's sent only once
        # PostgreSQL has its "started" row. Then a crash can't lose the record of a change.
        if not (tool.annotations is not None and tool.annotations.read_only_hint is True):
            audit.call_id = uuid.uuid4()
            try:
                claim = await db.save_started(audit.started(), key.key, key.request_hash)
            except Exception as exc:
                log.error("couldn't save the started row for %s by %s, not sent: %s", name, _who(caller), exc)
                audit.finish("denied", reason="couldn't save the started row; not sent")
                return _error("The gateway couldn't record this call, so it was not sent. Try again shortly.")
            if claim is not None:
                return await _answer_retry(caller, audit, key, claim)
            key.claimed = key.key is not None
        audit.sent = True
        return None
    return before_send


async def list_tools(ctx, params: PaginatedRequestParams | None) -> ListToolsResult:
    return ListToolsResult(tools=upstreams.list_tools(_may_list(_caller(ctx))))


async def call_tool(ctx, params: CallToolRequestParams) -> CallToolResult:
    caller = _caller(ctx)
    arguments = params.arguments or {}
    audit = AuditRow(params.name, caller.agent_id if caller else None, caller.key_id if caller else None,
                     redact(arguments), db.upstream_ids.get(params.name.partition(SEPARATOR)[0]))
    try:
        return await _handle_call(caller, params, arguments, audit)
    finally:
        # Every call is counted once, however it ended, from the same decision the audit row has.
        metrics.observe_call(audit, upstreams.knows, SEPARATOR)


async def _handle_call(caller: ApiKey | None, params: CallToolRequestParams, arguments: dict,
                       audit: AuditRow) -> CallToolResult:
    # Fail closed: a call the gateway can't check or record is refused, never sent.
    if reason := db.refuse_reason():
        db.record(audit.finish("denied", reason=f"gateway: {reason}"))
        return _error(f"The gateway can't verify access right now ({reason}). The call was not sent. Try again shortly.")
    try:
        key_text = idempotency.key_from_meta(params.meta)
    except BadKey as exc:
        db.record(audit.finish("denied", reason="invalid idempotency key"))
        return _refusal(str(exc), "invalid_idempotency_key")
    key = _Key(key_text, idempotency.request_hash(params.name, arguments) if key_text else None)
    log.info("call %s by %s", params.name, _who(caller))
    try:
        result = await upstreams.call_tool(params.name, arguments, _may_call(caller, audit),
                                           _before_send(caller, audit, key) if caller else None)
    except MCPError as exc:
        if audit.decision is not None:  # a retry, answered with the first call's saved error
            pass
        elif audit.sent:  # the upstream's own error answer
            audit.finish("allowed", "tool_error", exc.error.message)
            await _settle_key(caller, audit, key, "done", error=exc)
        else:  # an unknown tool, or a denied one
            audit.finish("denied", reason=audit.reason or "unknown tool")
        db.record(audit)
        raise
    except UpstreamUnavailable as exc:
        # Sent but rejected unrun, or never sent because the upstream was already down.
        if audit.sent:
            audit.finish("allowed", "unavailable", str(exc))
            await _settle_key(caller, audit, key, None)  # it didn't run, so a retry may send it
        else:
            audit.finish("denied", reason="upstream unavailable; not sent")
        db.record(audit)
        return _error(str(exc))
    except OutcomeUnknown as exc:
        db.record(audit.finish("allowed", "unknown", str(exc)))
        await _settle_key(caller, audit, key, "unknown")
        return _error(str(exc))
    except BaseException:
        # Cancelled (say, the gateway is stopping) or a bug: the outcome isn't known.
        if audit.sent:
            db.record(audit.finish("allowed", "unknown", "the gateway stopped waiting for the answer"))
        raise
    if audit.decision is None:  # not refused or answered by a last check, so it ran
        audit.finish("allowed", "tool_error" if result.is_error else "ok")
        await _settle_key(caller, audit, key, "done", result=result)
    db.record(audit)
    return result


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


def transport_security() -> TransportSecuritySettings:
    """Same reason as the notes server: binding to 0.0.0.0 turns off the SDK's automatic
    DNS-rebinding protection, so turn it back on with an allow-list. INTERNAL_HOST adds the
    name other containers use (like "gateway:*"), which only resolves inside Docker. On the
    server, Caddy forwards requests addressed to the public name, so PUBLIC_HOST adds that."""
    hosts = ["localhost:*", "127.0.0.1:*"]
    origins = ["http://localhost:*", "http://127.0.0.1:*"]
    if internal := os.environ.get("INTERNAL_HOST"):
        hosts.append(internal)
    if public := os.environ.get("PUBLIC_HOST"):
        hosts.append(public)
        origins.append(f"https://{public}")
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    app = server.streamable_http_app(
        host=host,
        transport_security=transport_security(),
        custom_starlette_routes=[Route("/health", health, methods=["GET"]),
                                 Route("/metrics", metrics.metrics_endpoint, methods=["GET"])],
    )
    # Every request except /health and /metrics must carry a valid API key.
    # On shutdown, wait at most 3 seconds for agent requests still in progress. With no limit, one
    # call still in progress (say, to a frozen upstream) would use up Docker's 10 seconds and the
    # log queue would never be flushed. Idle connections are closed at once and don't count.
    uvicorn.run(RequireApiKey(app, db), host=host, port=8000, log_level="info",
                timeout_graceful_shutdown=CONNECTIONS_GRACE_SECONDS)
