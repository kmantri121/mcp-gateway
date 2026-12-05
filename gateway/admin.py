"""Admin commands for people, run with the builder login (migrator):

    docker compose run --rm admin create-agent research-bot --owner karan
    docker compose run --rm admin create-key research-bot
    docker compose run --rm admin revoke-key gw_Q3v9k
    docker compose run --rm admin list-keys
    docker compose run --rm admin allow research-bot notes add_note
    docker compose run --rm admin deny research-bot fs           # every tool on fs
    docker compose run --rm admin remove-rule research-bot notes add_note
    docker compose run --rm admin list-rules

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

from gateway.auth import hash_key, label, new_key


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


async def _agent_and_upstream(conn, agent: str, upstream: str) -> tuple[int, int]:
    agent_id = await conn.fetchval("SELECT id FROM agents WHERE name = $1", agent)
    if agent_id is None:
        raise AdminError(f"No agent {agent!r}. Create it first with create-agent.")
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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="admin", description="Manage the gateway's agents, API keys, and permission rules.")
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
    return parser


async def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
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
        else:
            await list_rules(conn)
    except AdminError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        await conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
