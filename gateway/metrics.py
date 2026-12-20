"""Numbers for Prometheus, served at /metrics and drawn by Grafana.

/metrics is never public: Caddy forwards only /mcp (and the password-protected /grafana/), and on
the Mac the gateway's port is bound to 127.0.0.1. Prometheus reads it over Docker's network.

Two kinds of number:
- Counted as they happen: every tool call (by upstream, tool, and outcome), how long it took,
  and every request refused for a missing or wrong API key.
- Read when Prometheus asks: whether each upstream, the database, and Redis are up, how many
  log rows are waiting, and how old the settings are. Read fresh from the same state /health
  shows, so the two never disagree.

Labels are kept to values the gateway controls. A tool name an agent made up is counted as
"unknown", so nobody can grow Prometheus's memory by calling random names. There's no agent
label for the same reason; per-agent detail is in the audit log.
"""

from collections.abc import Callable

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from starlette.requests import Request
from starlette.responses import Response

from gateway.audit import AuditRow

TOOL_CALLS = Counter(
    "gateway_tool_calls",
    "Tool calls, by upstream, tool, and outcome "
    "(ok, tool_error, unavailable, unknown, denied, rate_limited, cancelled).",
    ["upstream", "tool", "outcome"],
)
CALL_SECONDS = Histogram(
    "gateway_tool_call_duration_seconds",
    "Time from a call reaching the gateway to its answer, for calls that were sent, by upstream.",
    ["upstream"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
AUTH_REJECTIONS = Counter("gateway_auth_rejections", "Requests refused with 401: no key, or a wrong or revoked one.")


def outcome(audit: AuditRow) -> str:
    if audit.decision is None:
        return "cancelled"  # the gateway stopped waiting (shutting down) before any decision
    if audit.decision == "allowed":
        return audit.result or "unknown"
    return audit.decision  # denied or rate_limited


def observe_call(audit: AuditRow, known: Callable[[str], bool], separator: str) -> None:
    """Count one finished call. `known` says whether the tool exists, to keep labels bounded."""
    if known(audit.tool_name):
        upstream, _, tool = audit.tool_name.partition(separator)
    else:
        upstream, tool = "unknown", "unknown"
    TOOL_CALLS.labels(upstream, tool, outcome(audit)).inc()
    if audit.latency_ms is not None:
        CALL_SECONDS.labels(upstream).observe(audit.latency_ms / 1000)


class StateCollector(Collector):
    """Gauges read at scrape time from the gateway's live state."""

    def __init__(self, state: Callable[[], tuple]):
        self.state = state  # returns (upstreams, db, buckets), looked up fresh on every scrape

    def collect(self):
        upstreams, db_, buckets = self.state()
        up = GaugeMetricFamily("gateway_upstream_up", "1 if the gateway has a connection to the upstream.",
                               labels=["upstream"])
        for name, state in upstreams.status().items():
            up.add_metric([name], 1.0 if state == "up" else 0.0)
        yield up
        db = db_.status()
        yield GaugeMetricFamily("gateway_database_up", "1 if the last settings refresh worked.",
                                value=1.0 if db["status"] == "up" else 0.0)
        yield GaugeMetricFamily("gateway_audit_queue_rows", "Log rows waiting to be written to PostgreSQL.",
                                value=float(db["queued_rows"]))
        if db["settings_age_seconds"] is not None:
            yield GaugeMetricFamily("gateway_settings_age_seconds", "Age of the in-memory copy of the settings.",
                                    value=float(db["settings_age_seconds"]))
        yield GaugeMetricFamily("gateway_redis_up", "1 if Redis answered the last check (rate limits on).",
                                value=1.0 if buckets.status() == "up" else 0.0)


def register_state(state: Callable[[], tuple]) -> None:
    REGISTRY.register(StateCollector(state))


async def metrics_endpoint(request: Request) -> Response:
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
