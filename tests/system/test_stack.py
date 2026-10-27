"""Full-system tests: start a throwaway copy of the whole Docker stack, replay real failures,
then delete it. Run with: uv run pytest -m system  (about 3 minutes)

The copy uses its own Compose project name, volumes, passwords, and gateway port, so the
everyday stack on port 8000 and its data are never touched.
"""

import json
import os
import secrets
import subprocess
import time
import urllib.request
from pathlib import Path

import anyio
import pytest
from mcp import Client

pytestmark = [pytest.mark.system, pytest.mark.anyio]

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "mcp-gateway-test"
PORT = 18000
URL = f"http://127.0.0.1:{PORT}/mcp"
ENV = {
    **os.environ,
    "GATEWAY_PORT": str(PORT),
    "MIGRATOR_DB_PASSWORD": secrets.token_urlsafe(24),
    "GATEWAY_DB_PASSWORD": secrets.token_urlsafe(24),
}


def compose(*args, check=True, env=None):
    return subprocess.run(
        ["docker", "compose", "-p", PROJECT, "--project-directory", str(ROOT), *args],
        env={**ENV, **(env or {})}, capture_output=True, text=True, check=check,
    )


def health():
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as response:
        return json.load(response)["upstreams"]


def wait_for(condition, what, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if condition():
                return
        except OSError:
            pass  # the gateway isn't answering yet
        time.sleep(0.5)
    raise TimeoutError(f"timed out waiting for {what}")


def all_up():
    return health() == {"notes": "up", "fs": "up"}


def migrations_finished():
    # A running container also reports ExitCode 0, so check that it has actually exited.
    state = json.loads(compose("ps", "-a", "migrate", "--format", "json").stdout.splitlines()[0])
    if state["State"] == "exited" and state["ExitCode"] != 0:
        raise RuntimeError("migrations failed:\n" + compose("logs", "migrate").stdout)
    return state["State"] == "exited"


def container_healthy(service):
    return compose("ps", service, "--format", "{{.Health}}").stdout.strip() == "healthy"


@pytest.fixture(scope="module", autouse=True)
def stack():
    compose("down", "-v", "--remove-orphans", check=False)  # leftovers from an aborted run
    try:
        compose("up", "-d", "--build")
        wait_for(all_up, "the gateway to connect to both upstreams", timeout=180)
        wait_for(migrations_finished, "migrations to finish")
        yield
    finally:
        compose("down", "-v", "--remove-orphans", check=False)


def text(result):
    return " ".join(getattr(c, "text", "") for c in result.content)


def sql(statement):
    """Run SQL as the builder login (migrator), inside the database container."""
    return compose("exec", "-T", "postgres", "psql", "-U", "migrator", "-d", "gateway",
                   "-v", "ON_ERROR_STOP=1", "-Atc", statement, check=False)


def sql_as_gateway(statement, password=None):
    """Run SQL as the gateway's login, over the network with its password, like the gateway would."""
    return compose("run", "--rm", "--no-deps", "-T", "-e", "PGPASSWORD", "--entrypoint", "psql", "postgres",
                   "-h", "postgres", "-U", "gateway", "-d", "gateway", "-v", "ON_ERROR_STOP=1", "-Atc", statement,
                   check=False, env={"PGPASSWORD": password or ENV["GATEWAY_DB_PASSWORD"]})


# --- how the stack is exposed --------------------------------------------------------------

def test_only_the_gateway_has_a_published_port():
    published = {}
    for line in compose("ps", "--format", "json").stdout.splitlines():
        service = json.loads(line)
        if service["Service"] != "migrate":  # one-off job, not a long-running service
            published[service["Service"]] = any(p.get("PublishedPort") for p in service.get("Publishers") or [])
    assert published == {"gateway": True, "notes": False, "filesystem": False, "postgres": False}


# --- the gateway on a healthy stack --------------------------------------------------------

async def test_lists_all_17_tools_with_prefixes():
    async with Client(URL) as gw:
        names = [t.name for t in (await gw.list_tools()).tools]
    assert sorted(n for n in names if n.startswith("notes__")) == ["notes__add_note", "notes__delete_note", "notes__search_notes"]
    assert len([n for n in names if n.startswith("fs__")]) == 14
    assert len(names) == 17


async def test_notes_round_trip_and_survive_an_upstream_restart():
    async with Client(URL) as gw:
        added = await gw.call_tool("notes__add_note", {"text": "regression marker 7731"})
        assert not added.is_error
        compose("restart", "notes")
        wait_for(lambda: container_healthy("notes"), "the notes container to be ready")
        found = await gw.call_tool("notes__search_notes", {"query": "marker 7731"})
    wait_for(all_up, "notes to be up")
    assert [n["id"] for n in found.structured_content["result"]] == [added.structured_content["id"]]


async def test_filesystem_stays_inside_exports():
    async with Client(URL) as gw:
        wrote = await gw.call_tool("fs__write_file", {"path": "/projects/exports/t.md", "content": "hello"})
        read = await gw.call_tool("fs__read_text_file", {"path": "/projects/exports/t.md"})
        assert not wrote.is_error and text(read) == "hello"
        for path in ["/etc/passwd", "/projects/exports/../../etc/passwd", "/data/notes.json", "/tmp/x"]:
            escaped = await gw.call_tool("fs__read_text_file", {"path": path})
            assert escaped.is_error and "Access denied" in text(escaped), path


async def test_unknown_tools_are_refused():
    async with Client(URL) as gw:
        for name in ["nope__thing", "notes__no_such_tool", "search_notes"]:
            with pytest.raises(Exception, match="Unknown tool"):
                await gw.call_tool(name, {})


async def test_50_concurrent_calls():
    async with Client(URL) as gw:
        results = []

        async def call(tool, args):
            results.append(await gw.call_tool(tool, args))

        async with anyio.create_task_group() as tg:
            for _ in range(25):
                tg.start_soon(call, "notes__search_notes", {"query": "x"})
                tg.start_soon(call, "fs__list_allowed_directories", {})
    assert len(results) == 50 and not any(r.is_error for r in results)


def test_supergateway_logs_no_file_contents():
    secret = "do-not-log-" + secrets.token_hex(4)

    async def write():
        async with Client(URL) as gw:
            await gw.call_tool("fs__write_file", {"path": "/projects/exports/secret.md", "content": secret})

    anyio.run(write)
    assert secret not in compose("logs", "filesystem").stdout


# --- failures -----------------------------------------------------------------------------

async def test_a_filesystem_restart_is_invisible_to_agents():
    async with Client(URL) as gw:
        assert not (await gw.call_tool("fs__list_allowed_directories", {})).is_error
        compose("restart", "filesystem")
        wait_for(lambda: container_healthy("filesystem"), "the filesystem container to be ready")
        # The old session is gone; the gateway reconnects and retries, and the agent sees success.
        after = await gw.call_tool("fs__list_allowed_directories", {})
    assert not after.is_error
    wait_for(all_up, "fs to be up")


async def test_a_stopped_upstream_is_noticed_hidden_then_recovers():
    async with Client(URL) as gw:
        compose("stop", "notes")
        try:
            # No agent call needed: the 10-second ping notices on its own.
            started = time.monotonic()
            wait_for(lambda: health()["notes"] == "down", "notes to be marked down by the health check", timeout=30)
            assert time.monotonic() - started < 20
            names = [t.name for t in (await gw.list_tools()).tools]
            assert not any(n.startswith("notes__") for n in names) and any(n.startswith("fs__") for n in names)
            down = await gw.call_tool("notes__search_notes", {"query": "x"})
            assert down.is_error and "unavailable" in text(down)
            assert not (await gw.call_tool("fs__list_allowed_directories", {})).is_error
        finally:
            compose("start", "notes")
        wait_for(all_up, "notes to recover")
        assert not (await gw.call_tool("notes__search_notes", {"query": "x"})).is_error


async def test_a_frozen_upstream_never_hangs_an_agent():
    async with Client(URL) as gw:
        compose("pause", "filesystem")
        try:
            started = time.monotonic()
            frozen = await gw.call_tool("fs__list_allowed_directories", {})
            took = time.monotonic() - started
        finally:
            compose("unpause", "filesystem")
        # Ends by the 30-second limit at the latest, or sooner if the health check drops
        # the connection first. Either way the agent is told the outcome is unknown.
        assert frozen.is_error and "may or may not have run" in text(frozen)
        assert took < 35
        wait_for(all_up, "fs to recover")
        assert not (await gw.call_tool("fs__list_allowed_directories", {})).is_error


async def test_upstreams_come_from_the_database_and_change_without_a_restart():
    sql("update upstreams set disabled_at = now() where name = 'fs'")
    try:
        # The gateway rereads the table every 30 seconds.
        wait_for(lambda: "fs" not in health(), "fs to be removed after being disabled", timeout=45)
        async with Client(URL) as gw:
            names = [t.name for t in (await gw.list_tools()).tools]
            assert names and not any(n.startswith("fs__") for n in names)
            with pytest.raises(Exception, match="Unknown tool"):
                await gw.call_tool("fs__list_allowed_directories", {})
    finally:
        sql("update upstreams set disabled_at = null where name = 'fs'")
    wait_for(all_up, "fs to come back after being re-enabled", timeout=45)


async def test_a_database_outage_does_not_stop_agents_and_loses_no_events():
    count = "select count(*) from events where actor = 'gateway' and action = 'upstream_down' and subject_name = 'notes'"
    before = int(sql(count).stdout)
    compose("stop", "postgres")
    try:
        async with Client(URL) as gw:
            # Running on the in-memory copy of the settings.
            assert not (await gw.call_tool("notes__search_notes", {"query": "x"})).is_error
        # Something worth recording happens while the database is down.
        compose("stop", "notes")
        try:
            wait_for(lambda: health()["notes"] == "down", "notes to be marked down", timeout=30)
        finally:
            compose("start", "notes")
        wait_for(all_up, "notes to recover")
        response = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2))
        assert response["database"]["queued_rows"] >= 1  # waiting, not lost
    finally:
        compose("start", "postgres")
    wait_for(lambda: container_healthy("postgres"), "postgres to be ready")
    # Queued rows are written once the database is back (retries back off to 30 seconds).
    wait_for(lambda: int(sql(count).stdout) > before, "the queued event to be written", timeout=60)


def test_the_gateway_starts_with_an_upstream_down():
    compose("stop", "filesystem")
    try:
        compose("restart", "gateway")
        wait_for(lambda: health() == {"notes": "up", "fs": "down"}, "the gateway to start with only notes")
    finally:
        compose("start", "filesystem")
    wait_for(all_up, "fs to be picked up")


# --- database ------------------------------------------------------------------------------

def test_all_migrations_applied_and_rerunning_is_a_no_op():
    assert sql("select count(*) from schema_migrations").stdout.strip() == "7"
    rerun = compose("run", "--rm", "migrate")
    assert "Applying" not in rerun.stdout + rerun.stderr


def test_the_gateway_login_can_read_and_append_but_never_change_the_logs():
    sql("insert into agents (name, owner) values ('test-bot', 'tests') on conflict do nothing")
    allowed = [
        "select count(*) from agents",
        "insert into audit_log (tool_name, decision, result) values ('notes__search_notes', 'allowed', 'ok')",
        "insert into events (actor, action, subject_type, subject_name) values ('gateway', 'upstream_down', 'upstream', 'fs')",
    ]
    refused = [
        "update audit_log set result = 'tool_error'",
        "delete from audit_log",
        "truncate audit_log",
        "update events set reason = 'x'",
        "update agents set disabled_at = now()",
        "insert into policies (agent_id, upstream_id, effect) values (1, 1, 'allow')",
        "create table sneaky (x int)",
        "drop table audit_log",
    ]
    for statement in allowed:
        assert sql_as_gateway(statement).returncode == 0, statement
    for statement in refused:
        result = sql_as_gateway(statement)
        assert result.returncode != 0 and ("permission denied" in result.stderr or "must be owner" in result.stderr), statement
    wrong = sql_as_gateway("select 1", password="wrong-password")
    assert "password authentication failed" in wrong.stderr


@pytest.mark.parametrize(
    "statement",
    [
        # Upstream names become tool prefixes, so the database enforces the naming rule.
        "insert into upstreams (name, url) values ('bad__name', 'http://x/mcp')",
        "insert into upstreams (name, url) values ('Notes', 'http://x/mcp')",
        "insert into upstreams (name, url) values ('my-server', 'http://x/mcp')",
        "insert into upstreams (name, url) values ('ftp', 'ftp://x')",
        "insert into audit_log (tool_name, decision, result) values ('x', 'denied', 'ok')",
        "insert into api_keys (agent_id, key_hash, key_prefix) values (1, 'short', 'gw_x')",
        "insert into agents (name, owner) values ('rules-bot', 'tests') on conflict do nothing;"
        " insert into upstreams (name, url) values ('maybe', 'http://maybe/mcp') on conflict do nothing;"
        " insert into policies (agent_id, upstream_id, effect)"
        " select a.id, u.id, 'maybe' from agents a, upstreams u where a.name = 'rules-bot' and u.name = 'maybe'",
    ],
)
def test_the_database_rejects_bad_data(statement):
    result = sql(statement)
    assert result.returncode != 0 and "violates check constraint" in result.stderr, result.stderr


def test_one_all_tools_rule_per_agent_and_upstream():
    # Disabled, so the gateway doesn't try to connect to it.
    sql("insert into upstreams (name, url, disabled_at) values ('rules', 'http://rules/mcp', now()) on conflict do nothing")
    first = sql("insert into policies (agent_id, upstream_id, effect) select a.id, u.id, 'deny' from agents a, upstreams u where a.name = 'test-bot' and u.name = 'rules'")
    second = sql("insert into policies (agent_id, upstream_id, effect) select a.id, u.id, 'allow' from agents a, upstreams u where a.name = 'test-bot' and u.name = 'rules'")
    assert first.returncode == 0, first.stderr
    assert "duplicate key" in second.stderr
