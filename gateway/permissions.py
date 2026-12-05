"""Which agent may use which tool.

Rules live in PostgreSQL (the policies table) and are copied into memory with the rest of
the settings every 30 seconds (gateway/db.py), so a check never waits on the database.

The order of the check:
1. A deny rule, for this tool or for every tool on its upstream: denied. Deny beats allow.
2. An allow rule, for this tool or for every tool on its upstream: allowed.
3. No rule: allowed only if the upstream labels the tool read-only (readOnlyHint). A tool
   without the label counts as not read-only, as in the MCP spec. The label is the
   upstream's own claim, so it can only open the safe default; a deny rule overrides it.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from mcp.types import Tool

ALLOW, DENY = "allow", "deny"


@dataclass(frozen=True)
class Rule:
    agent_id: int
    upstream: str
    tool: str | None  # None: every tool on the upstream
    effect: str  # allow or deny


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str  # for the logs and the owner, never sent to the agent


class Permissions:
    def __init__(self, rules: Iterable[Rule] = ()):
        self._effects = {(r.agent_id, r.upstream, r.tool): r.effect for r in rules}

    def __len__(self) -> int:
        return len(self._effects)

    def decide(self, agent_id: int, upstream: str, tool: Tool) -> Decision:
        # At most two rules can match: one for this tool, one for all the upstream's tools.
        effects = {self._effects.get((agent_id, upstream, tool.name)),
                   self._effects.get((agent_id, upstream, None))}
        if DENY in effects:
            return Decision(False, "denied by a rule")
        if ALLOW in effects:
            return Decision(True, "allowed by a rule")
        if tool.annotations is not None and tool.annotations.read_only_hint is True:
            return Decision(True, "read-only, allowed by default")
        return Decision(False, "not labelled read-only, and no rule allows it")
