"""Notes server: tools, validation, ids, and saving. Runs in-process, no Docker."""

import json

import pytest
from mcp import Client

pytestmark = pytest.mark.anyio


def text(result):
    return " ".join(c.text for c in result.content)


async def test_add_search_delete(load_notes):
    async with Client(load_notes().server) as c:
        added = await c.call_tool("add_note", {"text": "  Buy milk  "})
        assert not added.is_error
        assert added.structured_content["text"] == "Buy milk"  # trimmed

        found = await c.call_tool("search_notes", {"query": "MILK"})  # case-insensitive
        assert [n["id"] for n in found.structured_content["result"]] == [1]

        deleted = await c.call_tool("delete_note", {"note_id": 1})
        assert deleted.structured_content["id"] == 1
        found = await c.call_tool("search_notes", {"query": "milk"})
        assert found.structured_content["result"] == []


async def test_search_is_newest_first_and_respects_limit(load_notes):
    async with Client(load_notes().server) as c:
        for t in ["note a", "note b", "note c"]:
            await c.call_tool("add_note", {"text": t})
        found = await c.call_tool("search_notes", {"query": "note", "limit": 2})
        assert [n["id"] for n in found.structured_content["result"]] == [3, 2]


async def test_ids_are_never_reused_after_delete(load_notes):
    # The bug len + 1 would cause: add 1, 2, 3, delete 2, and the next id must be 4, not 3.
    async with Client(load_notes().server) as c:
        for t in ["a", "b", "c"]:
            await c.call_tool("add_note", {"text": t})
        await c.call_tool("delete_note", {"note_id": 2})
        added = await c.call_tool("add_note", {"text": "d"})
        assert added.structured_content["id"] == 4


async def test_notes_and_ids_survive_a_restart(load_notes):
    async with Client(load_notes().server) as c:
        for t in ["first", "second"]:
            await c.call_tool("add_note", {"text": t})
        await c.call_tool("delete_note", {"note_id": 2})

    async with Client(load_notes().server) as c:  # a fresh process reading the same file
        found = await c.call_tool("search_notes", {"query": "first"})
        assert [n["id"] for n in found.structured_content["result"]] == [1]
        added = await c.call_tool("add_note", {"text": "third"})
        assert added.structured_content["id"] == 3  # continues after the highest id ever saved


async def test_save_leaves_no_temp_file_behind(load_notes):
    async with Client(load_notes().server) as c:
        await c.call_tool("add_note", {"text": "x"})
    assert json.loads(load_notes.notes_file.read_text()) == {
        "next_id": 2,
        "notes": [{"id": 1, "text": "x", "created_at": json.loads(load_notes.notes_file.read_text())["notes"][0]["created_at"]}],
    }
    assert not load_notes.notes_file.with_name("notes.json.tmp").exists()


async def test_the_first_file_format_still_loads(load_notes):
    # Notes saved before the counter was stored: a plain list.
    load_notes.notes_file.write_text(json.dumps([{"id": 4, "text": "old", "created_at": "2026-10-18T18:12:57Z"}]))
    async with Client(load_notes().server) as c:
        added = await c.call_tool("add_note", {"text": "new"})
    assert added.structured_content["id"] == 5
    assert json.loads(load_notes.notes_file.read_text())["next_id"] == 6  # rewritten in the new format


def test_a_counter_below_the_saved_ids_stops_startup(load_notes):
    load_notes.notes_file.write_text(json.dumps({"next_id": 2, "notes": [{"id": 5, "text": "x", "created_at": "2026-10-18T18:12:57Z"}]}))
    with pytest.raises(ValueError, match="next_id"):
        load_notes()


def test_corrupt_file_stops_startup_and_is_left_untouched(load_notes):
    load_notes.notes_file.write_text("{not valid json")
    with pytest.raises(json.JSONDecodeError):
        load_notes()
    assert load_notes.notes_file.read_text() == "{not valid json"


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        ("add_note", {"text": "   "}, "must not be blank"),
        ("add_note", {"text": "x" * 2001}, "at most 2000 characters"),
        ("add_note", {}, "Field required"),
        ("search_notes", {"query": "a", "limit": 0}, "greater than or equal to 1"),
        ("search_notes", {"query": "a", "limit": 51}, "less than or equal to 50"),
        ("delete_note", {"note_id": 99}, "Note 99 not found"),
        ("delete_note", {"note_id": 0}, "greater than or equal to 1"),
    ],
)
async def test_bad_input_returns_a_clear_tool_error(load_notes, tool, args, expected):
    async with Client(load_notes().server) as c:
        result = await c.call_tool(tool, args)
    assert result.is_error
    assert expected in text(result)


async def test_hint_labels(load_notes):
    async with Client(load_notes().server) as c:
        hints = {t.name: t.annotations for t in (await c.list_tools()).tools}
    assert hints["search_notes"].read_only_hint is True
    assert (hints["add_note"].destructive_hint, hints["add_note"].idempotent_hint) == (False, False)
    assert (hints["delete_note"].destructive_hint, hints["delete_note"].idempotent_hint) == (True, True)
    assert all(h.open_world_hint is False for h in hints.values())
