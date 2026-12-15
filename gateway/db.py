"""The gateway's PostgreSQL connection: the settings it reads and the log rows it writes.

Settings (the list of upstreams, the active API keys, the permission rules, and the
rate-limit overrides) are kept as a copy in memory and refreshed every 30 seconds, so a
short database outage doesn't stop agents. Log rows (events and audit rows) go into an
in-memory queue that a background task writes in batches, in order, so a call never waits on
a write. The one exception: a "started" audit row, which a call to a tool that isn't read-only
waits for (save_started), so a sudden kill can't lose the record of a change.

Audit rows join the hash chain as they're written: each batch takes a lock, reads the last
row's hash, and links its rows on, all in one transaction, so two gateways still make one chain.

Both have limits. Past either one the gateway fails closed: it refuses calls rather than
run on rules it can't trust or make calls it can't record.

On a normal shutdown the queue is flushed: the writer finishes its current batch, then
writes everything still waiting, for at most 5 seconds. A sudden kill (out of memory, power
loss) gives no chance to run code, so whatever is still queued then is lost.

Connection details come from the standard PostgreSQL environment variables (PGHOST,
PGUSER, PGPASSWORD, PGDATABASE, PGSSLMODE), which asyncpg reads itself, so the password
is never written into a URL or into code.
"""

import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

import anyio
import asyncpg

from gateway.audit import FIRST_PREV_HASH, AuditRow, chain_hash
from gateway.auth import KEY_START, ApiKey, hash_key
from gateway.idempotency import KEEP_HOURS, Claim, read_claim
from gateway.permissions import Permissions, Rule
from gateway.ratelimits import Limit, Limits
from gateway.upstreams import UpstreamConfig

log = logging.getLogger("gateway.db")

# Queries take about a millisecond, so 5 connections serve thousands per second, and two
# gateway copies still fit well under PostgreSQL's max_connections = 20.
POOL_SIZE = 5
REFRESH_SECONDS = 30
# A revoked key or disabled upstream isn't seen while the database is down, so a copy
# older than this is no longer trusted.
MAX_SETTINGS_AGE_SECONDS = 300
# About 1 KB a row, so the full queue stays far below the gateway's 256 MB.
QUEUE_LIMIT = 10_000
BATCH_SIZE = 500
QUERY_TIMEOUT_SECONDS = 5
BACKOFF_MAX_SECONDS = 30
# Docker stops a container after 10 seconds. The server waits up to 3 for requests in progress
# (gateway/server.py), this is the flush's share, and 2 are spare.
FLUSH_SECONDS = 5
SHUTDOWN_RETRY_SECONDS = 0.5

_SELECT_UPSTREAMS = (
    "SELECT id, name, url, auth_env, auth_header FROM upstreams WHERE disabled_at IS NULL ORDER BY id"
)

# Only keys that work right now: not revoked, and their agent not disabled.
_SELECT_KEYS = """
    SELECT k.id, k.key_hash, k.key_prefix, a.id AS agent_id, a.name AS agent
    FROM api_keys k JOIN agents a ON a.id = k.agent_id
    WHERE k.revoked_at IS NULL AND a.disabled_at IS NULL
"""

# Rules for disabled agents and upstreams are loaded too; they're harmless, because those
# agents' keys and those upstreams' tools are already gone.
_SELECT_RULES = """
    SELECT p.agent_id, u.name AS upstream, p.tool_name, p.effect
    FROM policies p JOIN upstreams u ON u.id = p.upstream_id
"""

# Overrides: an agent's overall limit (no upstream, no tool) or its limit on one tool.
_SELECT_LIMITS = """
    SELECT r.agent_id, u.name AS upstream, r.tool_name, r.per_minute
    FROM rate_limits r LEFT JOIN upstreams u ON u.id = r.upstream_id
"""

_INSERT_EVENT = """
    INSERT INTO events (at, actor, action, subject_type, subject_name, reason)
    VALUES ($1, $2, $3, $4, $5, $6)
"""

_INSERT_AUDIT = """
    INSERT INTO audit_log (at, agent_id, api_key_id, tool_name, upstream_id, decision, result,
                           reason, latency_ms, arguments, call_id, prev_hash, row_hash)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11, $12, $13)
"""

# Any fixed number works, as long as every writer uses the same one. The lock is released
# when the transaction ends, so a crash can't leave it held.
CHAIN_LOCK = 7_200_001
_LOCK_CHAIN = "SELECT pg_advisory_xact_lock($1)"
# "Started" rows have no hash, so this is the last full row. The primary key index makes it quick.
_LAST_HASH = "SELECT row_hash FROM audit_log WHERE row_hash IS NOT NULL ORDER BY id DESC LIMIT 1"

# Claim a key: a new row, or take over one older than 24 hours. Returns nothing if the key is
# in use. Two gateways claiming at once: the second waits for the first's transaction, then
# sees the conflict, so only one wins.
_CLAIM_KEY = f"""
    INSERT INTO idempotency_keys (agent_id, key, request_hash, call_id) VALUES ($1, $2, $3, $4)
    ON CONFLICT (agent_id, key) DO UPDATE
        SET request_hash = EXCLUDED.request_hash, call_id = EXCLUDED.call_id, status = 'running',
            result = NULL, created_at = now(), finished_at = NULL
        WHERE idempotency_keys.created_at < now() - interval '{KEEP_HOURS} hours'
    RETURNING true
"""
_SELECT_KEY = """
    SELECT request_hash, call_id, status, result::text AS result, created_at
    FROM idempotency_keys WHERE agent_id = $1 AND key = $2
"""
# Only the call that claimed the key may finish or release it (a later claim has a new call_id).
_FINISH_KEY = """
    UPDATE idempotency_keys SET status = $4, result = $5::jsonb, finished_at = now()
    WHERE agent_id = $1 AND key = $2 AND call_id = $3
"""
_RELEASE_KEY = "DELETE FROM idempotency_keys WHERE agent_id = $1 AND key = $2 AND call_id = $3"
_DELETE_OLD_KEYS = f"DELETE FROM idempotency_keys WHERE created_at < now() - interval '{KEEP_HOURS} hours'"


def _connect() -> "asyncpg.Pool":
    # min_size = max_size: all 5 connections are opened once, at startup, and reused.
    return asyncpg.create_pool(
        min_size=POOL_SIZE, max_size=POOL_SIZE, timeout=QUERY_TIMEOUT_SECONDS,
        command_timeout=QUERY_TIMEOUT_SECONDS,
    )


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


@dataclass(frozen=True)
class Event:
    """One row for the events table: something that changed, and who changed it."""
    action: str  # e.g. upstream_down
    subject_type: str  # e.g. upstream
    subject_name: str  # e.g. fs
    reason: str | None = None
    actor: str = "gateway"
    at: float = 0.0  # when it happened (time.time()), not when it was written

    def row(self) -> tuple:
        at = datetime.fromtimestamp(self.at or time.time(), timezone.utc)
        return (at, self.actor, self.action, self.subject_type, self.subject_name, self.reason)


class WriteQueue:
    """Rows waiting to be written, oldest first. Holds at most `limit` rows."""

    def __init__(self, limit: int = QUEUE_LIMIT):
        self.limit = limit
        self._rows: deque = deque()
        self._woken = anyio.Event()

    def __len__(self) -> int:
        return len(self._rows)

    @property
    def full(self) -> bool:
        return len(self._rows) >= self.limit

    def put(self, row) -> bool:
        if self.full:
            return False
        self._rows.append(row)
        self.wake()
        return True

    def wake(self) -> None:
        self._woken.set()

    async def wait(self) -> None:
        """Return once a row is waiting, or wake() was called (the queue may then be empty)."""
        if not self._rows:
            self._woken = anyio.Event()
            await self._woken.wait()

    def peek(self, n: int) -> list:
        # Read without removing: rows leave the queue only after they're safely written,
        # so a failed write loses nothing and the order is kept.
        return [self._rows[i] for i in range(min(n, len(self._rows)))]

    def drop(self, n: int) -> None:
        for _ in range(n):
            self._rows.popleft()


class Database:
    def __init__(self, connect: Callable = _connect):
        self._connect = connect
        self.pool = None
        self.up = False
        self.upstreams: list[UpstreamConfig] = []
        self.upstream_ids: dict[str, int] = {}  # for audit rows, which store the upstream's id
        self.keys: dict[bytes, ApiKey] = {}  # by SHA-256 hash; the keys themselves are never held
        self.permissions = Permissions()
        self.limits = Limits()
        self._loaded_at: float | None = None  # time.monotonic() of the last good refresh
        self.queue = WriteQueue()
        self._stopping = anyio.Event()  # set on shutdown: write what's left, then return

    async def start(self) -> None:
        """Wait until the database answers and the first copy of the settings is loaded.

        There's no copy to fall back on yet, so the gateway can't serve anything before this.
        """
        delay = 0.0
        while True:
            try:
                if self.pool is None:
                    self.pool = await self._connect()
                await self.refresh()
                log.info("database: connected, %d upstreams, %d active keys, %d rules, %d rate limits",
                         len(self.upstreams), len(self.keys), len(self.permissions), len(self.limits))
                return
            except Exception as exc:
                log.warning("database: not ready (%s), retrying", _describe(exc))
            await anyio.sleep(delay)
            delay = min(max(delay * 2, 1.0), BACKOFF_MAX_SECONDS)

    async def refresh(self) -> None:
        # Repeatable read, so all the queries see the database at the same moment. PostgreSQL's
        # default (read committed) gives each query its own moment, so an admin change landing
        # between two of them could be half-loaded.
        async with self.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            upstream_rows = await conn.fetch(_SELECT_UPSTREAMS)
            key_rows = await conn.fetch(_SELECT_KEYS)
            rule_rows = await conn.fetch(_SELECT_RULES)
            limit_rows = await conn.fetch(_SELECT_LIMITS)
        self.upstreams = [
            UpstreamConfig(row["name"], row["url"], row["auth_env"], row["auth_header"]) for row in upstream_rows
        ]
        self.upstream_ids = {row["name"]: row["id"] for row in upstream_rows}
        self.keys = {
            bytes(row["key_hash"]): ApiKey(row["id"], row["key_prefix"], row["agent_id"], row["agent"])
            for row in key_rows
        }
        self.permissions = Permissions(
            Rule(row["agent_id"], row["upstream"], row["tool_name"], row["effect"]) for row in rule_rows)
        self.limits = Limits(
            Limit(row["agent_id"], row["upstream"], row["tool_name"], row["per_minute"]) for row in limit_rows)
        if not self.up and self._loaded_at is not None:
            log.info("database: back up")
        self._loaded_at = time.monotonic()
        self.up = True

    async def refresh_forever(self, on_refresh: Callable[[list[UpstreamConfig]], None]) -> None:
        """Reload the settings every 30 seconds. On failure, keep the last good copy."""
        while True:
            await anyio.sleep(REFRESH_SECONDS)
            try:
                await self.refresh()
                await self.pool.execute(_DELETE_OLD_KEYS)  # keys older than 24 hours count no more
            except Exception as exc:
                if self.up:
                    log.warning("database: down (%s), using the copy from %.0fs ago",
                                _describe(exc), self.settings_age())
                self.up = False
                continue
            on_refresh(self.upstreams)

    @asynccontextmanager
    async def writing(self) -> AsyncIterator[None]:
        """Write queued rows in the background while the block runs. On leaving it, flush:
        write what's left, for at most FLUSH_SECONDS, and log any rows that didn't make it."""
        async with anyio.create_task_group() as tg:
            tg.start_soon(self.write_forever)
            try:
                yield
            finally:
                # Not a cancel: the writer finishes the batch it's on (cancelling mid-batch
                # would leave us unsure whether it was saved), then empties the queue.
                self._stopping.set()  # wakes a writer that's pausing before a retry
                self.queue.wake()  # wakes a writer that's waiting for rows
                # The time limit, in case the database is down: past it, the writer is cancelled.
                tg.cancel_scope.deadline = anyio.current_time() + FLUSH_SECONDS
        if self.queue:
            log.error("database: shutting down with %d log rows not confirmed written", len(self.queue))
        else:
            log.info("database: all log rows written")

    async def write_forever(self) -> None:
        """Write queued rows in batches, oldest first. On failure, keep them and try again.

        Once shutdown starts, it returns as soon as the queue is empty.
        """
        delay = 0.0
        while True:
            if not self.queue:
                if self._stopping.is_set():
                    return
                await self.queue.wait()
                continue
            batch = self.queue.peek(BATCH_SIZE)
            try:
                await self._write(batch)
            except Exception as exc:
                log.warning("database: %d log rows waiting (%s)", len(self.queue), _describe(exc))
                if self._stopping.is_set():
                    # Shutting down: retry often, until the flush's time limit cancels us.
                    await anyio.sleep(SHUTDOWN_RETRY_SECONDS)
                else:
                    delay = min(max(delay * 2, 1.0), BACKOFF_MAX_SECONDS)
                    # The pause can be 30 seconds, longer than the flush's limit, so
                    # shutdown cuts it short and the rows get one more try in time.
                    with anyio.move_on_after(delay):
                        await self._stopping.wait()
                continue
            self.queue.drop(len(batch))
            delay = 0.0

    async def _write(self, batch: list) -> None:
        # One transaction: all or nothing, so a failed batch is simply retried, and the chain's
        # lock is held only for as long as this batch takes.
        events = [row.row() for row in batch if isinstance(row, Event)]
        audits = [row for row in batch if isinstance(row, AuditRow)]
        async with self.pool.acquire() as conn, conn.transaction():
            if events:
                await conn.executemany(_INSERT_EVENT, events)
            if audits:
                await conn.execute(_LOCK_CHAIN, CHAIN_LOCK)
                prev = await conn.fetchval(_LAST_HASH)
                prev = FIRST_PREV_HASH if prev is None else bytes(prev)
                rows = []
                for audit in audits:
                    fields = audit.fields()
                    row_hash = chain_hash(prev, *fields)
                    rows.append((*fields, prev, row_hash))
                    prev = row_hash
                await conn.executemany(_INSERT_AUDIT, rows)

    async def save_started(self, row: AuditRow, key: str | None = None, request_hash: bytes | None = None) -> Claim | None:
        """Save a "started" row now, and return only once PostgreSQL has it. Raises if it can't.

        With an idempotency key, claim it in the same transaction. If another call already
        has it, save nothing and return what that call left (gateway/idempotency.py).
        """
        # No lock and no chain: concurrent calls save theirs in parallel.
        async with self.pool.acquire() as conn, conn.transaction():
            if key is not None and not await conn.fetchval(_CLAIM_KEY, row.agent_id, key, request_hash, row.call_id):
                return read_claim(await conn.fetchrow(_SELECT_KEY, row.agent_id, key), request_hash)
            await conn.execute(_INSERT_AUDIT, *row.fields(), None, None)
        return None

    async def key_claim(self, agent_id: int, key: str, request_hash: bytes) -> Claim | None:
        """A key's current state, for a retry waiting on the first call. None if it was released."""
        row = await self.pool.fetchrow(_SELECT_KEY, agent_id, key)
        return None if row is None else read_claim(row, request_hash)

    async def finish_key(self, agent_id: int, key: str, call_id, status: str, saved: str | None) -> None:
        await self.pool.execute(_FINISH_KEY, agent_id, key, call_id, status, saved)

    async def release_key(self, agent_id: int, key: str, call_id) -> None:
        """The call didn't run, so a retry may send it."""
        await self.pool.execute(_RELEASE_KEY, agent_id, key, call_id)

    def record(self, row: Event | AuditRow) -> None:
        if not self.queue.put(row):
            if isinstance(row, AuditRow):
                log.error("database: log queue full, dropped audit row %s %s", row.tool_name, row.decision)
            else:
                log.error("database: log queue full, dropped event %s %s", row.action, row.subject_name)

    def on_upstream_change(self, name: str, state: str, reason: str | None) -> None:
        self.record(Event(f"upstream_{state}", "upstream", name, reason, at=time.time()))

    def on_redis_change(self, state: str, reason: str | None) -> None:
        self.record(Event(f"redis_{state}", "redis", "redis", reason, at=time.time()))

    def settings_age(self) -> float | None:
        return None if self._loaded_at is None else time.monotonic() - self._loaded_at

    def settings_fresh(self) -> bool:
        age = self.settings_age()
        return age is not None and age <= MAX_SETTINGS_AGE_SECONDS

    def authenticate(self, token: str) -> ApiKey | None:
        """The key's owner if the token is an active key, else None."""
        if not token.startswith(KEY_START):
            return None
        # A dict lookup by hash: the token is never compared character by character, so
        # response times can't reveal how much of a guess was right.
        return self.keys.get(hash_key(token))

    def refuse_reason(self) -> str | None:
        """Why calls must be refused right now, or None if they may go ahead (fail closed)."""
        if not self.settings_fresh():
            return "its settings are more than 5 minutes old"
        if self.queue.full:
            return "its log queue is full"
        return None

    def status(self) -> dict:
        age = self.settings_age()
        return {
            "status": "up" if self.up else "down",
            "settings_age_seconds": None if age is None else round(age),
            "queued_rows": len(self.queue),
        }

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
