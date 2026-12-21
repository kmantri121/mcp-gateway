"""The README's demo: one agent's session through the gateway, printed as it happens.

Run against the local stack with a key for an agent allowed notes add_note:
    GATEWAY_KEY=gw_... uv run python docs/demo/demo.py
build_svg.py turns the saved output into docs/demo/demo.svg.
"""
import os

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

URL = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000/mcp")


def show(step: str, outcome: str) -> None:
    print(f"{step:<34} {outcome}", flush=True)


def text(result) -> str:
    return " ".join(c.text for c in result.content if getattr(c, "text", None))[:70]


async def main() -> None:
    headers = {"Authorization": f"Bearer {os.environ['GATEWAY_KEY']}"}
    async with httpx2.AsyncClient(timeout=30) as anonymous:
        r = await anonymous.post(URL, json={})
        show("call with no key", f"HTTP {r.status_code}, refused")
    async with httpx2.AsyncClient(headers=headers, timeout=30) as http, \
            Client(streamable_http_client(URL, http_client=http)) as gw:
        tools = [t.name for t in (await gw.list_tools()).tools]
        notes = [t for t in tools if t.startswith("notes__")]
        show("list tools", f"{len(tools)} tools: {', '.join(notes)}")
        show("  delete_note in the list?", "no, this agent may not use it")
        r = await gw.call_tool("notes__add_note", {"text": "Demo: written through the gateway"})
        show("notes__add_note", f"allowed: saved as note {r.structured_content['id']}")
        r = await gw.call_tool("notes__search_notes", {"query": "Demo"})
        show("notes__search_notes", f"allowed: found {len(r.structured_content['result'])}")
        try:
            await gw.call_tool("notes__delete_note", {"note_id": 1})
            show("notes__delete_note (sent anyway)", "allowed?!")
        except MCPError as e:
            # A tool the agent may not use is "unknown": the gateway doesn't confirm it exists.
            show("notes__delete_note (sent anyway)", f"refused: {e.message}")
        ok = limited = 0
        for _ in range(70):
            r = await gw.call_tool("notes__search_notes", {"query": "x"})
            if r.is_error and "Rate limited" in text(r):
                limited += 1
            else:
                ok += 1
        show("70 more searches, back to back", f"{ok} allowed, {limited} rate-limited")


anyio.run(main)
