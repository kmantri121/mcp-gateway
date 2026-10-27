"""The API-key check in front of /mcp, and the key format. No Docker."""

import string

import httpx2
import pytest

from gateway.auth import ApiKey, RequireApiKey, hash_key, label, new_key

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
    async with client() as c:
        response = await c.post("/mcp", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert "nobody" not in response.text  # never reached the app


async def test_a_valid_key_reaches_the_app_with_its_agent():
    async with client() as c:
        response = await c.post("/mcp", headers={"Authorization": f"Bearer {GOOD_KEY}"})
    assert (response.status_code, response.text) == (200, "research-bot")


async def test_health_needs_no_key():
    async with client() as c:
        response = await c.get("/health")
    assert (response.status_code, response.text) == (200, "nobody")


async def test_a_stale_copy_of_the_keys_fails_closed():
    async with client(FakeDb(fresh=False)) as c:
        response = await c.post("/mcp", headers={"Authorization": f"Bearer {GOOD_KEY}"})
    assert response.status_code == 503
