-- migrate:up
-- The AI agents allowed to use the gateway. Agents are disabled by stamping a date,
-- never deleted, so their audit history stays intact.
CREATE TABLE agents (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        text NOT NULL UNIQUE CHECK (name ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    owner       text NOT NULL CHECK (owner <> ''),
    created_at  timestamptz NOT NULL DEFAULT now(),
    disabled_at timestamptz  -- blank: active; a date: blocked since then
);

-- The gateway only reads agents; people change them, and each change is an event.
GRANT SELECT ON agents TO gateway;

-- migrate:down
DROP TABLE agents;
