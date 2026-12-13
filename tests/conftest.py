import importlib.util
from pathlib import Path

import anyio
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


class FakeRedis:
    """Stands in for redis-py's client. Each test sets what the rate-limit script answers
    ([0, 0] is "taken"), how slowly, or which error, and what run_id Redis reports."""

    def __init__(self):
        self.answer = [0, 0]
        self.error: Exception | None = None
        self.delay = 0.0
        self.run_id = "run-1"
        self.calls = []  # (keys, args) of each script call
        self.pings = 0  # connections opened in advance (Buckets.warm)

    def register_script(self, source):
        async def script(keys, args):
            self.calls.append((keys, args))
            await anyio.sleep(self.delay)
            if self.error:
                raise self.error
            return self.answer
        return script

    async def ping(self):
        self.pings += 1
        await anyio.sleep(self.delay)
        if self.error:
            raise self.error
        return True

    async def info(self, section):
        await anyio.sleep(self.delay)
        if self.error:
            raise self.error
        return {"run_id": self.run_id}

    async def aclose(self):
        pass


@pytest.fixture
def fake_redis():
    return FakeRedis()
