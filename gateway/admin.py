"""Admin commands for people, run with the builder login (migrator):

    docker compose run --rm admin create-agent research-bot --owner karan
    docker compose run --rm admin create-key research-bot
    docker compose run --rm admin revoke-key gw_Q3v9k
    docker compose run --rm admin list-keys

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
    parser = argparse.ArgumentParser(prog="admin", description="Manage the gateway's agents and API keys.")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("create-agent", help="add an agent")
    p.add_argument("name")
    p.add_argument("--owner", required=True, help="the person or team responsible for it")
    p = commands.add_parser("create-key", help="make a new key for an agent; printed once")
    p.add_argument("agent")
    p = commands.add_parser("revoke-key", help="stop a key from working, by its label")
    p.add_argument("label")
    commands.add_parser("list-keys", help="every key's label, agent, and status (never the key)")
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
        else:
            await list_keys(conn)
    except AdminError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        await conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
