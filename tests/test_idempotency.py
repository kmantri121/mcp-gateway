"""Idempotency keys: reading the key, what it covers, and saving and replaying an answer.
How the gateway uses them is tested in test_permissions.py; the SQL, in the system tests."""

from datetime import datetime, timedelta, timezone

import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent

from gateway.idempotency import BadKey, key_from_meta, read_claim, replay, request_hash, to_saved


def test_the_key_is_read_from_meta():
    assert key_from_meta(None) is None
    assert key_from_meta({"other": 1}) is None
    assert key_from_meta({"idempotency-key": "add-note-7f3a"}) == "add-note-7f3a"
    for bad in ["", "x" * 256, 7, ["k"]]:
        with pytest.raises(BadKey):
            key_from_meta({"idempotency-key": bad})


def test_the_hash_covers_the_tool_and_the_arguments():
    base = request_hash("notes__add_note", {"text": "hi", "tags": ["a"]})
    assert request_hash("notes__add_note", {"tags": ["a"], "text": "hi"}) == base  # key order doesn't matter
    assert request_hash("notes__add_note", {"text": "hi!", "tags": ["a"]}) != base
    assert request_hash("fs__write_file", {"text": "hi", "tags": ["a"]}) != base


def test_an_answer_is_replayed_exactly():
    result = CallToolResult(content=[TextContent(type="text", text="ok")], structured_content={"id": 4})
    assert replay(to_saved(result)).model_dump() == result.model_dump()
    with pytest.raises(MCPError, match="bad") as raised:
        replay(to_saved(error=MCPError(code=-32602, message="bad")))
    assert raised.value.error.code == -32602


def row(status="running", age_seconds=1, hash_=b"h" * 32):
    return {"request_hash": hash_, "call_id": "c1", "status": status, "result": None,
            "created_at": datetime.now(timezone.utc) - timedelta(seconds=age_seconds)}


def test_a_call_running_past_every_time_limit_counts_as_unknown():
    assert read_claim(row(age_seconds=10), b"h" * 32).state == "running"
    assert read_claim(row(age_seconds=120), b"h" * 32).state == "unknown"
    assert read_claim(row(), b"x" * 32).state == "mismatch"
