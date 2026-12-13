"""How many calls each agent may make.

Every call takes a token from two buckets: the agent's overall bucket, which keeps one agent
from flooding the gateway, and its bucket for that one tool, which keeps it from hammering a
single tool. A limit is calls per minute: the bucket holds that many and refills at that rate.

Overrides live in PostgreSQL (the rate_limits table) and are copied into memory with the rest
of the settings every 30 seconds (gateway/db.py). Without one, the defaults apply. They can be
changed with RATE_LIMIT_PER_MINUTE and RATE_LIMIT_PER_TOOL_PER_MINUTE.

The buckets live in Redis, so every copy of the gateway shares them. One Lua script takes a
token from both buckets or from neither, in one round trip. Redis runs a script as a single
step, so two calls at the same moment can't both take the last token.

If Redis doesn't answer within 0.1 seconds, the call goes ahead without a limit (fail open):
the limiter protects the gateway, so its outage mustn't become the gateway's outage. Every 10
seconds the gateway also checks Redis's run_id, which is new each time Redis starts, so a
restart (all buckets back to full) is logged even if it was too quick to cause an error.
"""

import logging
import math
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import anyio
import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

log = logging.getLogger("gateway.ratelimits")

# A slow Redis is worse than a dead one: every call would wait on it.
REDIS_TIMEOUT_SECONDS = 0.1
CHECK_SECONDS = 10
# Opened in advance (see warm()), because a new connection takes 5-25 ms against under 1 ms
# for an open one: a burst of calls on new connections could run past the 0.1-second limit
# and go through unlimited. Each call holds one for under a millisecond, so 10 serve thousands
# of calls a second; past that, a call waits for a free one, within the same 0.1 seconds.
POOL_SIZE = 10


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


# KEYS: the agent's overall bucket, then its bucket for this tool.
# ARGV: their limits in calls per minute, in the same order.
# Returns {0, 0} if a token was taken from both, or {bucket, milliseconds} if not: which
# bucket (1 overall, 2 tool) is empty, and how long until it has a whole token.
_TAKE = """
local t = redis.call('TIME')  -- Redis's clock, so gateways whose clocks differ still agree
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local tokens, rates = {}, {}
for i = 1, 2 do
  local per_minute = tonumber(ARGV[i])
  rates[i] = per_minute / 60
  local saved = redis.call('HMGET', KEYS[i], 'tokens', 'at')
  local level = tonumber(saved[1]) or per_minute  -- a new bucket starts full
  local at = tonumber(saved[2]) or now
  -- Lazy refill: add what was earned since the last call, never above the limit. max(0, ...)
  -- because Redis's clock can be set back; that must never take tokens away.
  tokens[i] = math.min(per_minute, level + math.max(0, now - at) * rates[i])
end
local empty, wait = 0, 0
for i = 1, 2 do
  if tokens[i] < 1 then
    local ms = math.ceil((1 - tokens[i]) / rates[i] * 1000)
    if ms > wait then empty, wait = i, ms end
  end
end
if empty > 0 then
  return {empty, wait}  -- refused: nothing is spent from either bucket
end
for i = 1, 2 do
  redis.call('HSET', KEYS[i], 'tokens', tokens[i] - 1, 'at', now)
  -- An idle bucket refills completely within 60 seconds; after that, a new full one is the same.
  redis.call('EXPIRE', KEYS[i], 60)
end
return {0, 0}
"""

_LIMITS = {1: "overall", 2: "tool"}


@dataclass(frozen=True)
class Refusal:
    limit: str  # which bucket is empty: overall or tool
    retry_after_seconds: int


def _connect() -> redis.Redis:
    pool = redis.BlockingConnectionPool(
        max_connections=POOL_SIZE,
        timeout=REDIS_TIMEOUT_SECONDS,  # the longest a call waits for a free connection
        host=os.environ.get("REDIS_HOST", "127.0.0.1"),
        password=os.environ.get("REDIS_PASSWORD"),
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 0),  # no quiet retries: one try, then fail open
        decode_responses=True,
    )
    return redis.Redis(connection_pool=pool)


def _describe(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__  # a timeout has no message of its own


class Buckets:
    def __init__(self, client: redis.Redis | None = None,
                 on_change: Callable[[str, str | None], None] | None = None):
        self._client = client if client is not None else _connect()
        self._take = self._client.register_script(_TAKE)  # sent by hash; reloaded if Redis lost it
        self._on_change = on_change  # (state, reason): down, up, or restarted
        self.up: bool | None = None  # None until the first check
        self._run_id: str | None = None

    async def take(self, agent_id: int, upstream: str, tool: str, overall: int, per_tool: int) -> Refusal | None:
        """Take a token from both buckets, or from neither. None means the call may go ahead."""
        # {agent_id} is a hash tag: if Redis is ever split across servers (Redis Cluster),
        # both keys stay on one server, which a two-key script needs.
        keys = [f"rl:{{{agent_id}}}", f"rl:{{{agent_id}}}:{upstream}:{tool}"]
        try:
            with anyio.fail_after(REDIS_TIMEOUT_SECONDS):
                empty, wait_ms = await self._take(keys=keys, args=[overall, per_tool])
        except Exception as exc:
            self._down(exc)
            return None  # fail open
        if empty == 0:
            return None
        return Refusal(_LIMITS[empty], max(1, math.ceil(wait_ms / 1000)))

    async def check_forever(self) -> None:
        while True:
            await self.check()
            await anyio.sleep(CHECK_SECONDS)

    async def check(self) -> None:
        try:
            with anyio.fail_after(REDIS_TIMEOUT_SECONDS):
                run_id = (await self._client.info("server"))["run_id"]
        except Exception as exc:
            self._down(exc)
            return
        restarted = self._run_id is not None and run_id != self._run_id
        if self.up is not True or restarted:
            # A first connection, a recovery, or a restart (which closed every connection):
            # open the whole pool now, not during the next burst of calls.
            await self.warm()
        if self.up is None:
            log.info("redis: connected")
        elif not self.up:
            log.info("redis: back up, rate limits apply again")
            self._changed("up", None)
        if restarted:
            log.warning("redis: restarted, rate-limit buckets reset to full")
            self._changed("restarted", "new run_id: every bucket starts full")
        self._run_id = run_id
        self.up = True

    async def warm(self) -> None:
        """Open every connection in the pool: POOL_SIZE pings at once each need their own."""
        try:
            with anyio.fail_after(1):  # once, off the call path, so it can take longer
                async with anyio.create_task_group() as tg:
                    for _ in range(POOL_SIZE):
                        tg.start_soon(self._client.ping)
        except Exception as exc:  # only a head start: calls still work without it
            log.warning("redis: couldn't open every connection in advance (%s)", _describe(exc))

    def _down(self, exc: BaseException) -> None:
        if self.up is not False:  # log the change, not every failed call
            log.warning("redis: down (%s), calls go through without rate limits", _describe(exc))
            self._changed("down", _describe(exc))
        self.up = False

    def _changed(self, state: str, reason: str | None) -> None:
        if self._on_change is not None:
            self._on_change(state, reason)

    def status(self) -> str:
        return {None: "unknown", True: "up", False: "down"}[self.up]

    async def close(self) -> None:
        await self._client.aclose()
