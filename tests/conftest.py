import importlib.util
from pathlib import Path

import pytest

NOTES_SERVER = Path(__file__).resolve().parent.parent / "servers" / "notes" / "server.py"


@pytest.fixture
def anyio_backend():
    # Async tests run on asyncio, like the servers themselves.
    return "asyncio"


@pytest.fixture
def load_notes(tmp_path, monkeypatch):
    """Import a fresh copy of the notes server, saving to a file in this test's temp folder.

    The server loads its notes when imported, so each call gives a new server process's
    view of the file: call it twice to simulate a restart.
    """
    notes_file = tmp_path / "notes.json"
    monkeypatch.setenv("NOTES_FILE", str(notes_file))

    def load():
        spec = importlib.util.spec_from_file_location("notes_server", NOTES_SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    load.notes_file = notes_file
    return load
