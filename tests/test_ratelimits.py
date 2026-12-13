"""Rate limits: which limit applies to a call, the admin command's parsing, and how the gateway
talks to Redis (with a fake Redis). The Lua script itself runs only in real Redis, so the
full-system tests check it."""

import argparse
import time

import pytest

from gateway.admin import _parser, _rate, _upstream_and_tool
from gateway.ratelimits import POOL_SIZE, Buckets, Limit, Limits, Refusal, per_minute_setting

pytestmark = pytest.mark.anyio

BOT, OTHER_BOT = 1, 2


def test_without_overrides_the_defaults_apply():
    limits = Limits(default_overall=120, default_per_tool=60)
    assert limits.overall(BOT) == 120
    assert limits.per_tool(BOT, "notes", "add_note") == 60


def test_an_override_changes_only_its_own_bucket():
    limits = Limits([Limit(BOT, None, None, 30), Limit(BOT, "notes", "add_note", 5)],
                    default_overall=120, default_per_tool=60)
    assert limits.overall(BOT) == 30
    assert limits.per_tool(BOT, "notes", "add_note") == 5
    assert limits.per_tool(BOT, "notes", "search_notes") == 60  # another tool
    assert limits.per_tool(BOT, "fs", "add_note") == 60  # same tool name, another upstream
    assert limits.overall(OTHER_BOT) == 120  # another agent
    assert limits.per_tool(OTHER_BOT, "notes", "add_note") == 60
    assert len(limits) == 2


def test_the_defaults_are_120_and_60():
    limits = Limits()
    assert (limits.default_overall, limits.default_per_tool) == (120, 60)


def test_a_default_can_be_changed_but_not_to_nonsense(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "300")
    assert per_minute_setting("RATE_LIMIT_PER_MINUTE", 120) == 300
    monkeypatch.delenv("RATE_LIMIT_PER_MINUTE")
    assert per_minute_setting("RATE_LIMIT_PER_MINUTE", 120) == 120
    for bad in ("0", "-5", "1.5", "lots", "", "2000000"):
        monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", bad)
        with pytest.raises(ValueError, match="RATE_LIMIT_PER_MINUTE"):
            per_minute_setting("RATE_LIMIT_PER_MINUTE", 120)


# --- the admin command --------------------------------------------------------------------

def test_a_limit_is_written_per_minute():
    assert _rate("60/min") == 60
    for bad in ("60", "60/sec", "0/min", "-1/min", "1.5/min", "/min", "2000000/min"):
        with pytest.raises(argparse.ArgumentTypeError):
            _rate(bad)


def test_a_limit_is_overall_or_for_one_tool():
    parser = _parser()
    assert _upstream_and_tool(parser, []) == (None, None)
    assert _upstream_and_tool(parser, ["notes", "add_note"]) == ("notes", "add_note")
    for bad in (["notes"], ["notes", "add_note", "extra"], ["notes", ""]):
        with pytest.raises(SystemExit):  # argparse prints the message and exits with 2
            _upstream_and_tool(parser, bad)


def test_the_limit_command_reads_both_forms():
    parser = _parser()
    overall = parser.parse_args(["limit", "research-bot", "30/min"])
    assert (overall.agent, overall.target, overall.rate) == ("research-bot", [], 30)
    one_tool = parser.parse_args(["limit", "research-bot", "notes", "add_note", "5/min"])
    assert (one_tool.target, one_tool.rate) == (["notes", "add_note"], 5)


# --- talking to Redis (fake) --------------------------------------------------------------

async def test_a_refusal_says_which_bucket_and_rounds_the_wait_up(fake_redis):
    buckets = Buckets(client=fake_redis)
    assert await buckets.take(BOT, "notes", "add_note", 120, 60) is None
    fake_redis.answer = [2, 3500]
    assert await buckets.take(BOT, "notes", "add_note", 120, 60) == Refusal("tool", 4)
    fake_redis.answer = [1, 120]
    assert await buckets.take(BOT, "notes", "add_note", 120, 60) == Refusal("overall", 1)


async def test_both_keys_carry_the_agent_as_a_hash_tag(fake_redis):
    await Buckets(client=fake_redis).take(7, "notes", "add_note", 120, 60)
    assert fake_redis.calls == [(["rl:{7}", "rl:{7}:notes:add_note"], [120, 60])]


async def test_redis_down_fails_open_and_is_reported_once(fake_redis, caplog):
    changes = []
    buckets = Buckets(client=fake_redis, on_change=lambda state, reason: changes.append(state))
    fake_redis.error = ConnectionError("Connection refused")
    assert await buckets.take(BOT, "notes", "add_note", 120, 60) is None
    assert await buckets.take(BOT, "notes", "add_note", 120, 60) is None
    assert changes == ["down"] and buckets.status() == "down"
    assert caplog.text.count("calls go through without rate limits") == 1


async def test_a_slow_redis_is_given_up_on_within_a_tenth_of_a_second(fake_redis):
    fake_redis.delay = 5
    buckets = Buckets(client=fake_redis)
    started = time.monotonic()
    assert await buckets.take(BOT, "notes", "add_note", 120, 60) is None
    assert time.monotonic() - started < 0.5
    assert buckets.status() == "down"


async def test_the_check_notices_a_restart_an_outage_and_the_recovery(fake_redis):
    changes = []
    buckets = Buckets(client=fake_redis, on_change=lambda state, reason: changes.append(state))
    assert buckets.status() == "unknown"
    await buckets.check()
    assert buckets.status() == "up" and changes == []  # the first answer is no change
    await buckets.check()
    assert changes == []  # same run_id: nothing happened
    fake_redis.run_id = "run-2"
    await buckets.check()
    assert changes == ["restarted"]
    fake_redis.error = ConnectionError("Connection refused")
    await buckets.check()
    fake_redis.error, fake_redis.run_id = None, "run-3"
    await buckets.check()
    assert changes == ["restarted", "down", "up", "restarted"] and buckets.status() == "up"


async def test_connections_are_opened_in_advance_whenever_they_may_be_new(fake_redis):
    # A burst on new connections could run past the 0.1-second limit and go through unlimited.
    buckets = Buckets(client=fake_redis)
    await buckets.check()
    assert fake_redis.pings == POOL_SIZE  # first connection
    await buckets.check()
    assert fake_redis.pings == POOL_SIZE  # nothing changed: no extra load
    fake_redis.run_id = "run-2"
    await buckets.check()
    assert fake_redis.pings == 2 * POOL_SIZE  # a restart closed them all
    fake_redis.error = ConnectionError("Connection refused")
    await buckets.check()
    fake_redis.error = None
    await buckets.check()
    assert fake_redis.pings == 3 * POOL_SIZE  # back up after an outage
