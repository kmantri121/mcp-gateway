"""Audit rows: what goes into audit_log for each call, with secrets blanked, and the hash chain.

Every call an agent makes gets one full row: allowed (with its result), denied, or rate
limited. A call to a tool that isn't read-only also gets a "started" row first, saved before
the call is sent (gateway/server.py), so a sudden kill can't lose the record of a change.

Arguments are stored, but not secrets and not bulk data:
- a value whose field name sounds secret (password, api_key, ...) becomes "[redacted]";
- anything shaped like a key (our gw_ keys, "Bearer ...", a private key block) is cut out of
  any text it appears in, so a key pasted into a note is blanked too;
- text over 1 KB becomes its size and SHA-256, which proves what was sent without keeping it.

The hash chain: each full row stores the previous full row's hash (prev_hash) and its own
(row_hash), a SHA-256 of prev_hash and the row's fields. Editing or deleting a row breaks
every hash after it, which `admin verify-audit` finds. The first row's prev_hash is 32 zero
bytes. Rows join the chain in gateway/db.py, a batch at a time, under a database lock.
"""

import hashlib
import json
import math
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

REDACTED = "[redacted]"
MAX_TEXT_BYTES = 1024
MAX_NAME_CHARS = 200  # a tool name or reason longer than this is cut, so one call can't bloat the log
FIRST_PREV_HASH = bytes(32)

# Matched anywhere in a field name, after lowercasing and turning "-" into "_": db_password,
# X-Api-Key, refresh_token. A harmless field like max_tokens is blanked too; that's the safe way round.
_SECRET_NAME = re.compile(r"pass(word|wd)?|pwd|secret|token|api_?key|authorization|credential|private_?key|cookie")

# Shapes of keys, cut out wherever they appear in text.
_SECRET_VALUES = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)"  # a PEM private key
    r"|\bgw_[A-Za-z0-9_-]{20,}"  # our own API keys
    r"|\bBearer\s+[A-Za-z0-9._~+/=-]{8,}",  # an HTTP Authorization value
    re.DOTALL | re.IGNORECASE,
)


def _clean_text(text: str) -> str:
    # PostgreSQL can't store the NUL character in text or jsonb; one would make the whole batch
    # fail on every retry.
    return text.replace("\x00", "")


def _redact_text(text: str) -> str:
    text = _SECRET_VALUES.sub(REDACTED, _clean_text(text))
    size = len(text.encode())
    if size > MAX_TEXT_BYTES:
        return f"<{size} bytes, sha256 {hashlib.sha256(text.encode()).hexdigest()}>"
    return text


def _secret_name(name: str) -> bool:
    return bool(_SECRET_NAME.search(name.lower().replace("-", "_")))


def redact(value):
    """A copy of a call's arguments that's safe to store."""
    if isinstance(value, dict):
        return {_clean_text(str(k)): REDACTED if _secret_name(str(k)) else redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, float):
        # JSON has no NaN or Infinity and PostgreSQL refuses them, so store them as text. A whole
        # float this large comes back from PostgreSQL as an integer, so store it as one now, or
        # the hash check would see a different value.
        if not math.isfinite(value):
            return str(value)
        if value.is_integer() and abs(value) >= 1e16:
            return int(value)
    return value


def _short(text: str | None) -> str | None:
    return None if text is None else _clean_text(text)[:MAX_NAME_CHARS]


@dataclass
class AuditRow:
    """One row of audit_log. Built as the call goes; written when it ends."""
    tool_name: str  # as the agent sent it, e.g. fs__write_file
    agent_id: int | None = None
    api_key_id: int | None = None
    arguments: dict | None = None  # already redacted
    upstream_id: int | None = None
    decision: str | None = None  # started, allowed, denied, or rate_limited; None until decided
    result: str | None = None  # for allowed calls: ok, tool_error, unavailable, or unknown
    reason: str | None = None
    latency_ms: int | None = None
    call_id: uuid.UUID | None = None  # set for calls that get a "started" row
    at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    _began: float = field(default_factory=time.monotonic, repr=False)
    sent: bool = field(default=False, repr=False)  # passed every check and went to the upstream (not stored)

    def __post_init__(self):
        self.tool_name = _short(self.tool_name)

    def finish(self, decision: str, result: str | None = None, reason: str | None = None) -> "AuditRow":
        self.decision, self.result, self.reason = decision, result, _short(reason)
        if result is not None:
            self.latency_ms = round((time.monotonic() - self._began) * 1000)
        return self

    def started(self) -> "AuditRow":
        """The "started" row for this call: same call, no outcome yet, outside the chain."""
        return AuditRow(self.tool_name, self.agent_id, self.api_key_id, self.arguments, self.upstream_id,
                        decision="started", call_id=self.call_id, at=self.at)

    def fields(self) -> tuple:
        """The columns, in the order of the INSERT in gateway/db.py (both hashes go after these)."""
        arguments = None if self.arguments is None else canonical(self.arguments)
        return (self.at, self.agent_id, self.api_key_id, self.tool_name, self.upstream_id, self.decision,
                self.result, self.reason, self.latency_ms, arguments, self.call_id)


def canonical(value) -> str:
    """One exact JSON text for a value: keys sorted, no spaces, so the hash is repeatable."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)


def chain_hash(prev_hash: bytes, at: datetime, agent_id, api_key_id, tool_name, upstream_id, decision,
               result, reason, latency_ms, arguments, call_id) -> bytes:
    """SHA-256 of the previous row's hash and this row's fields.

    The same function checks the chain in `admin verify-audit`, from the values PostgreSQL
    returns. So time is whole microseconds (what PostgreSQL keeps), and arguments, which
    PostgreSQL stores in its own format, are reread and written out canonically.
    """
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    fields = [prev_hash.hex(), (at - _EPOCH) // _MICROSECOND, agent_id, api_key_id, tool_name, upstream_id,
              decision, result, reason, latency_ms, arguments, None if call_id is None else str(call_id)]
    return hashlib.sha256(canonical(fields).encode()).digest()

