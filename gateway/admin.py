"""Admin commands for people, run with the builder login (migrator):

    docker compose run --rm admin create-agent research-bot --owner karan
    docker compose run --rm admin create-key research-bot
    docker compose run --rm admin revoke-key gw_Q3v9k
    docker compose run --rm admin list-keys
    docker compose run --rm admin allow research-bot notes add_note
    docker compose run --rm admin deny research-bot fs           # every tool on fs
    docker compose run --rm admin remove-rule research-bot notes add_note
    docker compose run --rm admin list-rules
    docker compose run --rm admin limit research-bot 30/min      # overall
    docker compose run --rm admin limit research-bot notes add_note 5/min
    docker compose run --rm admin remove-limit research-bot notes add_note
    docker compose run --rm admin list-limits
    docker compose run --rm admin verify-audit                   # check the audit log's hash chain

The gateway's own login can only read these tables, so it can never create a key. Every
change is written together with its events row in one transaction: both or neither.
The person who ran the command comes from ADMIN_ACTOR (Compose fills in your username).
The gateway picks up a change within 30 seconds.
"""

import argparse
import asyncio
import json
import os
import sys

import asyncpg

from gateway.audit import FIRST_PREV_HASH, chain_hash
from gateway.auth import hash_key, label, new_key
from gateway.ratelimits import DEFAULT_OVERALL, DEFAULT_PER_TOOL


class AdminError(Exception):
    """A mistake in the command, shown to the person without a traceback."""


async def _event(conn, action: str, subject_type: str, subject_name: str, before=None, after=None) -> None:
    await conn.execute(
        """INSERT INTO events (actor, action, subject_type, subject_name, before, after)
           VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb)""",
        os.environ["ADMIN_ACTOR"], action, subject_type, subject_name,
        None if before is None else json.dumps(before), None if after is None else json.dumps(after),
    )


async def create_agent(conn, name: str, owner: str) -> None:
    try:
        async with conn.transaction():
            await conn.execute("INSERT INTO agents (name, owner) VALUES ($1, $2)", name, owner)
            await _event(conn, "agent_created", "agent", name, after={"owner": owner})
    except asyncpg.UniqueViolationError:
        raise AdminError(f"Agent {name!r} already exists.") from None
    except asyncpg.CheckViolationError:
        raise AdminError("Agent names: lowercase letters, digits, and hyphens, starting with a letter or digit.") from None
    print(f"Created agent {name} (owner {owner}).")


async def create_key(conn, agent: str) -> None:
    async with conn.transaction():
        row = await conn.fetchrow("SELECT id, disabled_at FROM agents WHERE name = $1", agent)
        if row is None:
            raise AdminError(f"No agent {agent!r}. Create it first with create-agent.")
        if row["disabled_at"] is not None:
            raise AdminError(f"Agent {agent!r} is disabled.")
        # Labels must tell active keys apart, so draw again on the (rare) clash.
        while True:
            key = new_key()
            clash = await conn.fetchval(
                "SELECT 1 FROM api_keys WHERE key_prefix = $1 AND revoked_at IS NULL", label(key))
            if not clash:
                break
        await conn.execute(
            "INSERT INTO api_keys (agent_id, key_hash, key_prefix) VALUES ($1, $2, $3)",
            row["id"], hash_key(key), label(key),
        )
        await _event(conn, "api_key_created", "api_key", label(key), after={"agent": agent})
    print(f"New key for {agent}. It is shown only this once, so store it now:\n")
    print(f"    {key}\n")
    print(f"Label: {label(key)}. The gateway accepts it within 30 seconds.")


async def revoke_key(conn, key_label: str) -> None:
    async with conn.transaction():
        row = await conn.fetchrow(
            """UPDATE api_keys k SET revoked_at = now()
               FROM agents a
               WHERE a.id = k.agent_id AND k.key_prefix = $1 AND k.revoked_at IS NULL
               RETURNING a.name AS agent, k.revoked_at""",
            key_label,
        )
        if row is None:
            raise AdminError(f"No active key with label {key_label!r}. See list-keys.")
        await _event(conn, "api_key_revoked", "api_key", key_label, before={"revoked_at": None},
                     after={"revoked_at": row["revoked_at"].isoformat(), "agent": row["agent"]})
    print(f"Revoked {key_label} ({row['agent']}). The gateway refuses it within 30 seconds.")


def _rule_name(agent: str, upstream: str, tool: str | None) -> str:
    return f"{agent} {upstream} {tool or '*'}"  # *: every tool on the upstream


async def _agent_id(conn, agent: str) -> int:
    agent_id = await conn.fetchval("SELECT id FROM agents WHERE name = $1", agent)
    if agent_id is None:
        raise AdminError(f"No agent {agent!r}. Create it first with create-agent.")
    return agent_id


async def _agent_and_upstream(conn, agent: str, upstream: str) -> tuple[int, int]:
    agent_id = await _agent_id(conn, agent)
    upstream_id = await conn.fetchval("SELECT id FROM upstreams WHERE name = $1", upstream)
    if upstream_id is None:
        raise AdminError(f"No upstream {upstream!r}.")
    return agent_id, upstream_id


async def set_rule(conn, effect: str, agent: str, upstream: str, tool: str | None) -> None:
    """allow or deny. One rule per agent, upstream, and tool, so this adds it or flips it."""
    name = _rule_name(agent, upstream, tool)
    async with conn.transaction():
        agent_id, upstream_id = await _agent_and_upstream(conn, agent, upstream)
        # FOR UPDATE: someone changing the same rule at the same moment waits for us.
        before = await conn.fetchval(
            """SELECT effect FROM policies
               WHERE agent_id = $1 AND upstream_id = $2 AND tool_name IS NOT DISTINCT FROM $3 FOR UPDATE""",
            agent_id, upstream_id, tool)
        if before == effect:
            print(f"Already {effect}: {name}.")
            return
        if before is None:
            await conn.execute(
                "INSERT INTO policies (agent_id, upstream_id, tool_name, effect) VALUES ($1, $2, $3, $4)",
                agent_id, upstream_id, tool, effect)
        else:
            await conn.execute(
                """UPDATE policies SET effect = $4
                   WHERE agent_id = $1 AND upstream_id = $2 AND tool_name IS NOT DISTINCT FROM $3""",
                agent_id, upstream_id, tool, effect)
        await _event(conn, "policy_created" if before is None else "policy_changed", "policy", name,
                     before=None if before is None else {"effect": before}, after={"effect": effect})
    print(f"{effect.capitalize()}: {name}. The gateway applies it within 30 seconds.")


async def remove_rule(conn, agent: str, upstream: str, tool: str | None) -> None:
    name = _rule_name(agent, upstream, tool)
    async with conn.transaction():
        agent_id, upstream_id = await _agent_and_upstream(conn, agent, upstream)
        before = await conn.fetchval(
            """DELETE FROM policies
               WHERE agent_id = $1 AND upstream_id = $2 AND tool_name IS NOT DISTINCT FROM $3
               RETURNING effect""",
            agent_id, upstream_id, tool)
        if before is None:
            raise AdminError(f"No rule for {name}. See list-rules.")
        await _event(conn, "policy_removed", "policy", name, before={"effect": before})
    print(f"Removed: {name}. The defaults apply again within 30 seconds.")


async def list_rules(conn) -> None:
    rows = await conn.fetch(
        """SELECT a.name AS agent, u.name AS upstream, p.tool_name, p.effect, p.created_at
           FROM policies p JOIN agents a ON a.id = p.agent_id JOIN upstreams u ON u.id = p.upstream_id
           ORDER BY a.name, u.name, p.tool_name NULLS FIRST""")
    print(f"{'AGENT':<24} {'UPSTREAM':<12} {'TOOL':<24} {'EFFECT':<6} CREATED")
    for row in rows:
        print(f"{row['agent']:<24} {row['upstream']:<12} {row['tool_name'] or '*':<24} "
              f"{row['effect']:<6} {row['created_at']:%Y-%m-%d %H:%M}")
    print("\nNo rule: read-only tools allowed, everything else denied. Deny beats allow.")


def _limit_name(agent: str, upstream: str | None, tool: str | None) -> str:
    return agent if tool is None else f"{agent} {upstream} {tool}"


async def _limit_ids(conn, agent: str, upstream: str | None) -> tuple[int, int | None]:
    if upstream is None:  # the agent's overall limit
        return await _agent_id(conn, agent), None
    return await _agent_and_upstream(conn, agent, upstream)


async def set_limit(conn, agent: str, upstream: str | None, tool: str | None, per_minute: int) -> None:
    """One limit per agent overall, and one per agent and tool, so this adds it or changes it."""
    name = _limit_name(agent, upstream, tool)
    try:
        async with conn.transaction():
            agent_id, upstream_id = await _limit_ids(conn, agent, upstream)
            # FOR UPDATE: someone changing the same limit at the same moment waits for us.
            before = await conn.fetchval(
                """SELECT per_minute FROM rate_limits
                   WHERE agent_id = $1 AND upstream_id IS NOT DISTINCT FROM $2
                     AND tool_name IS NOT DISTINCT FROM $3 FOR UPDATE""",
                agent_id, upstream_id, tool)
            if before == per_minute:
                print(f"Already {per_minute}/min: {name}.")
                return
            if before is None:
                await conn.execute(
                    "INSERT INTO rate_limits (agent_id, upstream_id, tool_name, per_minute) VALUES ($1, $2, $3, $4)",
                    agent_id, upstream_id, tool, per_minute)
            else:
                await conn.execute(
                    """UPDATE rate_limits SET per_minute = $4
                       WHERE agent_id = $1 AND upstream_id IS NOT DISTINCT FROM $2
                         AND tool_name IS NOT DISTINCT FROM $3""",
                    agent_id, upstream_id, tool, per_minute)
            await _event(conn, "rate_limit_created" if before is None else "rate_limit_changed", "rate_limit",
                         name, before=None if before is None else {"per_minute": before},
                         after={"per_minute": per_minute})
    except asyncpg.UniqueViolationError:
        # Both of us found no row and inserted; the unique constraint let only one through.
        raise AdminError(f"Someone set the limit for {name} at the same moment. Run the command again.") from None
    print(f"Limit {per_minute}/min: {name}. The gateway applies it within 30 seconds.")


async def remove_limit(conn, agent: str, upstream: str | None, tool: str | None) -> None:
    name = _limit_name(agent, upstream, tool)
    async with conn.transaction():
        agent_id, upstream_id = await _limit_ids(conn, agent, upstream)
        before = await conn.fetchval(
            """DELETE FROM rate_limits
               WHERE agent_id = $1 AND upstream_id IS NOT DISTINCT FROM $2 AND tool_name IS NOT DISTINCT FROM $3
               RETURNING per_minute""",
            agent_id, upstream_id, tool)
        if before is None:
            raise AdminError(f"No limit for {name}. See list-limits.")
        await _event(conn, "rate_limit_removed", "rate_limit", name, before={"per_minute": before})
    print(f"Removed: {name}. The default applies again within 30 seconds.")


async def list_limits(conn) -> None:
    rows = await conn.fetch(
        """SELECT a.name AS agent, u.name AS upstream, r.tool_name, r.per_minute, r.created_at
           FROM rate_limits r JOIN agents a ON a.id = r.agent_id LEFT JOIN upstreams u ON u.id = r.upstream_id
           ORDER BY a.name, u.name NULLS FIRST, r.tool_name""")
    print(f"{'AGENT':<24} {'UPSTREAM':<12} {'TOOL':<24} {'PER MINUTE':<10} CREATED")
    for row in rows:
        upstream, tool = (row["upstream"], row["tool_name"]) if row["tool_name"] else ("(overall)", "")
        print(f"{row['agent']:<24} {upstream:<12} {tool:<24} {row['per_minute']:<10} {row['created_at']:%Y-%m-%d %H:%M}")
    print(f"\nNo limit set: the gateway's defaults apply, {DEFAULT_OVERALL}/min overall and {DEFAULT_PER_TOOL}/min "
          "per tool, unless its settings change them.")


def _rate(value: str) -> int:
    number, slash, unit = value.partition("/")
    if not (slash and unit == "min" and number.isascii() and number.isdigit() and 1 <= int(number) <= 1_000_000):
        raise argparse.ArgumentTypeError("write it as calls per minute, 1 to 1000000, like 60/min "
                                         "(to block a tool, use deny)")
    return int(number)


def _upstream_and_tool(parser: argparse.ArgumentParser, words: list[str]) -> tuple[str | None, str | None]:
    """Nothing (the agent's overall limit), or an upstream and a tool."""
    if not words:
        return None, None
    if len(words) != 2 or not all(words):
        parser.error("give an upstream and a tool, or neither for the agent's overall limit")
    return words[0], words[1]


def _tool_name(value: str) -> str:
    if not value:
        raise argparse.ArgumentTypeError("leave the tool out for every tool; it can't be empty")
    return value


async def list_keys(conn) -> None:
    rows = await conn.fetch(
        """SELECT k.key_prefix, a.name AS agent, k.created_at, k.revoked_at, a.disabled_at
           FROM api_keys k JOIN agents a ON a.id = k.agent_id ORDER BY k.created_at""")
    print(f"{'LABEL':<10} {'AGENT':<24} {'CREATED':<17} STATUS")
    for row in rows:
        status = ("revoked " + f"{row['revoked_at']:%Y-%m-%d %H:%M}" if row["revoked_at"]
                  else "agent disabled" if row["disabled_at"] else "active")
        print(f"{row['key_prefix']:<10} {row['agent']:<24} {row['created_at']:%Y-%m-%d %H:%M} {status}")


_CHAIN = """
    SELECT id, at, agent_id, api_key_id, tool_name, upstream_id, decision, result, reason, latency_ms,
           arguments::text AS arguments, call_id, prev_hash, row_hash
    FROM audit_log WHERE decision <> 'started' ORDER BY id
"""

# A call to a tool that isn't read-only saves a "started" row before it's sent; its full row
# follows. One with no full row: the gateway stopped while the call was in flight (or it still is).
_UNFINISHED = """
    SELECT s.id, s.at, s.tool_name, a.name AS agent
    FROM audit_log s LEFT JOIN agents a ON a.id = s.agent_id
    WHERE s.decision = 'started'
      AND NOT EXISTS (SELECT 1 FROM audit_log f WHERE f.call_id = s.call_id AND f.decision <> 'started')
    ORDER BY s.id
"""


async def verify_audit(conn) -> None:
    """Recompute every hash in the chain, oldest first, and stop at the first that doesn't match."""
    prev, count = FIRST_PREV_HASH, 0
    # One snapshot, so rows the gateway adds meanwhile can't make the check flicker.
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        async for row in conn.cursor(_CHAIN):
            if bytes(row["prev_hash"]) != prev:
                raise AdminError(f"Broken at audit row {row['id']}: it doesn't link to the row before it, "
                                 f"so a row was deleted or inserted there. {count} rows before it check out.")
            fields = [row[c] for c in ("at", "agent_id", "api_key_id", "tool_name", "upstream_id", "decision",
                                       "result", "reason", "latency_ms", "arguments", "call_id")]
            if chain_hash(prev, *fields) != bytes(row["row_hash"]):
                raise AdminError(f"Broken at audit row {row['id']}: its contents were changed after it was "
                                 f"written. {count} rows before it check out.")
            prev, count = bytes(row["row_hash"]), count + 1
        unfinished = await conn.fetch(_UNFINISHED)
    print(f"Audit log OK: {count} rows, every hash matches.")
    # The chain can't show rows cut off the end. Keeping this hash somewhere else can.
    print(f"Latest hash: {prev.hex()} (keep a copy elsewhere to also catch rows removed from the end)")
    if unfinished:
        print(f"\n{len(unfinished)} call(s) started but have no result: the gateway stopped while they were "
              "in flight, or they still are. They may or may not have run:")
        for row in unfinished:
            print(f"  row {row['id']}  {row['at']:%Y-%m-%d %H:%M:%S}  {row['agent'] or '?'}  {row['tool_name']}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="admin", description="Manage the gateway's agents, API keys, permission rules, and rate limits, and check its audit log.")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("create-agent", help="add an agent")
    p.add_argument("name")
    p.add_argument("--owner", required=True, help="the person or team responsible for it")
    p = commands.add_parser("create-key", help="make a new key for an agent; printed once")
    p.add_argument("agent")
    p = commands.add_parser("revoke-key", help="stop a key from working, by its label")
    p.add_argument("label")
    commands.add_parser("list-keys", help="every key's label, agent, and status (never the key)")
    for command, help in [("allow", "let an agent use a tool, or every tool on an upstream"),
                          ("deny", "stop an agent using a tool, or every tool on an upstream"),
                          ("remove-rule", "delete a rule, so the defaults apply again")]:
        p = commands.add_parser(command, help=help)
        p.add_argument("agent")
        p.add_argument("upstream")
        p.add_argument("tool", nargs="?", type=_tool_name, help="the upstream's own tool name; leave out for every tool")
    commands.add_parser("list-rules", help="every rule, by agent")
    p = commands.add_parser("limit", help="set an agent's calls per minute, overall or on one tool")
    p.add_argument("agent")
    p.add_argument("target", nargs="*", metavar="upstream tool", help="leave out for the agent's overall limit")
    p.add_argument("rate", type=_rate, help="calls per minute, like 60/min")
    p = commands.add_parser("remove-limit", help="delete a limit, so the default applies again")
    p.add_argument("agent")
    p.add_argument("target", nargs="*", metavar="upstream tool", help="leave out for the agent's overall limit")
    commands.add_parser("list-limits", help="every limit that differs from the defaults, by agent")
    commands.add_parser("verify-audit", help="check the audit log's hash chain, and list calls with no result")
    return parser


async def main(argv: list[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command in ("limit", "remove-limit"):
        args.upstream, args.tool = _upstream_and_tool(parser, args.target)
    if not os.environ.get("ADMIN_ACTOR"):
        print("Set ADMIN_ACTOR to your name; it's recorded with every change.", file=sys.stderr)
        return 2
    conn = await asyncpg.connect()  # login from PGHOST, PGUSER, PGPASSWORD, ...
    try:
        if args.command == "create-agent":
            await create_agent(conn, args.name, args.owner)
        elif args.command == "create-key":
            await create_key(conn, args.agent)
        elif args.command == "revoke-key":
            await revoke_key(conn, args.label)
        elif args.command == "list-keys":
            await list_keys(conn)
        elif args.command in ("allow", "deny"):
            await set_rule(conn, args.command, args.agent, args.upstream, args.tool)
        elif args.command == "remove-rule":
            await remove_rule(conn, args.agent, args.upstream, args.tool)
        elif args.command == "list-rules":
            await list_rules(conn)
        elif args.command == "limit":
            await set_limit(conn, args.agent, args.upstream, args.tool, args.rate)
        elif args.command == "remove-limit":
            await remove_limit(conn, args.agent, args.upstream, args.tool)
        elif args.command == "list-limits":
            await list_limits(conn)
        else:
            await verify_audit(conn)
    except AdminError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        await conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
