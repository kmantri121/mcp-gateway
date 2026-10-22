-- migrate:up
-- API keys agents use to call the gateway. Only a SHA-256 hash of each key is stored: the
-- key is shown once when created, so a database leak doesn't leak working keys. Plain
-- SHA-256 (not bcrypt) is enough because keys are long and random, not human passwords.
-- An agent can hold several keys, so a new one can go live before the old one is revoked.
CREATE TABLE api_keys (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    agent_id   bigint NOT NULL REFERENCES agents (id),
    key_hash   bytea NOT NULL UNIQUE CHECK (octet_length(key_hash) = 32),
    key_prefix text NOT NULL,  -- first characters, e.g. "gw_a1b2", to tell keys apart
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz     -- blank: works; a date: revoked since then
);

CREATE INDEX api_keys_agent_id ON api_keys (agent_id);

GRANT SELECT ON api_keys TO gateway;

-- migrate:down
DROP TABLE api_keys;
