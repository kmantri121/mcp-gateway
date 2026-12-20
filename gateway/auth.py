"""API keys: their format, and the check in front of the MCP endpoint.

A key is "gw_" plus 32 random bytes (43 URL-safe characters). Only its SHA-256 hash and
its first 8 characters (the label, like a card's last 4 digits) are stored. The key itself
is shown once, when it's created.

Every request to /mcp must carry it as `Authorization: Bearer gw_...`. A missing, unknown,
or revoked key, or a disabled agent, gets 401 before any MCP work happens, so an unknown
caller can't even see the tool list. The check uses the gateway's in-memory copy of the
active keys (gateway/db.py), so it never waits on the database.
"""

import hashlib
import logging
import secrets
from dataclasses import dataclass

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from gateway.metrics import AUTH_REJECTIONS

log = logging.getLogger("gateway.auth")

KEY_START = "gw_"
LABEL_LENGTH = 8
# Status only, no tools. Docker's healthcheck calls /health and Prometheus reads /metrics without
# a key; neither is public (Caddy forwards only /mcp, and the Mac binds the port to 127.0.0.1).
OPEN_PATHS = {"/health", "/metrics"}


@dataclass(frozen=True)
class ApiKey:
    """Who is calling: the key's id and label, and the agent it belongs to."""
    key_id: int
    label: str
    agent_id: int
    agent: str


def new_key() -> str:
    # secrets, not random: random's numbers can be predicted from earlier ones.
    return KEY_START + secrets.token_urlsafe(32)


def hash_key(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()


def label(key: str) -> str:
    return key[:LABEL_LENGTH]


def _bearer_token(scope: Scope) -> str | None:
    for name, value in scope["headers"]:
        if name == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            return token.strip() if scheme.lower() == "bearer" else None
    return None


class RequireApiKey:
    """ASGI middleware: lets a request through to the MCP app only with a valid key.

    Written as plain ASGI rather than Starlette's BaseHTTPMiddleware, which is known to
    interfere with streaming responses, and MCP streams its answers.
    """

    def __init__(self, app: ASGIApp, db):
        self.app = app
        self.db = db

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in OPEN_PATHS:
            await self.app(scope, receive, send)  # also passes startup and shutdown through
            return
        if not self.db.settings_fresh():
            # Fail closed: the copy of the keys is too old to trust (see gateway/db.py).
            response = JSONResponse({"error": "The gateway can't verify access right now. Try again shortly."},
                                    status_code=503)
            await response(scope, receive, send)
            return
        token = _bearer_token(scope)
        key = self.db.authenticate(token) if token else None
        if key is None:
            # The same answer for missing, unknown, and revoked keys, so a caller learns nothing.
            AUTH_REJECTIONS.inc()
            log.warning("refused a request without a valid API key%s",
                        f" (label {label(token)})" if token else "")
            response = JSONResponse(
                {"error": "A valid API key is required: Authorization: Bearer gw_..."},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="mcp-gateway"'},
            )
            await response(scope, receive, send)
            return
        # The MCP handlers read it back from the request as request.state.api_key.
        scope.setdefault("state", {})["api_key"] = key
        await self.app(scope, receive, send)
