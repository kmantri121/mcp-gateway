"""Full-system tests: start a throwaway copy of the whole Docker stack, replay real failures,
then delete it. Run with: uv run pytest -m system  (about 6 minutes)

The copy uses its own Compose project name, volumes, passwords, and gateway port, so the
everyday stack on port 8000 and its data are never touched.
"""

import json
import os
import re
import secrets
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from prometheus_client.parser import text_string_to_metric_families

pytestmark = [pytest.mark.system, pytest.mark.anyio]

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "mcp-gateway-test"
PORT = 18000
URL = f"http://127.0.0.1:{PORT}/mcp"
# A second notes server that needs a token (tests/system/compose.locked.yaml), and the
# gateway's secrets file with the right token and a wrong one.
LOCKED_TOKEN = secrets.token_urlsafe(24)
SECRETS_FILE = Path(tempfile.mkdtemp()) / "upstream-secrets.env"
ENV = {
    **os.environ,
    "COMPOSE_FILE": os.pathsep.join([str(ROOT / "compose.yaml"), str(ROOT / "tests/system/compose.locked.yaml")]),
    "LOCKED_NOTES_TOKEN": LOCKED_TOKEN,
    "UPSTREAM_SECRETS_FILE": str(SECRETS_FILE),
    "GATEWAY_PORT": str(PORT),
    "MIGRATOR_DB_PASSWORD": secrets.token_urlsafe(24),
    "GATEWAY_DB_PASSWORD": secrets.token_urlsafe(24),
    "REDIS_PASSWORD": secrets.token_urlsafe(24),
    "ADMIN_ACTOR": "system-test",
}
KEY = ""  # the test agent's API key, created once the stack is up


def compose(*args, check=True, env=None):
    return subprocess.run(
        ["docker", "compose", "-p", PROJECT, "--project-directory", str(ROOT), *args],
        env={**ENV, **(env or {})}, capture_output=True, text=True, check=check,
    )


def health():
    return full_health()["upstreams"]


def full_health():
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as response:
        return json.load(response)


def health_inside():
    """Like health(), but asked from inside the gateway's container, not through the Mac's port."""
    out = compose("exec", "-T", "gateway", "python", "-c",
                  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).read().decode())",
                  check=False)
    if out.returncode != 0:
        raise OSError(out.stderr)  # not answering yet; wait_for retries
    return json.loads(out.stdout)["upstreams"]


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


def admin(*args):
    """Run an admin command, as a person would."""
    return compose("run", "--rm", "--no-deps", "admin", *args, check=False)


def new_key(agent):
    out = admin("create-key", agent)
    assert out.returncode == 0, out.stderr
    return next(word for word in out.stdout.split() if word.startswith("gw_") and len(word) == 46)


def status_with_key(key):
    """HTTP status of a bare POST to /mcp with this key: 401 if refused, something else if let in."""
    request = urllib.request.Request(URL, data=b"{}", method="POST",
                                     headers={"Authorization": f"Bearer {key}"} if key else {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


@asynccontextmanager
async def gateway(key=None):
    """An MCP client connected through the gateway, with an API key."""
    headers = {"Authorization": f"Bearer {key or KEY}"}
    async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30, read=300)) as http:
        async with Client(streamable_http_client(URL, http_client=http)) as gw:
            yield gw


async def tool_names(key=None):
    async with gateway(key) as gw:
        return {t.name for t in (await gw.list_tools()).tools}


async def wait_for_tools(key, condition, what, timeout=45):
    """Like wait_for, for the tool list an agent sees (rules change on the next refresh)."""
    with anyio.fail_after(timeout):
        while not condition(await tool_names(key)):
            await anyio.sleep(1)


def container_healthy(service):
    return compose("ps", service, "--format", "{{.Health}}").stdout.strip() == "healthy"


@pytest.fixture(scope="module", autouse=True)
def stack():
    compose("down", "-v", "--remove-orphans", check=False)  # leftovers from an aborted run
    SECRETS_FILE.write_text(f"UPSTREAM_LOCKED_TOKEN={LOCKED_TOKEN}\nUPSTREAM_WRONG_TOKEN=not-the-token\n")
    try:
        compose("up", "-d", "--build")
        compose("build", "admin")  # not started by `up` (it's in the tools profile), so built here
        wait_for(all_up, "the gateway to connect to both upstreams", timeout=180)
        wait_for(migrations_finished, "migrations to finish")
        global KEY
        assert admin("create-agent", "test-runner", "--owner", "tests").returncode == 0
        # The tests below use every tool, including writes, so this agent may use them all.
        assert admin("allow", "test-runner", "notes").returncode == 0
        assert admin("allow", "test-runner", "fs").returncode == 0
        # The tests below aren't about rate limits (those use their own agents), so give this
        # agent room for every call they make in a minute.
        assert admin("limit", "test-runner", "1000/min").returncode == 0
        KEY = new_key("test-runner")
        # A new key is picked up on the gateway's next refresh, within 30 seconds, in the
        # same snapshot as the rules above.
        wait_for(lambda: status_with_key(KEY) != 401, "the test key to be accepted", timeout=45)
        yield
    finally:
        compose("down", "-v", "--remove-orphans", check=False)
        SECRETS_FILE.unlink(missing_ok=True)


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
    assert published == {"gateway": True, "notes": False, "filesystem": False, "postgres": False, "redis": False,
                         "locked": False}  # the test-only server that needs a token


# --- API keys -----------------------------------------------------------------------------

def test_no_key_or_a_wrong_key_gets_401_and_health_stays_open():
    assert status_with_key(None) == 401
    assert status_with_key("gw_" + "x" * 43) == 401
    assert status_with_key(KEY[:-1]) == 401
    assert health() == {"notes": "up", "fs": "up"}  # no key needed


async def test_revoking_a_key_or_disabling_its_agent_shuts_it_out():
    assert admin("create-agent", "revoke-bot", "--owner", "tests").returncode == 0
    first, second = new_key("revoke-bot"), new_key("revoke-bot")
    wait_for(lambda: status_with_key(first) != 401 and status_with_key(second) != 401,
             "the new keys to be accepted", timeout=45)
    async with gateway(first) as gw:
        assert not (await gw.call_tool("notes__search_notes", {"query": "x"})).is_error

    revoked = admin("revoke-key", first[:8])
    assert revoked.returncode == 0, revoked.stderr
    wait_for(lambda: status_with_key(first) == 401, "the revoked key to be refused", timeout=45)
    assert status_with_key(second) != 401  # the agent's other key still works

    sql("update agents set disabled_at = now() where name = 'revoke-bot'")
    wait_for(lambda: status_with_key(second) == 401, "the disabled agent's key to be refused", timeout=45)


def test_admin_commands_record_who_did_what_and_never_show_a_key_again():
    key = new_key("test-runner")
    listing = admin("list-keys").stdout
    assert key[:8] in listing and key not in listing and key[8:] not in listing
    events = sql("select actor, action, subject_name from events where action like 'api_key%' or action = 'agent_created'").stdout
    assert f"system-test|api_key_created|{key[:8]}" in events
    assert "system-test|agent_created|test-runner" in events
    stored = sql("select encode(key_hash, 'hex') from api_keys where key_prefix = '%s'" % key[:8]).stdout
    assert key not in stored and len(stored.strip()) == 64  # a SHA-256 hash, not the key


def test_admin_commands_refuse_mistakes():
    duplicate = admin("create-agent", "test-runner", "--owner", "tests")
    assert duplicate.returncode == 1 and "already exists" in duplicate.stderr
    assert "No agent" in admin("create-key", "nobody-here").stderr
    assert "No active key" in admin("revoke-key", "gw_nope0").stderr
    assert "No agent" in admin("allow", "nobody-here", "notes").stderr
    assert "No upstream" in admin("allow", "test-runner", "nope").stderr
    assert "No rule" in admin("remove-rule", "test-runner", "notes", "no_such_tool").stderr
    assert admin("allow", "test-runner", "notes", "").returncode == 2  # an empty tool name


# --- permissions --------------------------------------------------------------------------

async def test_an_agent_sees_and_calls_only_what_its_rules_allow():
    assert admin("create-agent", "rules-demo", "--owner", "tests").returncode == 0
    key = new_key("rules-demo")
    wait_for(lambda: status_with_key(key) != 401, "the new key to be accepted", timeout=45)

    # No rules: read-only tools only.
    names = await tool_names(key)
    assert "notes__search_notes" in names
    assert not {"notes__add_note", "notes__delete_note", "fs__write_file"} & names
    async with gateway(key) as gw:
        assert not (await gw.call_tool("notes__search_notes", {"query": "x"})).is_error
        # Refused like a tool that doesn't exist, and never sent.
        with pytest.raises(Exception, match="Unknown tool: notes__add_note"):
            await gw.call_tool("notes__add_note", {"text": "should never be saved 5512"})

    # Allow a write tool, and deny a read-only one: the database beats the label.
    assert admin("allow", "rules-demo", "notes", "add_note").returncode == 0
    assert admin("deny", "rules-demo", "notes", "search_notes").returncode == 0
    await wait_for_tools(key, lambda n: "notes__add_note" in n and "notes__search_notes" not in n,
                         "the new rules to apply")
    async with gateway(key) as gw:
        assert not (await gw.call_tool("notes__add_note", {"text": "allowed now 5513"})).is_error
        with pytest.raises(Exception, match="Unknown tool: notes__search_notes"):
            await gw.call_tool("notes__search_notes", {"query": "x"})

    # Other agents are unaffected, and nothing the refused call carried was saved.
    async with gateway() as gw:
        found = await gw.call_tool("notes__search_notes", {"query": "5512"})
        assert found.structured_content["result"] == []

    # The real reason is in the gateway's log, for the owner.
    logs = compose("logs", "gateway").stdout
    assert "refused notes__add_note for rules-demo" in logs and "no rule allows it" in logs
    assert "refused notes__search_notes for rules-demo" in logs and "denied by a rule" in logs


def test_rule_changes_are_recorded_with_who_and_before_and_after():
    assert admin("deny", "test-runner", "notes", "delete_note").returncode == 0
    assert admin("allow", "test-runner", "notes", "delete_note").returncode == 0
    assert "Already allow" in admin("allow", "test-runner", "notes", "delete_note").stdout
    assert admin("remove-rule", "test-runner", "notes", "delete_note").returncode == 0
    events = sql("select actor, action, before, after from events where subject_name = 'test-runner notes delete_note'"
                 " order by id").stdout.splitlines()
    assert events == [
        'system-test|policy_created||{"effect": "deny"}',
        'system-test|policy_changed|{"effect": "deny"}|{"effect": "allow"}',
        'system-test|policy_removed|{"effect": "allow"}|',
    ]
    listing = admin("list-rules").stdout
    assert "test-runner" in listing and "delete_note" not in listing


# --- rate limits --------------------------------------------------------------------------

def test_the_gateway_loads_the_rate_limits():
    # The gateway's own login can read the table: otherwise the load fails and it never starts.
    assert "rate limits" in compose("logs", "gateway").stdout


def test_limit_changes_are_recorded_with_who_and_before_and_after():
    assert admin("limit", "test-runner", "notes", "add_note", "5/min").returncode == 0
    assert admin("limit", "test-runner", "notes", "add_note", "10/min").returncode == 0
    assert "Already 10/min" in admin("limit", "test-runner", "notes", "add_note", "10/min").stdout
    assert admin("remove-limit", "test-runner", "notes", "add_note").returncode == 0
    events = sql("select actor, action, before, after from events"
                 " where subject_type = 'rate_limit' and subject_name = 'test-runner notes add_note'"
                 " order by id").stdout.splitlines()
    assert events == [
        'system-test|rate_limit_created||{"per_minute": 5}',
        'system-test|rate_limit_changed|{"per_minute": 5}|{"per_minute": 10}',
        'system-test|rate_limit_removed|{"per_minute": 10}|',
    ]
    assert admin("limit", "test-runner", "200/min").returncode == 0
    listing = admin("list-limits").stdout
    assert "(overall)" in listing and "200" in listing and "add_note" not in listing
    assert admin("remove-limit", "test-runner").returncode == 0


def test_the_database_refuses_a_second_or_half_limit():
    assert admin("limit", "test-runner", "200/min").returncode == 0
    try:
        # A second overall limit for the same agent: NULLS NOT DISTINCT makes the blanks equal.
        second = sql("insert into rate_limits (agent_id, per_minute)"
                     " select id, 300 from agents where name = 'test-runner'")
        assert second.returncode != 0 and "duplicate key" in second.stderr
        # An upstream without a tool: the "every tool on an upstream" limit we chose not to have.
        half = sql("insert into rate_limits (agent_id, upstream_id, per_minute)"
                   " select a.id, u.id, 5 from agents a, upstreams u where a.name = 'test-runner' and u.name = 'notes'")
        assert half.returncode != 0 and "check constraint" in half.stderr
    finally:
        admin("remove-limit", "test-runner")


def test_limit_commands_refuse_mistakes():
    assert "No agent" in admin("limit", "nobody-here", "30/min").stderr
    assert "No upstream" in admin("limit", "test-runner", "nope", "add_note", "5/min").stderr
    assert "No limit" in admin("remove-limit", "test-runner", "notes", "no_such_tool").stderr
    assert admin("limit", "test-runner", "notes", "5/min").returncode == 2  # upstream without a tool
    assert admin("limit", "test-runner", "0/min").returncode == 2  # blocking is what deny is for


# --- the gateway on a healthy stack --------------------------------------------------------

async def test_lists_all_17_tools_with_prefixes():
    async with gateway() as gw:
        names = [t.name for t in (await gw.list_tools()).tools]
    assert sorted(n for n in names if n.startswith("notes__")) == ["notes__add_note", "notes__delete_note", "notes__search_notes"]
    assert len([n for n in names if n.startswith("fs__")]) == 14
    assert len(names) == 17


async def test_notes_round_trip_and_survive_an_upstream_restart():
    async with gateway() as gw:
        added = await gw.call_tool("notes__add_note", {"text": "regression marker 7731"})
        assert not added.is_error
        compose("restart", "notes")
        wait_for(lambda: container_healthy("notes"), "the notes container to be ready")
        found = await gw.call_tool("notes__search_notes", {"query": "marker 7731"})
    wait_for(all_up, "notes to be up")
    assert not found.is_error, text(found)
    assert [n["id"] for n in found.structured_content["result"]] == [added.structured_content["id"]]


async def test_filesystem_stays_inside_exports():
    async with gateway() as gw:
        wrote = await gw.call_tool("fs__write_file", {"path": "/projects/exports/t.md", "content": "hello"})
        read = await gw.call_tool("fs__read_text_file", {"path": "/projects/exports/t.md"})
        assert not wrote.is_error and text(read) == "hello"
        for path in ["/etc/passwd", "/projects/exports/../../etc/passwd", "/data/notes.json", "/tmp/x"]:
            escaped = await gw.call_tool("fs__read_text_file", {"path": path})
            assert escaped.is_error and "Access denied" in text(escaped), path


async def test_unknown_tools_are_refused():
    async with gateway() as gw:
        for name in ["nope__thing", "notes__no_such_tool", "search_notes"]:
            with pytest.raises(Exception, match="Unknown tool"):
                await gw.call_tool(name, {})


async def test_50_concurrent_calls():
    async with gateway() as gw:
        results = []

        async def call(tool, args):
            results.append(await gw.call_tool(tool, args))

        async with anyio.create_task_group() as tg:
            for _ in range(25):
                tg.start_soon(call, "notes__search_notes", {"query": "x"})
                tg.start_soon(call, "fs__list_allowed_directories", {})
    assert len(results) == 50 and not any(r.is_error for r in results)


# --- the audit log ------------------------------------------------------------------------

def audit_rows(agent):
    out = sql(f"""select decision, tool_name, coalesce(result, ''), coalesce(reason, ''), call_id is not null,
                         coalesce(call_id::text, ''), coalesce(arguments::text, '')
                  from audit_log where agent_id = (select id from agents where name = '{agent}') order by id""")
    return [line.split("|") for line in out.stdout.splitlines()]


def verify_audit():
    return admin("verify-audit")


async def test_every_call_is_audited_and_a_write_has_a_started_row():
    key = agent_with_key("audit-bot")
    assert admin("allow", "audit-bot", "notes", "add_note").returncode == 0
    await wait_for_tools(key, lambda names: "notes__add_note" in names, "the allow rule to land")
    async with gateway(key) as gw:
        assert not (await search(gw)).is_error
        with pytest.raises(Exception, match="Unknown tool"):
            await gw.call_tool("notes__delete_note", {"note_id": 1})  # denied: no rule
        added = await gw.call_tool("notes__add_note", {"text": "key gw_" + "k" * 43, "api_key": "hunter2"})
        assert not added.is_error
    # Full rows go through the queue, so give the writer a moment.
    wait_for(lambda: sum(r[0] != "started" for r in audit_rows("audit-bot")) >= 3, "the audit rows", timeout=15)
    rows = audit_rows("audit-bot")
    by_kind = {(r[0], r[1]) for r in rows}
    assert ("allowed", "notes__search_notes") in by_kind
    assert ("denied", "notes__delete_note") in by_kind
    started = [r for r in rows if r[0] == "started"]
    added = [r for r in rows if r[0] == "allowed" and r[1] == "notes__add_note"]
    assert len(started) == 1 and len(added) == 1 and started[0][5] == added[0][5]  # linked by call_id
    search_row = next(r for r in rows if r[1] == "notes__search_notes")
    assert search_row[4] == "f"  # a read gets no started row
    denied = next(r for r in rows if r[0] == "denied")
    assert denied[3] == "not labelled read-only, and no rule allows it"
    assert json.loads(added[0][6]) == {"text": "key [redacted]", "api_key": "[redacted]"}
    assert "hunter2" not in sql("select arguments::text from audit_log").stdout


def test_verify_audit_passes_then_catches_an_edit_and_a_deletion():
    ok = verify_audit()
    assert ok.returncode == 0 and "Audit log OK" in ok.stdout, ok.stdout + ok.stderr
    first = sql("select min(id) from audit_log where row_hash is not null").stdout.strip()
    # The builder login owns the table, so it can do what the gateway's login can't.
    original = sql(f"select coalesce(reason, '') from audit_log where id = {first}").stdout.strip()
    sql(f"update audit_log set reason = 'nothing to see' where id = {first}")
    try:
        edited = verify_audit()
        assert edited.returncode == 1 and f"Broken at audit row {first}: its contents were changed" in edited.stderr
    finally:
        sql(f"update audit_log set reason = nullif('{original}', '') where id = {first}")
    sql(f"create table audit_backup as select * from audit_log where id = {first}; delete from audit_log where id = {first}")
    try:
        deleted = verify_audit()
        assert deleted.returncode == 1 and "doesn't link to the row before it" in deleted.stderr, deleted.stderr
    finally:
        sql("insert into audit_log overriding system value select * from audit_backup; drop table audit_backup")
    assert verify_audit().returncode == 0


async def test_a_crash_mid_write_leaves_a_started_row_with_no_result():
    marker = "crash marker 5519"
    compose("pause", "notes")  # the call will hang at the upstream
    try:
        with anyio.move_on_after(60):
            async with anyio.create_task_group() as tg:
                async def hanging_write():
                    try:
                        async with gateway() as gw:
                            await gw.call_tool("notes__add_note", {"text": marker})
                    except Exception:
                        pass  # the gateway is killed under it
                tg.start_soon(hanging_write)
                wait_started = f"select count(*) from audit_log where decision = 'started' and arguments->>'text' = '{marker}'"
                while (await anyio.to_thread.run_sync(sql, wait_started)).stdout.strip() != "1":
                    await anyio.sleep(0.2)
                compose("kill", "gateway")  # SIGKILL: no code runs, nothing is flushed
                tg.cancel_scope.cancel()
    finally:
        compose("unpause", "notes")
    compose("start", "gateway")
    wait_for(all_up, "the gateway to come back", timeout=90)
    report = verify_audit()
    assert report.returncode == 0, report.stderr
    assert "started but have no result" in report.stdout and "notes__add_note" in report.stdout, report.stdout


# --- idempotency keys ---------------------------------------------------------------------

async def notes_with(gw, marker):
    found = await gw.call_tool("notes__search_notes", {"query": marker})
    return len(found.structured_content["result"])


async def test_a_retried_write_with_a_key_runs_once_and_gets_the_same_answer():
    marker = "idempotent marker 3307"
    async with gateway() as gw:
        args, meta = {"text": marker}, {"idempotency-key": "add-3307"}
        first = await gw.call_tool("notes__add_note", args, meta=meta)
        again = await gw.call_tool("notes__add_note", args, meta=meta)
        assert not first.is_error and again.structured_content == first.structured_content
        assert await notes_with(gw, marker) == 1
        other = await gw.call_tool("notes__add_note", {"text": "something else"}, meta=meta)
        assert other.is_error and other.structured_content == {"error": "idempotency_key_reused"}
    reasons = sql("select reason from audit_log where reason like 'idempotency key%' order by id").stdout
    assert "saved result; not sent again" in reasons and "for a different call" in reasons


async def test_simultaneous_calls_with_one_key_send_it_once():
    # The database's unique key on (agent, key) lets exactly one through; the rest wait and share its answer.
    marker = "idempotent burst 8812"
    async with gateway() as gw:
        answers = []

        async def add():
            answers.append(await gw.call_tool("notes__add_note", {"text": marker}, meta={"idempotency-key": "burst-8812"}))

        async with anyio.create_task_group() as tg:
            for _ in range(10):
                tg.start_soon(add)
        assert len({json.dumps(a.structured_content, sort_keys=True) for a in answers}) == 1
        assert not answers[0].is_error
        assert await notes_with(gw, marker) == 1


async def test_a_key_counts_for_24_hours():
    marker = "idempotent expiry 4410"
    async with gateway() as gw:
        meta = {"idempotency-key": "expiry-4410"}
        await gw.call_tool("notes__add_note", {"text": marker}, meta=meta)
        sql("update idempotency_keys set created_at = now() - interval '25 hours' where key = 'expiry-4410'")
        await gw.call_tool("notes__add_note", {"text": marker}, meta=meta)  # a new call now
        assert await notes_with(gw, marker) == 2


# --- rate limits in Redis -----------------------------------------------------------------

def agent_with_key(name, *limits):
    """A new agent with these rate limits, and a key the gateway has accepted."""
    assert admin("create-agent", name, "--owner", "tests").returncode == 0
    for limit in limits:
        assert admin("limit", name, *limit).returncode == 0
    key = new_key(name)
    # The limits are loaded in the same snapshot as the key (one REPEATABLE READ transaction).
    wait_for(lambda: status_with_key(key) != 401, f"{name}'s key to be accepted", timeout=45)
    return key


def search(gw):
    return gw.call_tool("notes__search_notes", {"query": "x"})


async def test_a_tool_limit_holds_exactly_under_concurrent_calls_then_refills():
    key = agent_with_key("burst-bot", ("notes", "search_notes", "10/min"))
    async with gateway(key) as gw:
        results = []

        async def call():
            results.append(await search(gw))

        async with anyio.create_task_group() as tg:
            for _ in range(25):
                tg.start_soon(call)
        limited = [r for r in results if r.is_error]
        # Exactly 10, not 11: two calls at the same moment never both took the last token.
        assert len(results) - len(limited) == 10
        assert {r.structured_content["error"] for r in limited} == {"rate_limited"}
        assert {r.structured_content["limit"] for r in limited} == {"tool"}
        wait = max(r.structured_content["retry_after_seconds"] for r in limited)
        assert 1 <= wait <= 6  # 10 a minute: a new token every 6 seconds
        assert "Try again in" in text(limited[0])
        # Another tool has its own bucket.
        assert not (await gw.call_tool("fs__list_allowed_directories", {})).is_error
        await anyio.sleep(wait)
        assert not (await search(gw)).is_error  # refilled
    assert "rate-limited notes__search_notes for burst-bot" in compose("logs", "gateway").stdout


async def test_the_overall_limit_counts_every_tool():
    key = agent_with_key("total-bot", ("3/min",))
    async with gateway(key) as gw:
        results = [await search(gw), await gw.call_tool("fs__list_allowed_directories", {}),
                   await search(gw), await gw.call_tool("fs__list_allowed_directories", {})]
    assert [r.is_error for r in results] == [False, False, False, True]
    assert results[3].structured_content["limit"] == "overall"
    assert "too many calls in total" in text(results[3])


async def test_redis_down_lets_calls_through_and_a_restart_is_logged():
    key = agent_with_key("outage-bot", ("1/min",))
    async with gateway(key) as gw:
        assert not (await search(gw)).is_error
        assert (await search(gw)).is_error  # the limit holds while Redis is up
    compose("stop", "redis")
    try:
        async with gateway(key) as gw:
            for _ in range(3):
                assert not (await search(gw)).is_error  # fail open: no limit, but calls work
        wait_for(lambda: full_health()["redis"] == "down", "the gateway to report Redis down", timeout=15)
    finally:
        compose("start", "redis")
    wait_for(lambda: container_healthy("redis"), "Redis to be ready")
    wait_for(lambda: full_health()["redis"] == "up", "the gateway to see Redis back", timeout=20)

    def redis_events():
        return sql("select action from events where subject_type = 'redis' order by id").stdout.split()
    # A new Redis has a new run_id, so the restart is logged even though nothing else changed.
    wait_for(lambda: redis_events()[-3:] == ["redis_down", "redis_up", "redis_restarted"], "the Redis events")
    assert "redis: restarted, rate-limit buckets reset to full" in compose("logs", "gateway").stdout
    async with gateway(key) as gw:
        assert not (await search(gw)).is_error  # buckets came back full
        assert (await search(gw)).is_error  # and the limit applies again


def test_healthy_upstreams_keep_their_connection():
    # The old check was ping, which the 2026-07-28 protocol removed: the notes server
    # rejected it, so the gateway dropped and rebuilt a healthy connection every 10 seconds.
    def reconnects():
        return len(re.findall(r"upstream \w+: connected", compose("logs", "gateway").stdout))

    before = reconnects()
    time.sleep(25)  # two health checks
    assert reconnects() == before
    assert all_up()


def test_supergateway_logs_no_file_contents():
    secret = "do-not-log-" + secrets.token_hex(4)

    async def write():
        async with gateway() as gw:
            await gw.call_tool("fs__write_file", {"path": "/projects/exports/secret.md", "content": secret})

    anyio.run(write)
    assert secret not in compose("logs", "filesystem").stdout


# --- failures -----------------------------------------------------------------------------

async def test_a_filesystem_restart_is_invisible_to_agents():
    async with gateway() as gw:
        assert not (await gw.call_tool("fs__list_allowed_directories", {})).is_error
        compose("restart", "filesystem")
        wait_for(lambda: container_healthy("filesystem"), "the filesystem container to be ready")
        # The old session is gone; the gateway reconnects and retries, and the agent sees success.
        after = await gw.call_tool("fs__list_allowed_directories", {})
    assert not after.is_error
    wait_for(all_up, "fs to be up")


async def test_a_stopped_upstream_is_noticed_hidden_then_recovers():
    async with gateway() as gw:
        compose("stop", "notes")
        try:
            # No agent call needed: the 10-second health check notices on its own.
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
    async with gateway() as gw:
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
        async with gateway() as gw:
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
        async with gateway() as gw:
            # Running on the in-memory copy of the settings.
            assert not (await gw.call_tool("notes__search_notes", {"query": "x"})).is_error
            # A write needs its "started" row saved first, so it isn't sent.
            wrote = await gw.call_tool("notes__add_note", {"text": "during the outage"})
            assert wrote.is_error and "couldn't record this call, so it was not sent" in text(wrote)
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


# --- metrics ----------------------------------------------------------------------------------


async def test_metrics_count_real_calls():
    async with gateway() as gw:
        await gw.call_tool("notes__search_notes", {"query": "metrics"})
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/metrics", timeout=5) as response:
        text = response.read().decode()  # no key needed; never public (Caddy forwards only /mcp)
    # Parsed, not matched as text: the library prints labels in its own order.
    samples = {(s.name, tuple(sorted(s.labels.items()))): s.value
               for family in text_string_to_metric_families(text) for s in family.samples}
    assert samples[("gateway_tool_calls_total",
                    (("outcome", "ok"), ("tool", "search_notes"), ("upstream", "notes")))] >= 1
    assert samples[("gateway_upstream_up", (("upstream", "notes"),))] == 1
    assert samples[("gateway_redis_up", ())] == 1
    assert samples[("gateway_tool_call_duration_seconds_count", (("upstream", "notes"),))] >= 1


# --- upstreams that need a token -------------------------------------------------------------


def last_reason(upstream):
    return sql(f"select reason from events where subject_name = '{upstream}' and action = 'upstream_down'"
               " order by id desc limit 1").stdout.strip()


async def test_an_upstream_that_needs_a_token():
    # 1. Its variable isn't in the secrets file: down, and the reason names the variable.
    added = sql("insert into upstreams (name, url, auth_env)"
                " values ('locked', 'http://locked:8001/mcp', 'UPSTREAM_MISSING_TOKEN')")
    assert added.returncode == 0, added.stderr
    try:
        wait_for(lambda: "UPSTREAM_MISSING_TOKEN is not set" in last_reason("locked"),
                 "the missing variable to be reported", timeout=45)
        assert health()["locked"] == "down"

        # 2. A wrong token: the server answers 401, and the reason says so. The other upstreams
        # keep working.
        sql("update upstreams set auth_env = 'UPSTREAM_WRONG_TOKEN' where name = 'locked'")
        wait_for(lambda: last_reason("locked") == "credential rejected (HTTP 401)",
                 "the rejected token to be reported", timeout=45)
        assert health() == {"notes": "up", "fs": "up", "locked": "down"}

        # 3. The right token: connected, its tools listed, and a call works.
        sql("update upstreams set auth_env = 'UPSTREAM_LOCKED_TOKEN' where name = 'locked'")
        wait_for(lambda: health().get("locked") == "up", "the right token to connect", timeout=45)
        assert admin("allow", "test-runner", "locked").returncode == 0
        await wait_for_tools(KEY, lambda names: "locked__add_note" in names, "the locked tools to appear")
        async with gateway() as gw:
            result = await gw.call_tool("locked__add_note", {"text": "behind a token"})
            assert not result.is_error and "behind a token" in text(result)

        # 4. The token is never written down: not in the gateway's logs, the audit log, or events.
        assert LOCKED_TOKEN not in compose("logs", "gateway").stdout
        def dumped():
            return sql("select (select string_agg(a::text, ' ') from audit_log a)"
                       " || ' ' || (select string_agg(e::text, ' ') from events e)").stdout

        wait_for(lambda: "behind a token" in dumped(), "the call to reach the audit log")
        assert LOCKED_TOKEN not in dumped()
    finally:
        sql("update upstreams set disabled_at = now() where name = 'locked'")
    wait_for(lambda: "locked" not in health(), "the locked upstream to be removed", timeout=45)


def test_the_gateway_starts_with_an_upstream_down():
    compose("stop", "filesystem")
    try:
        compose("restart", "gateway")
        # Asked from inside: the restarted gateway can take the IP the stopped fs just freed, and
        # OrbStack's port forward from the Mac then doesn't reach it (seen on Docker 29.4).
        wait_for(lambda: health_inside() == {"notes": "up", "fs": "down"}, "the gateway to start with only notes")
    finally:
        compose("start", "filesystem")
    # Still asked from inside: the Mac may not reach this gateway again, so the tests after
    # this one use only the database, never the gateway's port.
    wait_for(lambda: health_inside() == {"notes": "up", "fs": "up"}, "fs to be picked up")


# --- database ------------------------------------------------------------------------------

def test_all_migrations_applied_and_rerunning_is_a_no_op():
    migrations = len(list((ROOT / "db" / "migrations").glob("*.sql")))
    assert sql("select count(*) from schema_migrations").stdout.strip() == str(migrations)
    rerun = compose("run", "--rm", "migrate")
    assert "Applying" not in rerun.stdout + rerun.stderr


def test_the_gateway_login_can_read_and_append_but_never_change_the_logs():
    sql("insert into agents (name, owner) values ('test-bot', 'tests') on conflict do nothing")
    allowed = [
        "select count(*) from agents",
        "insert into audit_log (tool_name, decision, call_id) values ('notes__add_note', 'started', gen_random_uuid())",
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
        # A row may name only an UPSTREAM_ variable, never the gateway's own passwords, and
        # never a header the MCP connection needs.
        "insert into upstreams (name, url, auth_env) values ('leak', 'http://x/mcp', 'PGPASSWORD')",
        "insert into upstreams (name, url, auth_env, auth_header) values ('leak', 'http://x/mcp', 'UPSTREAM_X', 'Host')",
        "insert into audit_log (tool_name, decision, result) values ('x', 'denied', 'ok')",
        # Every full audit row is in the hash chain; a "started" row names its call.
        "insert into audit_log (tool_name, decision, result) values ('x', 'allowed', 'ok')",
        "insert into audit_log (tool_name, decision) values ('x', 'started')",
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
