"""Notes MCP server: a small upstream for the gateway to route tool calls to.

Notes are kept in memory and saved to a JSON file after every change, so they
survive restarts. The file path comes from NOTES_FILE.
"""

import hmac
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response


class Note(BaseModel):
    id: int
    text: str
    created_at: datetime


NOTES_FILE = Path(os.environ.get("NOTES_FILE", "notes.json"))


def _load() -> tuple[dict[int, Note], int]:
    """Return the saved notes and the next id to hand out."""
    # A missing file means a fresh start. A corrupt file raises and stops the server,
    # because starting empty would overwrite the real notes on the next save.
    if not NOTES_FILE.exists():
        return {}, 1
    data = json.loads(NOTES_FILE.read_text())
    if isinstance(data, list):
        # The first file format: a plain list of notes, with no saved counter.
        data = {"next_id": max((item["id"] for item in data), default=0) + 1, "notes": data}
    notes = {note.id: note for note in (Note.model_validate(item) for item in data["notes"])}
    next_id = data["next_id"]
    if not isinstance(next_id, int) or next_id <= max(notes, default=0):
        raise ValueError(f"{NOTES_FILE}: next_id {next_id!r} must be above every saved note id.")
    return notes, next_id


def _save(notes: dict[int, Note], next_id: int) -> None:
    # Write a temp file in the same directory, flush it to disk, then rename it over
    # the old file. The rename is atomic, so a crash leaves either the old file or
    # the new one, never a half-written one.
    tmp = NOTES_FILE.with_name(NOTES_FILE.name + ".tmp")
    with tmp.open("w") as f:
        # The counter is saved with the notes: deriving it from the highest saved id would
        # hand out a deleted note's id again after a restart.
        json.dump({"next_id": next_id, "notes": [note.model_dump(mode="json") for note in notes.values()]}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, NOTES_FILE)


server = MCPServer(
    "notes",
    version="0.2.0",
    instructions="Store short text notes with add_note, find them with search_notes, remove them with delete_note.",
)

# Tools are async, so they all run on the one event loop thread, and none of them
# awaits while saving or changing _notes. That makes each save-and-change step
# atomic without a lock. Sync tools would run in a thread pool, where two calls
# could interleave and hand out the same id or overwrite each other's save.
# Each write saves the new state first and changes memory only if the save worked,
# so memory and the file never disagree.
# Ids only ever go up, so an id is never reused after a delete or a restart.
_notes, _next_id = _load()


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
async def add_note(
    text: Annotated[str, Field(description="The note text.", min_length=1, max_length=2000)],
) -> Note:
    """Save a note and return it with its new id."""
    text = text.strip()
    if not text:
        raise ToolError("Note text must not be blank.")
    global _next_id
    note = Note(id=_next_id, text=text, created_at=datetime.now(UTC))
    _save({**_notes, note.id: note}, note.id + 1)
    _notes[note.id] = note
    _next_id = note.id + 1
    return note


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def search_notes(
    query: Annotated[str, Field(description="Text to look for, case-insensitive.", min_length=1, max_length=200)],
    limit: Annotated[int, Field(description="Maximum number of notes to return.", ge=1, le=50)] = 10,
) -> list[Note]:
    """Return notes containing the query, newest first."""
    needle = query.strip().casefold()
    if not needle:
        raise ToolError("Query must not be blank.")
    matches = [note for note in reversed(_notes.values()) if needle in note.text.casefold()]
    return matches[:limit]


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
async def delete_note(
    note_id: Annotated[int, Field(description="The id of the note to delete.", ge=1)],
) -> Note:
    """Delete a note by id and return the note that was deleted."""
    note = _notes.get(note_id)
    if note is None:
        raise ToolError(f"Note {note_id} not found.")
    _save({k: v for k, v in _notes.items() if k != note_id}, _next_id)
    del _notes[note_id]
    return note


@server.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    return JSONResponse({"status": "ok"})


class RequireToken:
    """Refuses every request without "Authorization: Bearer <REQUIRED_TOKEN>" with a 401.
    /health stays open for Docker's health check. Used by the system tests to stand in for an
    upstream that needs a login, like GitHub's."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/health":
            sent = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(sent, self.expected):  # same time for every wrong token
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    # Loopback by default; the container sets HOST=0.0.0.0 so Docker can forward traffic in.
    host = os.environ.get("HOST", "127.0.0.1")
    # Binding to 0.0.0.0 turns off the SDK's automatic DNS-rebinding protection,
    # so turn it back on explicitly: reject requests whose Host or Origin isn't expected.
    # ALLOWED_HOSTS adds names like "notes:*", which the gateway uses inside Docker.
    security = TransportSecuritySettings(
        allowed_hosts=os.environ.get("ALLOWED_HOSTS", "localhost:*,127.0.0.1:*").split(","),
        allowed_origins=["http://localhost:*", "http://127.0.0.1:*"],
    )
    token = os.environ.get("REQUIRED_TOKEN", "")
    if token:
        import uvicorn

        app = server.streamable_http_app(transport_security=security, host=host)
        uvicorn.run(RequireToken(app, token), host=host, port=8001)
    else:
        server.run("streamable-http", host=host, port=8001, transport_security=security)
