"""The database layer: settings copy, write queue, and the fail-closed limits. Uses a fake
connection pool, so no Docker or PostgreSQL is needed."""

import time
from contextlib import asynccontextmanager

import anyio
import pytest
from mcp.types import CallToolRequestParams, Tool

from gateway import db as db_module
from gateway import server
from gateway.auth import hash_key, label, new_key
from gateway.db import Database, Event, WriteQueue
from gateway.upstreams import UpstreamConfig

pytestmark = pytest.mark.anyio


class FakePool:
    """Stands in for asyncpg's pool. `down = True` makes every query fail like a lost database."""

    def __init__(self, upstreams=(("notes", "http://notes:8001/mcp"),)):
        self.upstreams = [
            {"id": i, "name": n, "url": u, "auth_env": None, "auth_header": "Authorization"}
            for i, (n, u) in enumerate(upstreams, 1)
        ]
        self.keys = []  # rows as the gateway's key query returns them
        self.rules = []  # rows as the gateway's rule query returns them
        self.limits = []  # rows as the gateway's rate-limit query returns them
        self.down = False
        self.transactions = []  # the options each transaction was opened with
        self.written = []  # events rows
        self.audit = []  # full audit rows, with prev_hash and row_hash at the end
        self.started = []  # "started" audit rows, saved one at a time
        self.locks = []  # advisory locks taken
        self.write_seconds = 0.0  # how long each batch write takes
        self.writing = anyio.Event()  # set when a batch write starts

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self, isolation=None, readonly=False):
        self.transactions.append({"isolation": isolation, "readonly": readonly})
        yield

    async def fetch(self, query):
        if self.down:
            raise ConnectionRefusedError("database down")
        if "policies" in query:
            return list(self.rules)
        if "rate_limits" in query:
            return list(self.limits)
        return list(self.keys if "api_keys" in query else self.upstreams)

    def add_key(self, key, agent="research-bot"):
        self.keys.append({"id": len(self.keys) + 1, "key_hash": hash_key(key), "key_prefix": label(key),
                          "agent_id": 1, "agent": agent})

    async def executemany(self, query, rows):
        if self.down:
            raise ConnectionRefusedError("database down")
        self.writing.set()
        await anyio.sleep(self.write_seconds)
        (self.audit if "audit_log" in query else self.written).extend(rows)

    async def execute(self, query, *args):
        if self.down:
            raise ConnectionRefusedError("database down")
        if "pg_advisory_xact_lock" in query:
            self.locks.append(args[0])
        else:
            self.started.append(args)

    async def fetchval(self, query, *args):
        return self.audit[-1][-1] if self.audit else None  # the last row's hash

    async def close(self):
        pass


def database(pool):
    async def connect():
        return pool
    return Database(connect=connect)


async def started(pool):
    d = database(pool)
    await d.start()
    return d


# --- startup ------------------------------------------------------------------------------

async def test_start_waits_for_the_database():
    pool, attempts = FakePool(), []

    async def connect():
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionRefusedError("not up yet")
        return pool

    d = Database(connect=connect)
    with anyio.fail_after(3):
        await d.start()
    assert len(attempts) == 2
    assert d.upstreams == [UpstreamConfig("notes", "http://notes:8001/mcp")]
    assert d.refuse_reason() is None


async def test_the_settings_load_reads_one_moment():
    pool = FakePool()
    await started(pool)
    # Repeatable read: all the queries in the load see the same moment. Read-only: it changes nothing.
    assert pool.transactions == [{"isolation": "repeatable_read", "readonly": True}]


async def test_nothing_is_allowed_before_the_first_copy():
    assert database(FakePool()).refuse_reason() == "its settings are more than 5 minutes old"


# --- the settings copy during an outage ---------------------------------------------------

async def test_an_outage_keeps_the_last_copy_and_a_recovery_applies_changes(monkeypatch):
    monkeypatch.setattr(db_module, "REFRESH_SECONDS", 0.01)
    pool = FakePool()
    d = await started(pool)
    applied = []

    pool.down = True
    with anyio.move_on_after(0.1):
        await d.refresh_forever(applied.append)
    assert d.up is False
    assert d.upstreams == [UpstreamConfig("notes", "http://notes:8001/mcp")]  # last good copy
    assert d.refuse_reason() is None  # still fresh enough
    assert applied == []

    pool.down = False
    pool.upstreams.append(
        {"id": 2, "name": "fs", "url": "http://filesystem:8001/mcp", "auth_env": None, "auth_header": "Authorization"}
    )
    with anyio.move_on_after(0.1):
        await d.refresh_forever(applied.append)
    assert d.up is True
    assert [u.name for u in applied[-1]] == ["notes", "fs"]


async def test_a_copy_older_than_5_minutes_fails_closed():
    d = await started(FakePool())
    d._loaded_at = time.monotonic() - 301
    assert d.refuse_reason() == "its settings are more than 5 minutes old"


# --- the write queue ----------------------------------------------------------------------

def test_the_queue_has_a_limit():
    q = WriteQueue(limit=2)
    assert q.put("a") and q.put("b")
    assert q.full and not q.put("c")
    assert q.peek(10) == ["a", "b"]  # peeking doesn't remove
    q.drop(1)
    assert q.peek(10) == ["b"] and not q.full


async def test_a_full_queue_fails_closed():
    d = await started(FakePool())
    d.queue.limit = 1
    d.record(Event("upstream_down", "upstream", "fs"))
    assert d.refuse_reason() == "its log queue is full"


async def test_rows_wait_through_an_outage_and_are_written_once_in_order():
    pool = FakePool()
    d = await started(pool)
    pool.down = True
    for name in ["a", "b", "c"]:
        d.record(Event("upstream_down", "upstream", name))

    async with anyio.create_task_group() as tg:
        tg.start_soon(d.write_forever)
        await anyio.sleep(0.05)
        assert pool.written == [] and len(d.queue) == 3  # nothing lost while down
        pool.down = False
        with anyio.fail_after(3):  # the first retry waits 1 second
            while len(d.queue):
                await anyio.sleep(0.05)
        tg.cancel_scope.cancel()

    assert [row[4] for row in pool.written] == ["a", "b", "c"]


# --- the flush on shutdown ----------------------------------------------------------------

async def test_shutdown_writes_whats_left():
    pool = FakePool()
    d = await started(pool)
    with anyio.fail_after(1):
        async with d.writing():
            for name in ["a", "b", "c"]:
                d.record(Event("upstream_down", "upstream", name))
    assert [row[4] for row in pool.written] == ["a", "b", "c"]
    assert len(d.queue) == 0


async def test_shutdown_lets_the_batch_in_progress_finish(monkeypatch):
    # Cancelling mid-batch would leave us unsure whether it was saved, and a retry could
    # write it twice. So the writer finishes it, and each row is written exactly once.
    monkeypatch.setattr(db_module, "BATCH_SIZE", 2)
    pool = FakePool()
    pool.write_seconds = 0.2
    d = await started(pool)
    with anyio.fail_after(2):
        async with d.writing():
            for name in ["a", "b", "c"]:
                d.record(Event("upstream_down", "upstream", name))
            await pool.writing.wait()  # shut down while the first batch is being written
    assert [row[4] for row in pool.written] == ["a", "b", "c"]


async def test_shutdown_cuts_a_retry_pause_short(monkeypatch):
    # The database was down, so the writer is pausing before its next try (1 second, and
    # up to 30). It's back now: shutdown must not sleep through the flush's time limit.
    monkeypatch.setattr(db_module, "FLUSH_SECONDS", 0.5)
    pool = FakePool()
    d = await started(pool)
    pool.down = True
    async with d.writing():
        d.record(Event("upstream_down", "upstream", "fs"))
        await anyio.sleep(0.05)  # the first try fails; the writer is now pausing
        pool.down = False
    assert [row[4] for row in pool.written] == ["fs"]


async def test_shutdown_gives_up_after_the_time_limit(monkeypatch, caplog):
    monkeypatch.setattr(db_module, "FLUSH_SECONDS", 0.1)
    pool = FakePool()
    d = await started(pool)
    pool.down = True
    started_at = anyio.current_time()
    async with d.writing():
        d.record(Event("upstream_down", "upstream", "fs"))
    assert anyio.current_time() - started_at < 1  # didn't wait out the retries
    assert pool.written == [] and len(d.queue) == 1
    assert "1 log rows not confirmed written" in caplog.text


async def test_upstream_changes_become_events():
    d = await started(FakePool())
    d.on_upstream_change("fs", "down", "ConnectError: refused")
    (event,) = d.queue.peek(10)
    at, actor, action, subject_type, subject_name, reason = event.row()
    assert (actor, action, subject_type, subject_name, reason) == (
        "gateway", "upstream_down", "upstream", "fs", "ConnectError: refused")
    assert at.tzinfo is not None


# --- fail closed at the gateway -----------------------------------------------------------

async def test_the_gateway_refuses_calls_it_cannot_check(monkeypatch):
    sent = []

    class Spy:
        async def call_tool(self, name, arguments):
            sent.append(name)

        def knows(self, name):
            return True

    monkeypatch.setattr(server, "db", database(FakePool()))  # never started: no copy yet
    monkeypatch.setattr(server, "upstreams", Spy())
    result = await server.call_tool(None, CallToolRequestParams(name="notes__search_notes", arguments={}))
    assert result.is_error and "can't verify access" in result.content[0].text
    assert sent == []


# --- API keys -----------------------------------------------------------------------------

async def test_only_active_keys_are_accepted_and_a_revocation_lands_on_refresh():
    pool = FakePool()
    key = new_key()
    pool.add_key(key)
    d = await started(pool)
    caller = d.authenticate(key)
    assert (caller.agent, caller.label) == ("research-bot", key[:8])
    assert d.authenticate(key + "x") is None
    assert d.authenticate(new_key()) is None
    assert d.authenticate("not-a-gateway-key") is None

    pool.keys.clear()  # revoked, or its agent disabled: the query no longer returns it
    await d.refresh()
    assert d.authenticate(key) is None


async def test_the_copy_holds_hashes_never_keys():
    pool = FakePool()
    key = new_key()
    pool.add_key(key)
    d = await started(pool)
    assert key not in repr(d.keys) and key[8:] not in repr(d.keys)


# --- permission rules ---------------------------------------------------------------------

DELETE_NOTE = Tool(name="delete_note", input_schema={"type": "object"})


def may_delete(d):
    return d.permissions.decide(1, "notes", DELETE_NOTE).allowed


async def test_rules_are_loaded_and_a_change_lands_on_refresh():
    pool = FakePool()
    pool.rules = [{"agent_id": 1, "upstream": "notes", "tool_name": None, "effect": "allow"}]
    d = await started(pool)
    assert may_delete(d)

    pool.rules.append({"agent_id": 1, "upstream": "notes", "tool_name": "delete_note", "effect": "deny"})
    await d.refresh()
    assert not may_delete(d)


async def test_an_outage_keeps_the_last_rules(monkeypatch):
    monkeypatch.setattr(db_module, "REFRESH_SECONDS", 0.01)
    pool = FakePool()
    pool.rules = [{"agent_id": 1, "upstream": "notes", "tool_name": None, "effect": "allow"}]
    d = await started(pool)
    pool.down = True
    with anyio.move_on_after(0.1):
        await d.refresh_forever(lambda _: None)
    assert d.up is False and may_delete(d)


# --- rate-limit overrides -----------------------------------------------------------------

async def test_limits_are_loaded_and_a_change_lands_on_refresh():
    pool = FakePool()
    pool.limits = [{"agent_id": 1, "upstream": None, "tool_name": None, "per_minute": 30}]
    d = await started(pool)
    assert d.limits.overall(1) == 30
    assert d.limits.per_tool(1, "notes", "add_note") == d.limits.default_per_tool

    pool.limits.append({"agent_id": 1, "upstream": "notes", "tool_name": "add_note", "per_minute": 5})
    await d.refresh()
    assert d.limits.per_tool(1, "notes", "add_note") == 5
