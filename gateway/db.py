"""The gateway's PostgreSQL connection: the settings it reads and the log rows it writes.

Settings (for now, the list of upstreams) are kept as a copy in memory and refreshed every
30 seconds, so a short database outage doesn't stop agents. Log rows go into an in-memory
queue that a background task writes in batches, in order, so a call never waits on a write.

Both have limits. Past either one the gateway fails closed: it refuses calls rather than
run on rules it can't trust or make calls it can't record.

Connection details come from the standard PostgreSQL environment variables (PGHOST,
PGUSER, PGPASSWORD, PGDATABASE, PGSSLMODE), which asyncpg reads itself, so the password
is never written into a URL or into code.
"""

import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

import anyio
import asyncpg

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

_INSERT_EVENT = """
    INSERT INTO events (at, actor, action, subject_type, subject_name, reason)
    VALUES ($1, $2, $3, $4, $5, $6)
"""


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
        self._added = anyio.Event()

    def __len__(self) -> int:
        return len(self._rows)

    @property
    def full(self) -> bool:
        return len(self._rows) >= self.limit

    def put(self, row) -> bool:
        if self.full:
            return False
        self._rows.append(row)
        self._added.set()
        return True

    async def wait(self) -> None:
        """Return once at least one row is waiting."""
        while not self._rows:
            self._added = anyio.Event()
            await self._added.wait()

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
        self._loaded_at: float | None = None  # time.monotonic() of the last good refresh
        self.queue = WriteQueue()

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
                log.info("database: connected, %d upstreams", len(self.upstreams))
                return
            except Exception as exc:
                log.warning("database: not ready (%s), retrying", _describe(exc))
            await anyio.sleep(delay)
            delay = min(max(delay * 2, 1.0), BACKOFF_MAX_SECONDS)

    async def refresh(self) -> None:
        rows = await self.pool.fetch(
            "SELECT name, url FROM upstreams WHERE disabled_at IS NULL ORDER BY id"
        )
        self.upstreams = [UpstreamConfig(row["name"], row["url"]) for row in rows]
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
            except Exception as exc:
                if self.up:
                    log.warning("database: down (%s), using the copy from %.0fs ago",
                                _describe(exc), self.settings_age())
                self.up = False
                continue
            on_refresh(self.upstreams)

    async def write_forever(self) -> None:
        """Write queued rows in batches, oldest first. On failure, keep them and try again."""
        delay = 0.0
        while True:
            await self.queue.wait()
            batch = self.queue.peek(BATCH_SIZE)
            try:
                # All or nothing (asyncpg 0.22+), so a failed batch is simply retried.
                await self.pool.executemany(_INSERT_EVENT, [event.row() for event in batch])
            except Exception as exc:
                log.warning("database: %d log rows waiting (%s)", len(self.queue), _describe(exc))
                delay = min(max(delay * 2, 1.0), BACKOFF_MAX_SECONDS)
                await anyio.sleep(delay)
                continue
            self.queue.drop(len(batch))
            delay = 0.0

    def record(self, event: Event) -> None:
        if not self.queue.put(event):
            log.error("database: log queue full, dropped event %s %s", event.action, event.subject_name)

    def on_upstream_change(self, name: str, state: str, reason: str | None) -> None:
        self.record(Event(f"upstream_{state}", "upstream", name, reason, at=time.time()))

    def settings_age(self) -> float | None:
        return None if self._loaded_at is None else time.monotonic() - self._loaded_at

    def refuse_reason(self) -> str | None:
        """Why calls must be refused right now, or None if they may go ahead (fail closed)."""
        age = self.settings_age()
        if age is None or age > MAX_SETTINGS_AGE_SECONDS:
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
