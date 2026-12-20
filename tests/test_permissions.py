"""Permission rules: the decision itself, and how the gateway applies it to listing and calling
tools. No Docker: upstreams are fakes."""

import logging
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import anyio
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolRequestParams, CallToolResult, TextContent, Tool, ToolAnnotations
from prometheus_client import REGISTRY, generate_latest

from gateway import server
from gateway.audit import AuditRow
from gateway.idempotency import read_claim
from gateway.auth import ApiKey
from gateway.db import Database
from gateway.permissions import Permissions, Rule
from gateway.ratelimits import Buckets, Limit, Limits
from gateway.upstreams import OutcomeUnknown, UpstreamConfig, Upstreams, UpstreamUnavailable

pytestmark = pytest.mark.anyio

BOT, OTHER_BOT = 1, 2

SEARCH = Tool(name="search_notes", input_schema={"type": "object"},
              annotations=ToolAnnotations(read_only_hint=True))
ADD = Tool(name="add_note", input_schema={"type": "object"},
           annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
DELETE = Tool(name="delete_note", input_schema={"type": "object"},
              annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True))
UNLABELLED = Tool(name="mystery", input_schema={"type": "object"})


def allowed(rules, tool, agent=BOT, upstream="notes"):
    return Permissions(rules).decide(agent, upstream, tool).allowed


# --- the decision -------------------------------------------------------------------------

def test_with_no_rules_only_read_only_tools_are_allowed():
    assert allowed([], SEARCH)
    assert not allowed([], ADD)
    assert not allowed([], DELETE)


def test_a_tool_without_labels_counts_as_not_read_only():
    assert not allowed([], UNLABELLED)
    hint_missing = Tool(name="x", input_schema={"type": "object"}, annotations=ToolAnnotations(title="X"))
    assert not allowed([], hint_missing)


def test_an_allow_rule_opens_one_tool_or_a_whole_upstream():
    assert allowed([Rule(BOT, "notes", "add_note", "allow")], ADD)
    assert not allowed([Rule(BOT, "notes", "add_note", "allow")], DELETE)
    assert allowed([Rule(BOT, "notes", None, "allow")], DELETE)


def test_a_deny_rule_beats_the_read_only_label():
    # A server can mislabel its own tools; the database has the final say.
    assert not allowed([Rule(BOT, "notes", "search_notes", "deny")], SEARCH)
    assert not allowed([Rule(BOT, "notes", None, "deny")], SEARCH)


@pytest.mark.parametrize("rules", [
    [Rule(BOT, "notes", None, "allow"), Rule(BOT, "notes", "delete_note", "deny")],
    [Rule(BOT, "notes", None, "deny"), Rule(BOT, "notes", "delete_note", "allow")],
])
def test_deny_beats_allow_whichever_is_more_specific(rules):
    assert not allowed(rules, DELETE)


def test_rules_belong_to_one_agent_and_one_upstream():
    rules = [Rule(BOT, "notes", None, "allow")]
    assert not allowed(rules, ADD, agent=OTHER_BOT)
    assert not allowed(rules, ADD, upstream="fs")


def test_the_reason_says_why():
    p = Permissions([Rule(BOT, "notes", "delete_note", "deny")])
    assert p.decide(BOT, "notes", DELETE).reason == "denied by a rule"
    assert p.decide(BOT, "notes", SEARCH).reason == "read-only, allowed by default"
    assert p.decide(BOT, "notes", ADD).reason == "not labelled read-only, and no rule allows it"


# --- the gateway applying it --------------------------------------------------------------

class FakeClient:
    def __init__(self):
        self.calls = []
        self.steps = []  # "started" rows saved and calls sent, in order
        self.error: Exception | None = None  # raise this instead of answering
        self.answer_error = False  # answer with a tool error

    async def call_tool(self, name, arguments):
        self.calls.append(name)
        self.steps.append(f"sent {name}")
        if self.error:
            raise self.error
        return CallToolResult(is_error=self.answer_error, content=[TextContent(type="text", text=f"ran {name}")])


@pytest.fixture
def notes(monkeypatch, fake_redis):
    """The gateway with one connected notes upstream and a fake Redis; returns the fake connection."""
    gw = Upstreams([UpstreamConfig("notes", "http://notes/mcp")])
    upstream, client = gw._by_name["notes"], FakeClient()
    upstream.client = client
    upstream.tools = {t.name: t for t in (SEARCH, ADD, DELETE)}
    upstream._lost = anyio.Event()
    upstream._ready.set()
    monkeypatch.setattr(server, "upstreams", gw)
    db = Database()
    db.upstream_ids = {"notes": 7}
    db.started_rows, db.started_fails = [], False
    db.idem = {}  # the idempotency_keys table: (agent_id, key) -> row

    async def save_started(row, key=None, request_hash=None):  # the transaction that waits on PostgreSQL
        if db.started_fails:
            raise ConnectionRefusedError("database down")
        if key is not None:
            if (row.agent_id, key) in db.idem:
                return read_claim(db.idem[(row.agent_id, key)], request_hash)
            db.idem[(row.agent_id, key)] = {"request_hash": request_hash, "call_id": row.call_id, "status": "running",
                                            "result": None, "created_at": datetime.now(timezone.utc)}
        db.started_rows.append(row)
        client.steps.append(f"started {row.tool_name}")

    async def key_claim(agent_id, key, request_hash):
        row = db.idem.get((agent_id, key))
        return None if row is None else read_claim(row, request_hash)

    async def finish_key(agent_id, key, call_id, status, saved):
        row = db.idem.get((agent_id, key))
        if row and row["call_id"] == call_id:
            row.update(status=status, result=saved)

    async def release_key(agent_id, key, call_id):
        if db.idem.get((agent_id, key), {}).get("call_id") == call_id:
            del db.idem[(agent_id, key)]

    db.save_started, db.key_claim, db.finish_key, db.release_key = save_started, key_claim, finish_key, release_key
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "buckets", Buckets(client=fake_redis))
    return client


def audited() -> list:
    """The full audit rows waiting in the gateway's queue (no writer runs in these tests)."""
    return [row for row in server.db.queue.peek(100) if isinstance(row, AuditRow)]


def as_agent(agent_id):
    return SimpleNamespace(request=SimpleNamespace(state=SimpleNamespace(
        api_key=ApiKey(key_id=1, label="gw_test0", agent_id=agent_id, agent=f"bot-{agent_id}"))))


def set_rules(*rules):
    server.db.permissions = Permissions(rules)
    server.db._loaded_at = time.monotonic()  # a fresh copy of the settings


async def test_each_agent_sees_only_the_tools_it_may_use(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    listed = await server.list_tools(as_agent(BOT), None)
    assert [t.name for t in listed.tools] == ["notes__search_notes", "notes__add_note"]
    listed = await server.list_tools(as_agent(OTHER_BOT), None)
    assert [t.name for t in listed.tools] == ["notes__search_notes"]


async def test_no_caller_sees_nothing(notes):
    set_rules()
    assert (await server.list_tools(None, None)).tools == []


async def test_a_denied_call_looks_unknown_is_never_sent_and_the_reason_is_logged(notes, caplog):
    set_rules()
    with caplog.at_level(logging.WARNING), pytest.raises(MCPError, match="Unknown tool: notes__delete_note"):
        await server.call_tool(as_agent(BOT), CallToolRequestParams(name="notes__delete_note", arguments={}))
    assert notes.calls == []
    assert "refused notes__delete_note for bot-1 (gw_test0): not labelled read-only" in caplog.text


async def test_an_allowed_call_goes_through(notes):
    set_rules(Rule(BOT, "notes", "delete_note", "allow"))
    result = await server.call_tool(as_agent(BOT), CallToolRequestParams(name="notes__delete_note", arguments={}))
    assert not result.is_error and notes.calls == ["delete_note"]


async def test_a_call_with_no_caller_is_refused(notes):
    set_rules(Rule(BOT, "notes", None, "allow"))
    with pytest.raises(MCPError, match="Unknown tool"):
        await server.call_tool(None, CallToolRequestParams(name="notes__search_notes", arguments={}))
    assert notes.calls == []


# --- rate limits on the call path ---------------------------------------------------------

async def test_an_allowed_call_takes_tokens_with_its_limits(notes, fake_redis):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    server.db.limits = Limits([Limit(BOT, "notes", "add_note", 5)], default_overall=120, default_per_tool=60)
    await server.call_tool(as_agent(BOT), CallToolRequestParams(name="notes__add_note", arguments={}))
    assert fake_redis.calls == [(["rl:{1}", "rl:{1}:notes:add_note"], [120, 5])]
    assert notes.calls == ["add_note"]


async def test_a_limited_call_is_not_sent_and_says_how_long_to_wait(notes, fake_redis, caplog):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    fake_redis.answer = [2, 3500]  # the tool's bucket is empty; a token in 3.5 seconds
    with caplog.at_level(logging.WARNING):
        result = await server.call_tool(as_agent(BOT), CallToolRequestParams(name="notes__add_note", arguments={}))
    # A tool error, so the agent's model reads it; the wait is rounded up.
    assert result.is_error
    assert result.content[0].text == "Rate limited: too many calls to notes__add_note. Try again in 4 seconds."
    assert result.structured_content == {"error": "rate_limited", "limit": "tool", "retry_after_seconds": 4}
    assert notes.calls == []
    assert "rate-limited notes__add_note for bot-1 (gw_test0): tool limit, retry in 4s" in caplog.text


async def test_the_overall_limit_says_so(notes, fake_redis):
    set_rules()
    fake_redis.answer = [1, 900]
    result = await server.call_tool(as_agent(BOT), CallToolRequestParams(name="notes__search_notes", arguments={}))
    assert result.content[0].text == "Rate limited: too many calls in total. Try again in 1 second."
    assert result.structured_content["limit"] == "overall"


async def test_a_denied_call_spends_no_token(notes, fake_redis):
    set_rules()
    with pytest.raises(MCPError, match="Unknown tool"):
        await server.call_tool(as_agent(BOT), CallToolRequestParams(name="notes__delete_note", arguments={}))
    assert fake_redis.calls == []


async def test_a_call_to_a_down_upstream_spends_no_token(notes, fake_redis):
    set_rules()
    server.upstreams._by_name["notes"].client = None  # down: the call is never sent
    result = await server.call_tool(as_agent(BOT), CallToolRequestParams(name="notes__search_notes", arguments={}))
    assert result.is_error and "unavailable" in result.content[0].text
    assert fake_redis.calls == []


async def test_redis_down_lets_the_call_through(notes, fake_redis):
    set_rules()
    fake_redis.error = ConnectionError("Connection refused")
    result = await server.call_tool(as_agent(BOT), CallToolRequestParams(name="notes__search_notes", arguments={}))
    assert not result.is_error and notes.calls == ["search_notes"]


# --- the audit log on the call path -------------------------------------------------------

def call(name, arguments=None, agent=BOT, key=None):
    meta = None if key is None else {"idempotency-key": key}
    return server.call_tool(as_agent(agent), CallToolRequestParams(name=name, arguments=arguments or {}, _meta=meta))


async def test_a_read_only_call_is_audited_after_it_runs_with_no_started_row(notes):
    set_rules()
    await call("notes__search_notes", {"query": "milk"})
    assert server.db.started_rows == []
    (row,) = audited()
    assert (row.agent_id, row.api_key_id, row.tool_name, row.upstream_id) == (BOT, 1, "notes__search_notes", 7)
    assert (row.decision, row.result, row.reason, row.call_id) == ("allowed", "ok", None, None)
    assert row.arguments == {"query": "milk"} and row.latency_ms >= 0


async def test_a_write_is_sent_only_after_its_started_row_is_saved(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    await call("notes__add_note", {"text": "hi"})
    assert notes.steps == ["started notes__add_note", "sent add_note"]
    (started,) = server.db.started_rows
    (row,) = audited()
    assert started.decision == "started" and started.result is None
    assert started.call_id is not None and started.call_id == row.call_id  # the two rows are linked
    assert (row.decision, row.result) == ("allowed", "ok")


async def test_an_unlabelled_tool_counts_as_a_write(notes):
    server.upstreams._by_name["notes"].tools["mystery"] = UNLABELLED
    set_rules(Rule(BOT, "notes", "mystery", "allow"))
    await call("notes__mystery")
    assert notes.steps == ["started notes__mystery", "sent mystery"]


async def test_a_write_whose_started_row_cant_be_saved_is_not_sent(notes, caplog):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    server.db.started_fails = True
    result = await call("notes__add_note")
    assert result.is_error and "couldn't record this call, so it was not sent" in result.content[0].text
    assert notes.calls == []
    (row,) = audited()
    assert (row.decision, row.reason) == ("denied", "couldn't save the started row; not sent")


async def test_a_read_is_not_held_up_by_the_database(notes):
    set_rules()
    server.db.started_fails = True
    result = await call("notes__search_notes")
    assert not result.is_error and notes.calls == ["search_notes"]


async def test_a_denied_call_is_audited_with_the_real_reason(notes):
    set_rules()
    with pytest.raises(MCPError):
        await call("notes__delete_note")
    (row,) = audited()
    assert (row.decision, row.result) == ("denied", None)
    assert row.reason == "not labelled read-only, and no rule allows it"
    assert server.db.started_rows == []


async def test_an_unknown_tool_is_audited_as_denied(notes):
    set_rules()
    with pytest.raises(MCPError):
        await call("nope__thing")
    (row,) = audited()
    assert (row.decision, row.reason, row.upstream_id) == ("denied", "unknown tool", None)


async def test_a_rate_limited_call_is_audited_and_saves_no_started_row(notes, fake_redis):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    fake_redis.answer = [2, 3500]
    await call("notes__add_note")
    assert server.db.started_rows == []
    (row,) = audited()
    assert (row.decision, row.result, row.reason) == ("rate_limited", None, "tool limit, retry in 4s")


@pytest.mark.parametrize(("error", "answer_error", "result"), [
    (None, True, "tool_error"),  # the tool ran and reported a failure
    (OutcomeUnknown("Lost the connection. The call may or may not have run."), False, "unknown"),
    (MCPError(code=-32602, message="bad arguments"), False, "tool_error"),  # the upstream's own error answer
])
async def test_each_outcome_is_recorded(notes, error, answer_error, result):
    set_rules()
    notes.error, notes.answer_error = error, answer_error
    try:
        answer = await call("notes__search_notes")
        assert answer.is_error  # the agent always hears about it
    except MCPError:
        assert isinstance(error, MCPError)
    (row,) = audited()
    assert (row.decision, row.result) == ("allowed", result)


async def test_a_down_upstream_is_audited_as_not_sent(notes):
    set_rules()
    server.upstreams._by_name["notes"].client = None
    await call("notes__search_notes")
    (row,) = audited()
    assert (row.decision, row.reason) == ("denied", "upstream unavailable; not sent")


async def test_a_refused_call_is_audited(notes):
    set_rules()
    server.db._loaded_at = time.monotonic() - 600  # settings too old: fail closed
    await call("notes__search_notes")
    (row,) = audited()
    assert (row.decision, row.reason) == ("denied", "gateway: its settings are more than 5 minutes old")


async def test_secrets_never_reach_the_audit_row(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    await call("notes__add_note", {"text": "key gw_" + "a" * 43 + " here", "api_key": "hunter2"})
    (row,) = audited()
    assert row.arguments == {"text": "key [redacted] here", "api_key": "[redacted]"}
    assert server.db.started_rows[0].arguments == row.arguments


# --- idempotency keys ---------------------------------------------------------------------

async def test_a_retry_with_the_same_key_gets_the_first_answer_and_is_not_sent(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    first = await call("notes__add_note", {"text": "hi"}, key="k1")
    again = await call("notes__add_note", {"text": "hi"}, key="k1")
    assert notes.calls == ["add_note"]  # sent once
    assert again.model_dump() == first.model_dump()
    full = [r for r in audited()]
    assert [r.decision for r in full] == ["allowed", "allowed"]
    assert "saved result; not sent again" in full[1].reason and full[1].call_id is None
    assert len(server.db.started_rows) == 1  # the retry saved no started row


async def test_without_a_key_every_call_is_sent(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    await call("notes__add_note", {"text": "hi"})
    await call("notes__add_note", {"text": "hi"})
    assert notes.calls == ["add_note", "add_note"]


async def test_keys_belong_to_one_agent(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"), Rule(OTHER_BOT, "notes", "add_note", "allow"))
    await call("notes__add_note", {"text": "hi"}, key="k1")
    await call("notes__add_note", {"text": "hi"}, agent=OTHER_BOT, key="k1")
    assert notes.calls == ["add_note", "add_note"]


async def test_reads_ignore_keys(notes):
    set_rules()
    await call("notes__search_notes", {"query": "x"}, key="k1")
    await call("notes__search_notes", {"query": "x"}, key="k1")
    assert notes.calls == ["search_notes", "search_notes"] and server.db.idem == {}


async def test_the_same_key_for_a_different_call_is_refused(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    await call("notes__add_note", {"text": "hi"}, key="k1")
    other = await call("notes__add_note", {"text": "bye"}, key="k1")
    assert other.is_error and other.structured_content == {"error": "idempotency_key_reused"}
    assert notes.calls == ["add_note"]


def fail_once(notes, error, monkeypatch):
    """The upstream's next call ends with this error, as gateway/upstreams.py would raise it."""
    upstream = server.upstreams._by_name["notes"]
    original = upstream.call_tool

    async def failing(name, arguments):
        notes.calls.append(name)
        monkeypatch.setattr(upstream, "call_tool", original)
        raise error

    monkeypatch.setattr(upstream, "call_tool", failing)


async def test_a_retry_after_an_unknown_outcome_is_refused_not_resent(notes, monkeypatch):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    fail_once(notes, OutcomeUnknown("Lost the connection. The call may or may not have run."), monkeypatch)
    await call("notes__add_note", {"text": "hi"}, key="k1")
    retry = await call("notes__add_note", {"text": "hi"}, key="k1")
    assert retry.structured_content == {"error": "outcome_unknown"} and "may or may not have run" in retry.content[0].text
    assert notes.calls == ["add_note"]


async def test_a_retry_after_the_call_did_not_run_is_sent(notes, monkeypatch):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    fail_once(notes, UpstreamUnavailable("Upstream 'notes' is unavailable. The call did not run."), monkeypatch)
    await call("notes__add_note", {"text": "hi"}, key="k1")
    retry = await call("notes__add_note", {"text": "hi"}, key="k1")
    assert not retry.is_error and notes.calls == ["add_note", "add_note"]


async def test_a_saved_error_is_given_again(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    notes.error = MCPError(code=-32602, message="text is required")
    for _ in range(2):
        with pytest.raises(MCPError, match="text is required"):
            await call("notes__add_note", {}, key="k1")
    assert notes.calls == ["add_note"]


async def test_a_retry_waits_for_the_first_call_and_shares_its_answer(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    release = anyio.Event()
    original = notes.call_tool

    async def slow(name, arguments):
        await release.wait()
        return await original(name, arguments)

    notes.call_tool = slow
    answers = []

    async def one():
        answers.append(await call("notes__add_note", {"text": "hi"}, key="k1"))

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(one)
            await anyio.sleep(0.05)  # the first holds the key
            tg.start_soon(one)
            await anyio.sleep(0.3)  # the retry is waiting
            release.set()
    assert notes.calls == ["add_note"]
    assert answers[0].model_dump() == answers[1].model_dump()


async def test_a_call_left_running_by_a_crash_counts_as_unknown(notes):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    await call("notes__add_note", {"text": "hi"}, key="k1")
    row = server.db.idem[(BOT, "k1")]
    row.update(status="running", result=None, created_at=datetime.now(timezone.utc) - timedelta(minutes=5))
    retry = await call("notes__add_note", {"text": "hi"}, key="k1")
    assert retry.structured_content == {"error": "outcome_unknown"} and notes.calls == ["add_note"]


@pytest.mark.parametrize("bad", ["", "x" * 256, 42, "a\x00b"])
async def test_a_bad_key_is_refused_before_anything_is_sent(notes, bad):
    set_rules(Rule(BOT, "notes", "add_note", "allow"))
    result = await call("notes__add_note", {"text": "hi"}, key=bad)
    assert result.structured_content == {"error": "invalid_idempotency_key"} and notes.calls == []


# --- metrics --------------------------------------------------------------------------------


def calls_counted(upstream, tool, outcome):
    return REGISTRY.get_sample_value("gateway_tool_calls_total",
                                     {"upstream": upstream, "tool": tool, "outcome": outcome}) or 0


async def test_every_call_is_counted_with_its_outcome(notes, fake_redis):
    set_rules()
    before = (calls_counted("notes", "search_notes", "ok"), calls_counted("notes", "delete_note", "denied"),
              calls_counted("notes", "search_notes", "rate_limited"),
              REGISTRY.get_sample_value("gateway_tool_call_duration_seconds_count", {"upstream": "notes"}) or 0)
    await call("notes__search_notes", {"query": "milk"})
    with pytest.raises(MCPError):
        await call("notes__delete_note", {"note_id": 1})  # not allowed: no rule for a destructive tool
    fake_redis.answer = [1, 900]
    await call("notes__search_notes", {"query": "milk"})  # rate limited
    after = (calls_counted("notes", "search_notes", "ok"), calls_counted("notes", "delete_note", "denied"),
             calls_counted("notes", "search_notes", "rate_limited"),
             REGISTRY.get_sample_value("gateway_tool_call_duration_seconds_count", {"upstream": "notes"}))
    assert [a - b for a, b in zip(after, before)] == [1, 1, 1, 1]  # only the call that ran is timed


async def test_made_up_tool_names_dont_become_labels(notes):
    set_rules()
    before = calls_counted("unknown", "unknown", "denied")
    for name in ("notes__no_such_tool", "nope__x", "random-name"):
        with pytest.raises(MCPError):
            await call(name)
    assert calls_counted("unknown", "unknown", "denied") - before == 3
    labels = {s.labels.get("tool") for m in REGISTRY.collect() if m.name == "gateway_tool_calls" for s in m.samples}
    assert not labels & {"no_such_tool", "x", "random-name"}


async def test_the_live_state_is_read_when_prometheus_asks(notes, fake_redis):
    text = generate_latest(REGISTRY).decode()
    assert 'gateway_upstream_up{upstream="notes"} 1.0' in text
    assert "gateway_audit_queue_rows" in text and "gateway_redis_up" in text and "gateway_database_up" in text
