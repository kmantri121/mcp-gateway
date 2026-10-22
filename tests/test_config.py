"""Gateway config: upstream names become tool prefixes, so bad ones must be rejected."""

import pytest

from gateway import config


def write(tmp_path, body):
    path = tmp_path / "upstreams.toml"
    path.write_text(body)
    return path


def test_loads_upstreams_in_order(tmp_path):
    path = write(tmp_path, '[upstreams.notes]\nurl = "http://notes:8000/mcp"\n\n[upstreams.fs]\nurl = "https://fs/mcp"\n')
    assert config.load(path) == [
        config.UpstreamConfig("notes", "http://notes:8000/mcp"),
        config.UpstreamConfig("fs", "https://fs/mcp"),
    ]


@pytest.mark.parametrize("name", ["Notes", "a__b", "_x", "x_", "9lives", "my-server", "a.b"])
def test_rejects_names_that_would_break_tool_prefixes(tmp_path, name):
    path = write(tmp_path, f'[upstreams."{name}"]\nurl = "http://x/mcp"\n')
    with pytest.raises(ValueError, match="lowercase letters"):
        config.load(path)


@pytest.mark.parametrize("url", ['"ftp://x"', '"notes:8000"', "42"])
def test_rejects_urls_that_are_not_http(tmp_path, url):
    path = write(tmp_path, f"[upstreams.notes]\nurl = {url}\n")
    with pytest.raises(ValueError, match="http"):
        config.load(path)


def test_rejects_an_empty_config(tmp_path):
    with pytest.raises(ValueError, match="No upstreams"):
        config.load(write(tmp_path, ""))


def test_the_shipped_config_is_valid():
    names = [u.name for u in config.load(config.Path("gateway/upstreams.toml"))]
    assert names == ["notes", "fs"]
