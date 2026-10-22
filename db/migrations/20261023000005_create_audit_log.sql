-- migrate:up
-- One row for every agent request, whatever happened: allowed, denied, failed, or unknown.
-- Append-only: the gateway can add rows and read them, but never change or delete them,
-- so even a compromised gateway can't erase the trail.
CREATE TABLE audit_log (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    agent_id    bigint REFERENCES agents (id),    -- blank when the API key was invalid
    api_key_id  bigint REFERENCES api_keys (id),
    tool_name   text NOT NULL,                    -- as the agent sent it, e.g. fs__write_file
    upstream_id bigint REFERENCES upstreams (id), -- blank when the tool didn't match one
    decision    text NOT NULL CHECK (decision IN ('allowed', 'denied', 'rate_limited')),
    result      text CHECK (result IN ('ok', 'tool_error', 'unavailable', 'unknown')),
    reason      text,
    latency_ms  integer CHECK (latency_ms >= 0),
    -- Secrets blanked out. Large values are stored as size plus SHA-256, never the data:
    -- {"content": "<1048576 bytes, sha256 a91f...>"}
    arguments   jsonb,
    -- Tamper check (filled in week 2): each row stores the previous row's hash.
    prev_hash   bytea,
    row_hash    bytea,
    -- Only allowed calls have a result; denied ones never reached an upstream.
    CHECK ((decision = 'allowed') = (result IS NOT NULL))
);

-- So "this agent, today" and "everything since 9am" stay fast at any size.
CREATE INDEX audit_log_at ON audit_log (at);
CREATE INDEX audit_log_agent_id_at ON audit_log (agent_id, at);

GRANT SELECT, INSERT ON audit_log TO gateway;

-- migrate:down
DROP TABLE audit_log;
