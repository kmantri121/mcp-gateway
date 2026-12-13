"""How many calls each agent may make.

Every call takes a token from two buckets: the agent's overall bucket, which keeps one agent
from flooding the gateway, and its bucket for that one tool, which keeps it from hammering a
single tool. A limit is calls per minute: the bucket holds that many and refills at that rate.

Overrides live in PostgreSQL (the rate_limits table) and are copied into memory with the rest
of the settings every 30 seconds (gateway/db.py). Without one, the defaults apply. They can be
changed with RATE_LIMIT_PER_MINUTE and RATE_LIMIT_PER_TOOL_PER_MINUTE.
"""

import os
from collections.abc import Iterable
from dataclasses import dataclass


def per_minute_setting(name: str, default: int) -> int:
    """A default from the environment. A bad value stops the gateway at startup, not mid-call."""
    value = os.environ.get(name, str(default))
    if not (value.isascii() and value.isdigit() and 1 <= int(value) <= 1_000_000):
        raise ValueError(f"{name} must be a whole number of calls a minute, 1 to 1000000, not {value!r}")
    return int(value)


# Generous for an agent that thinks between calls; low enough to stop one stuck in a loop.
DEFAULT_OVERALL = per_minute_setting("RATE_LIMIT_PER_MINUTE", 120)
# Half the overall, so no single tool can use up an agent's whole budget.
DEFAULT_PER_TOOL = per_minute_setting("RATE_LIMIT_PER_TOOL_PER_MINUTE", 60)


@dataclass(frozen=True)
class Limit:
    agent_id: int
    upstream: str | None  # None, and tool None: the agent's overall limit
    tool: str | None
    per_minute: int


class Limits:
    def __init__(self, limits: Iterable[Limit] = (),
                 default_overall: int = DEFAULT_OVERALL, default_per_tool: int = DEFAULT_PER_TOOL):
        self._per_minute = {(lim.agent_id, lim.upstream, lim.tool): lim.per_minute for lim in limits}
        self.default_overall = default_overall
        self.default_per_tool = default_per_tool

    def __len__(self) -> int:
        return len(self._per_minute)

    def overall(self, agent_id: int) -> int:
        return self._per_minute.get((agent_id, None, None), self.default_overall)

    def per_tool(self, agent_id: int, upstream: str, tool: str) -> int:
        return self._per_minute.get((agent_id, upstream, tool), self.default_per_tool)
