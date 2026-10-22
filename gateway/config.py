"""Reads the list of upstream MCP servers from a TOML file."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

# An upstream's name becomes the prefix on its tools (notes__search_notes), so it is limited
# to characters every model API accepts, and can never contain "__", which separates the
# prefix from the tool name.
_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")


@dataclass(frozen=True)
class UpstreamConfig:
    name: str
    url: str


def load(path: Path) -> list[UpstreamConfig]:
    data = tomllib.loads(path.read_text())
    upstreams = []
    for name, table in data.get("upstreams", {}).items():
        if not _NAME.fullmatch(name):
            raise ValueError(f"Upstream name {name!r}: use lowercase letters and digits, single underscores only.")
        url = table.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError(f"Upstream {name!r} needs an http:// or https:// url.")
        upstreams.append(UpstreamConfig(name, url))
    if not upstreams:
        raise ValueError(f"No upstreams configured in {path}.")
    return upstreams
