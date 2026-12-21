"""The API-key check in front of /mcp, and the key format. No Docker."""

import string

import httpx2
import pytest
from mcp.server.transport_security import TransportSecurityMiddleware
from prometheus_client import REGISTRY
from starlette.requests import Request

from gateway.auth import ApiKey, RequireApiKey, hash_key, label, new_key
from gateway.server import transport_security

pytestmark = pytest.mark.anyio

GOOD_KEY = new_key()


class FakeDb:
    def __init__(self, fresh=True):
        self.fresh = fresh

    def settings_fresh(self):
        return self.fresh

    def authenticate(self, token):
        return ApiKey(7, label(GOOD_KEY), 1, "research-bot") if token == GOOD_KEY else None


async def app(scope, receive, send):
    """Stands in for the MCP app: says who it was told is calling."""
    caller = scope.get("state", {}).get("api_key")
    body = (caller.agent if caller else "nobody").encode()
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": body})


def client(db=None):
    transport = httpx2.ASGITransport(app=RequireApiKey(app, db or FakeDb()))
    return httpx2.AsyncClient(transport=transport, base_url="http://localhost")


# --- the key format -----------------------------------------------------------------------

def test_a_key_is_gw_plus_32_random_bytes():
    key = new_key()
    assert key.startswith("gw_") and len(key) == 46  # 32 bytes = 43 base64url characters
    assert set(key[3:]) <= set(string.ascii_letters + string.digits + "-_")
    assert new_key() != key


def test_only_the_hash_and_label_are_stored():
    key = new_key()
    assert len(hash_key(key)) == 32 and hash_key(key) == hash_key(key)
    assert label(key) == key[:8]


# --- the check ----------------------------------------------------------------------------

@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": f"Basic {GOOD_KEY}"},  # wrong scheme
        {"Authorization": "Bearer gw_wrong"},
        {"Authorization": f"Bearer {GOOD_KEY[:-1]}"},
        {"X-API-Key": GOOD_KEY},  # only the standard header counts
    ],
)
async def test_requests_without_a_valid_key_get_401(headers):
    before = REGISTRY.get_sample_value("gateway_auth_rejections_total") or 0
    async with client() as c:
        response = await c.post("/mcp", headers=headers)
    assert response.status_code == 401
    assert REGISTRY.get_sample_value("gateway_auth_rejections_total") == before + 1  # counted for Grafana
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert "nobody" not in response.text  # never reached the app


async def test_a_valid_key_reaches_the_app_with_its_agent():
    async with client() as c:
        response = await c.post("/mcp", headers={"Authorization": f"Bearer {GOOD_KEY}"})
    assert (response.status_code, response.text) == (200, "research-bot")


@pytest.mark.parametrize("path", ["/health", "/metrics"])  # private: Caddy forwards only /mcp
async def test_health_and_metrics_need_no_key(path):
    async with client() as c:
        response = await c.get(path)
    assert (response.status_code, response.text) == (200, "nobody")


async def test_a_stale_copy_of_the_keys_fails_closed():
    async with client(FakeDb(fresh=False)) as c:
        response = await c.post("/mcp", headers={"Authorization": f"Bearer {GOOD_KEY}"})
    assert response.status_code == 503


# --- Host allow-list (DNS-rebinding protection) ---


async def _status(host: str, origin: str | None = None) -> int:
    headers = [(b"host", host.encode()), (b"content-type", b"application/json")]
    if origin:
        headers.append((b"origin", origin.encode()))
    request = Request({"type": "http", "method": "POST", "path": "/mcp", "headers": headers})
    refused = await TransportSecurityMiddleware(transport_security()).validate_request(request, is_post=True)
    return refused.status_code if refused else 200


async def test_the_public_name_is_accepted_only_when_set(monkeypatch):
    monkeypatch.delenv("PUBLIC_HOST", raising=False)
    assert await _status("localhost:8000") == 200
    assert await _status("gateway.example.org") == 421
    monkeypatch.setenv("PUBLIC_HOST", "gateway.example.org")
    assert await _status("gateway.example.org") == 200
    assert await _status("gateway.example.org", origin="https://gateway.example.org") == 200


async def test_the_docker_name_is_accepted_only_when_set(monkeypatch):
    monkeypatch.delenv("INTERNAL_HOST", raising=False)
    assert await _status("gateway:8000") == 421
    monkeypatch.setenv("INTERNAL_HOST", "gateway:*")
    assert await _status("gateway:8000") == 200


async def test_other_names_and_origins_are_still_refused(monkeypatch):
    monkeypatch.setenv("PUBLIC_HOST", "gateway.example.org")
    assert await _status("evil.example.com") == 421
    assert await _status("gateway.example.org", origin="https://evil.example.com") == 403
