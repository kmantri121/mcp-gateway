-- migrate:up
-- The MCP servers behind the gateway. The name is also the tool prefix (notes__search_notes),
-- so it follows the same rule as gateway/config.py: lowercase letters and digits, single
-- underscores only, never "__". Replaces gateway/upstreams.toml once the gateway reads the
-- database (week 2).
CREATE TABLE upstreams (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        text NOT NULL UNIQUE CHECK (name ~ '^[a-z][a-z0-9]*(_[a-z0-9]+)*$'),
    url         text NOT NULL CHECK (url ~ '^https?://'),
    created_at  timestamptz NOT NULL DEFAULT now(),
    disabled_at timestamptz
);

GRANT SELECT ON upstreams TO gateway;

-- migrate:down
DROP TABLE upstreams;
