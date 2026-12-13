"""Rate limits: which limit applies to a call, and the admin command's parsing. The buckets
themselves are in Redis and tested there."""

import argparse

import pytest

from gateway.admin import _parser, _rate, _upstream_and_tool
from gateway.ratelimits import Limit, Limits, per_minute_setting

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
