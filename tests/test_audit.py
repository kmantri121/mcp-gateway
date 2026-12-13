"""Audit rows: redaction, the chain hash, and how the writer links batches into one chain.
No Docker: the database is the fake pool from test_db.py."""

import hashlib
import json
import uuid
from datetime import datetime, timezone

import anyio
import pytest

from gateway.audit import FIRST_PREV_HASH, REDACTED, AuditRow, canonical, chain_hash, redact
from gateway.db import Event
from tests.test_db import FakePool, started

pytestmark = pytest.mark.anyio


# --- redaction ----------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["password", "db_password", "Passwd", "api_key", "X-Api-Key", "apikey",
                                  "refresh_token", "Authorization", "client_secret", "aws_credentials",
                                  "private_key", "cookie"])
def test_fields_with_secret_names_are_blanked(name):
    assert redact({name: "hunter2", "path": "notes.txt"}) == {name: REDACTED, "path": "notes.txt"}


def test_a_secret_name_blanks_the_whole_value_even_when_nested():
    assert redact({"config": {"auth": {"password": {"value": "x"}}}}) == {"config": {"auth": {"password": REDACTED}}}


@pytest.mark.parametrize(("text", "expected"), [
    ("my key is gw_" + "Q3v9k" * 9, f"my key is {REDACTED}"),
    ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.e30.abc", f"Authorization: {REDACTED}"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----\nafter", f"{REDACTED}\nafter"),
    ("-----BEGIN PRIVATE KEY-----\nMIIE cut off", REDACTED),  # no end line: blank to the end
])
def test_key_shapes_are_cut_out_of_any_text(text, expected):
    assert redact({"text": text}) == {"text": expected}
    assert redact([text]) == [expected]  # in lists too


def test_ordinary_text_is_kept():
    args = {"query": "gw_ is our prefix", "limit": 5, "tags": ["a", "b"], "ok": True, "none": None}
    assert redact(args) == args


def test_large_text_becomes_its_size_and_hash():
    assert redact({"content": "x" * 5000}) == {
        "content": f"<5000 bytes, sha256 {hashlib.sha256(b'x' * 5000).hexdigest()}>"}
    assert redact({"content": "x" * 1024}) == {"content": "x" * 1024}  # 1 KB exactly is kept


def test_the_size_counts_bytes_not_characters():
    assert redact({"t": "é" * 600})["t"].startswith("<1200 bytes")


def test_values_postgresql_would_refuse_are_made_safe():
    # One of these in a batch would make every retry of it fail, and fill the queue.
    assert redact({"t": "a\x00b", "k\x00": 1}) == {"t": "ab", "k": 1}
    assert redact({"n": float("nan"), "i": float("inf")}) == {"n": "nan", "i": "inf"}
    assert redact({"big": 1e16, "small": 1.5}) == {"big": 10**16, "small": 1.5}


def test_long_tool_names_and_reasons_are_cut():
    row = AuditRow("x" * 5000).finish("denied", reason="y" * 5000)
    assert len(row.tool_name) == 200 and len(row.reason) == 200


# --- the chain hash -----------------------------------------------------------------------

AT = datetime(2026, 12, 13, 9, 30, 0, 123456, tzinfo=timezone.utc)


def fields(**changes):
    row = AuditRow("notes__add_note", 1, 2, {"text": "hi"}, 7, at=AT).finish("allowed", "ok")
    row.latency_ms = 12
    for name, value in changes.items():
        setattr(row, name, value)
    return row.fields()


def test_every_field_and_the_previous_hash_change_the_hash():
    base = chain_hash(FIRST_PREV_HASH, *fields())
    assert chain_hash(bytes([1]) * 32, *fields()) != base
    for change in [{"agent_id": 2}, {"tool_name": "notes__delete_note"}, {"decision": "denied"},
                   {"result": "tool_error"}, {"latency_ms": 13}, {"arguments": {"text": "hi!"}},
                   {"at": AT.replace(microsecond=123457)}]:
        assert chain_hash(FIRST_PREV_HASH, *fields(**change)) != base, change


def test_the_hash_is_the_same_from_what_postgresql_gives_back():
    # verify-audit recomputes hashes from the database's values: arguments come back as
    # jsonb's text (its own key order and spacing), and time as a datetime in UTC.
    at, *rest = fields(arguments={"b": 1e-05, "a": [1, 2.5], "c": "é"})
    as_written = chain_hash(FIRST_PREV_HASH, at, *rest)
    jsonb_text = '{"a": [1, 2.5], "b": 0.00001, "c": "é"}'
    rest[8] = jsonb_text
    assert chain_hash(FIRST_PREV_HASH, at, *rest) == as_written


def test_canonical_json_is_one_exact_text():
    assert canonical({"b": 1, "a": "é"}) == '{"a":"é","b":1}'
    assert json.loads(canonical({"x": [1, None]})) == {"x": [1, None]}


# --- the writer ---------------------------------------------------------------------------

def audit_row(tool="notes__search_notes"):
    return AuditRow(tool, 1, 1, {}, 1).finish("allowed", "ok")


def check_chain(rows):
    """Recompute the chain the way verify-audit does; return the number of rows that check out."""
    prev = FIRST_PREV_HASH
    for row in rows:
        *row_fields, prev_hash, row_hash = row
        assert prev_hash == prev
        assert chain_hash(prev, *row_fields) == row_hash
        prev = row_hash
    return len(rows)


async def test_batches_join_one_chain_under_the_lock():
    pool = FakePool()
    d = await started(pool)
    async with d.writing():
        for tool in ["a", "b"]:
            d.record(audit_row(tool))
    async with d.writing():  # a second batch, as if from another gateway: it links on
        d.record(audit_row("c"))
    assert [row[3] for row in pool.audit] == ["a", "b", "c"]
    assert pool.audit[0][-2] == FIRST_PREV_HASH
    assert check_chain(pool.audit) == 3
    assert pool.locks == [7_200_001, 7_200_001]  # one lock per batch, not per row


async def test_a_changed_or_deleted_row_breaks_the_chain():
    pool = FakePool()
    d = await started(pool)
    async with d.writing():
        for tool in ["a", "b", "c"]:
            d.record(audit_row(tool))
    changed = list(pool.audit)
    changed[1] = (*changed[1][:3], "notes__delete_note", *changed[1][4:])
    with pytest.raises(AssertionError):
        check_chain(changed)
    with pytest.raises(AssertionError):
        check_chain([pool.audit[0], pool.audit[2]])


async def test_events_and_audit_rows_share_the_queue():
    pool = FakePool()
    d = await started(pool)
    async with d.writing():
        d.record(Event("upstream_down", "upstream", "fs"))
        d.record(audit_row())
    assert [row[4] for row in pool.written] == ["fs"]
    assert len(pool.audit) == 1


async def test_a_batch_that_fails_is_retried_whole_and_chained_once():
    pool = FakePool()
    d = await started(pool)
    pool.down = True
    d.record(audit_row("a"))
    async with anyio.create_task_group() as tg:
        tg.start_soon(d.write_forever)
        await anyio.sleep(0.05)
        assert pool.audit == []
        pool.down = False
        with anyio.fail_after(3):
            while len(d.queue):
                await anyio.sleep(0.05)
        tg.cancel_scope.cancel()
    assert check_chain(pool.audit) == 1


async def test_a_started_row_is_saved_at_once_outside_the_chain():
    pool = FakePool()
    d = await started(pool)
    row = audit_row()
    row.call_id = uuid.uuid4()
    await d.save_started(row.started())
    (saved,) = pool.started
    assert saved[5] == "started" and saved[-2:] == (None, None)  # no prev_hash, no row_hash
    assert pool.locks == []  # never waits for the chain's lock
