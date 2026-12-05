"""Permission rules: the decision itself, and how the gateway applies it to listing and calling
tools. No Docker: upstreams are fakes."""

import logging
import time
from types import SimpleNamespace

import anyio
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolRequestParams, CallToolResult, TextContent, Tool, ToolAnnotations

from gateway import server
from gateway.auth import ApiKey
from gateway.db import Database
from gateway.permissions import Permissions, Rule
from gateway.upstreams import UpstreamConfig, Upstreams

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

    async def call_tool(self, name, arguments):
        self.calls.append(name)
        return CallToolResult(content=[TextContent(type="text", text=f"ran {name}")])


@pytest.fixture
def notes(monkeypatch):
    """The gateway with one connected notes upstream; returns the fake connection."""
    gw = Upstreams([UpstreamConfig("notes", "http://notes/mcp")])
    upstream, client = gw._by_name["notes"], FakeClient()
    upstream.client = client
    upstream.tools = {t.name: t for t in (SEARCH, ADD, DELETE)}
    upstream._lost = anyio.Event()
    upstream._ready.set()
    monkeypatch.setattr(server, "upstreams", gw)
    monkeypatch.setattr(server, "db", Database())
    return client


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
