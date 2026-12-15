"""Gateway routing, naming, and retry rules, using a fake upstream connection. No Docker."""

import anyio
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, CallToolResult, ListToolsResult, TextContent, Tool

from gateway import upstreams
from gateway.upstreams import OutcomeUnknown, Upstream, UpstreamConfig, Upstreams, UpstreamUnavailable, _session_expired

pytestmark = pytest.mark.anyio


class FakeClient:
    """Stands in for an upstream connection. Each call uses the next behaviour:
    an exception to raise, "hang" to never answer, or nothing to succeed."""

    def __init__(self, *behaviours, check_fails=False, tool_names=("search_notes",), page_size=None):
        self.behaviours = list(behaviours)
        self.page_size = page_size  # None: the whole list in one page
        self.calls = []
        self.checks = 0
        self.check_fails = check_fails
        self.tool_names = list(tool_names)  # what the server lists right now

    async def list_tools(self, cursor=None, cache_mode="use"):
        assert cache_mode == "bypass"  # a cached list would prove nothing about the server
        self.checks += 1
        if self.check_fails:
            raise ConnectionError("no answer")
        size = self.page_size or len(self.tool_names) or 1
        start = int(cursor or 0)
        end = start + size
        more = end < len(self.tool_names)
        return ListToolsResult(
            tools=[tool(n) for n in self.tool_names[start:end]], next_cursor=str(end) if more else None
        )

    async def call_tool(self, name, arguments):
        self.calls.append(name)
        behaviour = self.behaviours.pop(0) if self.behaviours else None
        if isinstance(behaviour, BaseException):
            raise behaviour
        if behaviour == "hang":
            await anyio.sleep_forever()
        return CallToolResult(content=[TextContent(type="text", text=f"ran {name}")])


def tool(name):
    return Tool(name=name, input_schema={"type": "object"})


def connect(upstream, client, tool_names=("search_notes",)):
    """Do what Upstream.run() does once a connection is open."""
    upstream.client = client
    upstream.tools = {n: tool(n) for n in tool_names}
    upstream._lost = anyio.Event()
    upstream._ready.set()


def connected_upstream(client, name="notes", tool_names=("search_notes",)):
    upstream = Upstream(UpstreamConfig(name, f"http://{name}/mcp"))
    connect(upstream, client, tool_names)
    return upstream


# --- telling an expired session apart from a timeout --------------------------------------

@pytest.mark.parametrize(
    ("code", "message", "expired"),
    [
        (-32001, "Session not found", True),  # what Supergateway sends
        (-32600, "Session terminated", True),  # what the SDK reports for a bare 404
        (-32001, "Request 'tools/call' timed out", False),  # same code, but a timeout
        (CONNECTION_CLOSED, "Connection closed", False),
        (-32602, "Unknown tool: x", False),
    ],
)
def test_session_expired_needs_the_code_and_the_word_session(code, message, expired):
    assert _session_expired(MCPError(code=code, message=message)) is expired


# --- retry rules ---------------------------------------------------------------------------

async def test_expired_session_reconnects_and_retries_once():
    old = FakeClient(MCPError(code=-32001, message="Session not found"))
    new = FakeClient()
    upstream = connected_upstream(old)

    async def reconnect():  # plays the part of run(): notice the drop, open a new connection
        await upstream._lost.wait()
        connect(upstream, new)

    async with anyio.create_task_group() as tg:
        tg.start_soon(reconnect)
        result = await upstream.call_tool("search_notes", {})

    assert not result.is_error
    assert (old.calls, new.calls) == (["search_notes"], ["search_notes"])


async def test_expired_session_without_a_reconnect_reports_unavailable(monkeypatch):
    monkeypatch.setattr(upstreams, "RECONNECT_WAIT_SECONDS", 0.05)
    client = FakeClient(MCPError(code=-32001, message="Session not found"))
    upstream = connected_upstream(client)
    with pytest.raises(UpstreamUnavailable, match="did not run"):
        await upstream.call_tool("search_notes", {})
    assert client.calls == ["search_notes"]
    assert upstream.client is None  # marked down


async def test_our_timeout_is_never_retried(monkeypatch):
    monkeypatch.setattr(upstreams, "CALL_TIMEOUT_SECONDS", 0.05)
    client = FakeClient("hang")
    upstream = connected_upstream(client)
    with pytest.raises(OutcomeUnknown, match="may or may not have run"):
        await upstream.call_tool("search_notes", {})
    assert client.calls == ["search_notes"]
    assert upstream.client is client  # a slow answer doesn't mean the connection is dead


async def test_sdk_timeout_with_code_32001_is_not_mistaken_for_an_expired_session():
    client = FakeClient(MCPError(code=-32001, message="Request 'tools/call' timed out"))
    upstream = connected_upstream(client)
    with pytest.raises(MCPError, match="timed out"):
        await upstream.call_tool("search_notes", {})
    assert client.calls == ["search_notes"]  # not retried


@pytest.mark.parametrize(
    "failure",
    [MCPError(code=CONNECTION_CLOSED, message="Connection closed"), RuntimeError("socket reset mid-call")],
)
async def test_connection_lost_mid_call_is_unknown_and_not_retried(failure):
    client = FakeClient(failure)
    upstream = connected_upstream(client)
    with pytest.raises(OutcomeUnknown, match="may or may not have run"):
        await upstream.call_tool("search_notes", {})
    assert client.calls == ["search_notes"]
    assert upstream.client is None  # dropped, so run() reconnects
    assert upstream._lost.is_set()


async def test_an_ordinary_error_from_the_upstream_passes_through_unchanged():
    client = FakeClient(MCPError(code=-32602, message="Invalid params"))
    upstream = connected_upstream(client)
    with pytest.raises(MCPError, match="Invalid params"):
        await upstream.call_tool("search_notes", {})
    assert upstream.client is client


async def test_a_down_upstream_fails_fast_without_sending():
    upstream = Upstream(UpstreamConfig("notes", "http://notes/mcp"))
    with pytest.raises(UpstreamUnavailable, match="was not sent"):
        await upstream.call_tool("search_notes", {})


# --- the 10-second health check ------------------------------------------------------------

async def test_a_failed_health_check_drops_the_connection(monkeypatch):
    monkeypatch.setattr(upstreams, "HEALTH_CHECK_SECONDS", 0.01)
    client = FakeClient(check_fails=True)
    upstream = connected_upstream(client)
    with anyio.fail_after(1):
        await upstream._watch(client)  # returns, so run() drops this connection and reconnects
    assert client.checks == 1


async def test_a_healthy_upstream_keeps_its_connection(monkeypatch):
    monkeypatch.setattr(upstreams, "HEALTH_CHECK_SECONDS", 0.01)
    client = FakeClient()
    upstream = connected_upstream(client)
    with anyio.move_on_after(0.2):
        await upstream._watch(client)
        pytest.fail("_watch returned while every health check succeeded")
    assert client.checks >= 5


async def test_the_health_check_picks_up_a_changed_tool_list(monkeypatch):
    monkeypatch.setattr(upstreams, "HEALTH_CHECK_SECONDS", 0.01)
    client = FakeClient()
    upstream = connected_upstream(client)
    client.tool_names = ["search_notes", "add_note"]  # the server added a tool
    with anyio.move_on_after(0.1):
        await upstream._watch(client)
    assert sorted(upstream.tools) == ["add_note", "search_notes"]


async def test_the_health_check_reads_every_page(monkeypatch):
    monkeypatch.setattr(upstreams, "HEALTH_CHECK_SECONDS", 0.01)
    client = FakeClient(tool_names=["a", "b", "c", "d", "e"], page_size=2)
    upstream = connected_upstream(client)
    with anyio.move_on_after(0.1):
        await upstream._watch(client)
    assert sorted(upstream.tools) == ["a", "b", "c", "d", "e"]


async def test_a_check_on_a_replaced_connection_changes_nothing(monkeypatch):
    monkeypatch.setattr(upstreams, "HEALTH_CHECK_SECONDS", 0.01)
    old, new = FakeClient(tool_names=["stale"]), FakeClient()
    upstream = connected_upstream(old)
    connect(upstream, new, ["search_notes"])  # run() has already moved on to a new connection
    with anyio.move_on_after(0.1):
        await upstream._watch(old)
    assert list(upstream.tools) == ["search_notes"]


# --- the merged tool list and routing ------------------------------------------------------

def gateway_with(**clients):
    gw = Upstreams([UpstreamConfig(name, f"http://{name}/mcp") for name in clients])
    for name, (client, tool_names) in clients.items():
        if client is not None:
            connect(gw._by_name[name], client, tool_names)
    return gw


def test_tool_names_get_their_upstreams_prefix():
    gw = gateway_with(notes=(FakeClient(), ["search_notes", "add_note"]), fs=(FakeClient(), ["write_file"]))
    assert [t.name for t in gw.list_tools()] == ["notes__search_notes", "notes__add_note", "fs__write_file"]


def test_only_the_name_changes():
    original = Tool(name="write_file", description="Write a file.", input_schema={"type": "object", "required": ["path"]})
    gw = gateway_with(fs=(FakeClient(), []))
    gw._by_name["fs"].tools = {"write_file": original}
    (merged,) = gw.list_tools()
    assert merged.model_dump(exclude={"name"}) == original.model_dump(exclude={"name"})


def test_names_too_long_for_model_apis_are_skipped():
    gw = gateway_with(fs=(FakeClient(), ["ok", "x" * 61]))  # "fs__" + 61 = 65 characters
    assert [t.name for t in gw.list_tools()] == ["fs__ok"]


def test_a_down_upstream_contributes_no_tools():
    gw = gateway_with(notes=(FakeClient(), ["search_notes"]), fs=(None, []))
    assert [t.name for t in gw.list_tools()] == ["notes__search_notes"]
    assert gw.status() == {"notes": "up", "fs": "down"}


async def test_calls_are_routed_by_prefix():
    notes, fs = FakeClient(), FakeClient()
    gw = gateway_with(notes=(notes, ["search_notes"]), fs=(fs, ["write_file"]))
    await gw.call_tool("fs__write_file", {"path": "x"})
    assert (notes.calls, fs.calls) == ([], ["write_file"])


@pytest.mark.parametrize("name", ["nope__thing", "notes__not_listed", "notes", "search_notes", "notes__"])
async def test_unknown_or_unlisted_tools_are_refused_before_any_upstream(name):
    notes = FakeClient()
    gw = gateway_with(notes=(notes, ["search_notes"]))
    with pytest.raises(MCPError, match="Unknown tool"):
        await gw.call_tool(name, {})
    assert notes.calls == []


async def test_a_down_upstreams_call_is_not_sent_and_says_so():
    # gateway/server.py records which failure it was, then turns it into a readable tool error
    # (tested in test_permissions.py).
    gw = gateway_with(notes=(None, []))
    with pytest.raises(UpstreamUnavailable, match="was not sent"):
        await gw.call_tool("notes__search_notes", {})


# --- the upstream list changing while the gateway runs -------------------------------------

def test_apply_adds_removes_and_restarts_on_a_new_url():
    gw = gateway_with(notes=(FakeClient(), ["search_notes"]), fs=(FakeClient(), ["write_file"]))
    notes, fs = gw._by_name["notes"], gw._by_name["fs"]
    gw.apply([
        UpstreamConfig("notes", "http://notes/mcp"),  # unchanged
        UpstreamConfig("fs", "http://new-fs/mcp"),  # new URL
        UpstreamConfig("time", "http://time/mcp"),  # new
    ])
    assert gw._by_name["notes"] is notes and notes.client is not None  # kept its connection
    assert gw._by_name["fs"] is not fs and fs.client is None  # old one stopped
    assert list(gw._by_name) == ["notes", "fs", "time"]
    gw.apply([UpstreamConfig("notes", "http://notes/mcp")])  # fs and time disabled
    assert list(gw._by_name) == ["notes"]
    assert [t.name for t in gw.list_tools()] == ["notes__search_notes"]


async def test_a_stopped_upstream_never_connects():
    upstream = Upstream(UpstreamConfig("notes", "http://127.0.0.1:9/mcp"))
    upstream.stop()
    with anyio.fail_after(1):
        await upstream.run()  # returns at once


async def test_state_changes_are_reported_once_each():
    seen = []
    upstream = Upstream(UpstreamConfig("notes", "http://127.0.0.1:9/mcp"), lambda *a: seen.append(a[:2]))
    with anyio.move_on_after(1.5):  # long enough for two failed connection attempts
        await upstream.run()
    assert seen == [("notes", "down")]
    upstream._report("up", None)
    upstream._report("up", None)
    upstream._report("down", "ping failed")
    assert seen == [("notes", "down"), ("notes", "up"), ("notes", "down")]


# --- tool lists that come in pages -------------------------------------------------------


async def test_every_page_of_the_tool_list_is_read():
    names = [f"tool_{i}" for i in range(7)]
    client = FakeClient(tool_names=names, page_size=3)
    tools = await upstreams.list_all_tools(client, cache_mode="bypass")
    assert [t.name for t in tools] == names
    assert client.checks == 3  # pages of 3, 3, and 1


async def test_a_cursor_sent_twice_is_refused():
    class Looping(FakeClient):
        async def list_tools(self, cursor=None, cache_mode="use"):
            return ListToolsResult(tools=[tool("a")], next_cursor="same")

    with pytest.raises(RuntimeError, match="twice"):
        await upstreams.list_all_tools(Looping(), cache_mode="bypass")


async def test_endless_pages_are_refused(monkeypatch):
    monkeypatch.setattr(upstreams, "MAX_TOOL_PAGES", 5)
    client = FakeClient(tool_names=[f"t{i}" for i in range(50)], page_size=1)
    with pytest.raises(RuntimeError, match="after 5"):
        await upstreams.list_all_tools(client, cache_mode="bypass")


# --- credentials for upstreams --------------------------------------------------------------


def config(auth_env="UPSTREAM_T", auth_header="Authorization"):
    return UpstreamConfig("github", "http://github/mcp", auth_env, auth_header)


def test_no_credential_means_no_extra_headers():
    assert upstreams.auth_headers(UpstreamConfig("notes", "http://notes/mcp")) == {}


def test_authorization_gets_a_bearer_token_and_other_headers_get_the_token_as_is(monkeypatch):
    monkeypatch.setenv("UPSTREAM_T", "abc")
    assert upstreams.auth_headers(config()) == {"Authorization": "Bearer abc"}
    assert upstreams.auth_headers(config(auth_header="X-API-Key")) == {"X-API-Key": "abc"}


@pytest.mark.parametrize("value", [None, "", "   "])
def test_a_missing_or_empty_token_is_named_but_never_shown(monkeypatch, value):
    monkeypatch.delenv("UPSTREAM_T", raising=False)
    if value is not None:
        monkeypatch.setenv("UPSTREAM_T", value)
    with pytest.raises(upstreams.CredentialProblem, match="UPSTREAM_T is not set"):
        upstreams.auth_headers(config())


@pytest.mark.parametrize("name", ["PGPASSWORD", "REDIS_PASSWORD", "upstream_t", "UPSTREAM_", "UPSTREAM_A-B"])
def test_only_upstream_variables_can_be_sent(monkeypatch, name):
    monkeypatch.setenv(name, "the gateway's own password")
    with pytest.raises(upstreams.CredentialProblem, match="must look like"):
        upstreams.auth_headers(config(auth_env=name))


@pytest.mark.parametrize("header", ["Host", "content-type", "Mcp-Session-Id", "Bad Header", "X:Y", ""])
def test_headers_the_connection_needs_or_bad_names_are_refused(monkeypatch, header):
    monkeypatch.setenv("UPSTREAM_T", "abc")
    with pytest.raises(upstreams.CredentialProblem, match="not allowed"):
        upstreams.auth_headers(config(auth_header=header))


async def test_a_401_or_403_is_remembered_and_other_answers_are_not():
    class Response:
        def __init__(self, status_code):
            self.status_code = status_code

    rejected = []
    hook = upstreams._record_rejection(rejected)
    for code in (200, 401, 404, 403, 500):
        await hook(Response(code))
    assert rejected == [401, 403]


def test_changing_an_upstreams_credential_restarts_it():
    gw = Upstreams([config(auth_env="UPSTREAM_OLD")])
    old = gw._by_name["github"]
    gw.apply([config(auth_env="UPSTREAM_OLD")])
    assert gw._by_name["github"] is old  # unchanged: same connection
    gw.apply([config(auth_env="UPSTREAM_NEW")])
    assert gw._by_name["github"] is not old
    assert old._stopped
