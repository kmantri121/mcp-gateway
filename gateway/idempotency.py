"""Idempotency keys: a retry of a call is never sent twice, for any upstream.

After a timeout only the upstream knows whether a call ran, so no gateway can make every
server run a call exactly once. What the gateway can do, with no change to the server:

An agent may send a key with a call to a tool that isn't read-only, in the call's _meta:
    {"idempotency-key": "add-note-7f3a"}
and send the same key when it retries. The gateway claims the key in PostgreSQL, in the same
transaction as the call's "started" row (gateway/db.py), so only one copy is ever sent, even
across two gateways. A retry with the same key then:
- waits for the first call if it's still running, and gets its answer;
- gets the first call's saved answer, without being sent again;
- is refused if the first call's outcome is unknown: it may have run, so resending is a guess.
The same key with a different tool or arguments is refused as a mistake. Keys count for 24
hours; a call without a key works as before.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult

from gateway.audit import canonical

META_KEY = "idempotency-key"
MAX_KEY_CHARS = 255
KEEP_HOURS = 24
# A retry waits this long for the first call to finish: the gateway's 30-second limit on a call
# (gateway/upstreams.py), plus a little.
WAIT_SECONDS = 35
POLL_SECONDS = 0.25
# A call still "running" after this has outlived every time limit, so the gateway that sent it
# stopped (a crash). Its outcome is unknown.
STALE_SECONDS = 60


class BadKey(ValueError):
    """The key in _meta isn't usable. Refused before anything is sent."""


def key_from_meta(meta: dict | None) -> str | None:
    value = (meta or {}).get(META_KEY)
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_KEY_CHARS or "\x00" in value:
        raise BadKey(f"The {META_KEY} in _meta must be text of 1 to {MAX_KEY_CHARS} characters.")
    return value


def request_hash(tool_name: str, arguments: dict) -> bytes:
    """What the key was used for: the tool and its arguments, as they were sent (not redacted)."""
    return hashlib.sha256(canonical([tool_name, arguments]).encode()).digest()


@dataclass(frozen=True)
class Claim:
    """What a retry found: the key was already used by another call."""
    state: str  # mismatch, running, done, or unknown
    call_id: str
    saved: dict | None = None  # for done: the answer, as saved by to_saved()


def read_claim(row, hash_: bytes) -> Claim:
    """A key's row, as a retry should treat it."""
    if bytes(row["request_hash"]) != hash_:
        return Claim("mismatch", str(row["call_id"]))
    state = row["status"]
    age = datetime.now(timezone.utc) - row["created_at"]
    if state == "running" and age > timedelta(seconds=STALE_SECONDS):
        state = "unknown"
    saved = row["result"]
    if isinstance(saved, str):  # asyncpg returns jsonb as text
        saved = json.loads(saved)
    return Claim(state, str(row["call_id"]), saved)


def to_saved(result: CallToolResult | None = None, error: MCPError | None = None) -> dict:
    """The answer the agent got, in a form PostgreSQL can keep and replay() can rebuild."""
    if error is not None:
        return {"error": {"code": error.error.code, "message": error.error.message}}
    return {"result": result.model_dump(mode="json", by_alias=True, exclude_none=True)}


def replay(saved: dict) -> CallToolResult:
    """The saved answer again: the same result, or the same error raised."""
    if "error" in saved:
        raise MCPError(code=saved["error"]["code"], message=saved["error"]["message"])
    return CallToolResult.model_validate(saved["result"])
