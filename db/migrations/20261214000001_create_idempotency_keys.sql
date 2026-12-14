-- migrate:up
-- Idempotency keys: an agent may send a key with a call to a tool that isn't read-only, and
-- reuse it when it retries. The gateway claims the key here, in the same transaction as the
-- call's "started" row, so only one copy of the call is ever sent, even across two gateways.
-- A retry then waits for the first, gets its saved result, or, if the outcome is unknown, is
-- told to check first. Rows count for 24 hours; after that the key can be used again.
--
-- Not part of audit_log: a key's row changes (running, then done), and the audit log never does.
CREATE TABLE idempotency_keys (
    agent_id       bigint NOT NULL REFERENCES agents (id),
    key            text NOT NULL CHECK (length(key) BETWEEN 1 AND 255),
    -- SHA-256 of the call's tool name and arguments: the same key with a different call is a
    -- mistake, and is refused rather than answered with another call's result.
    request_hash   bytea NOT NULL CHECK (length(request_hash) = 32),
    call_id        uuid NOT NULL,                  -- the call's audit rows
    status         text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'unknown')),
    -- The answer the agent got, returned again to a retry. Only for done.
    result         jsonb,
    created_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    PRIMARY KEY (agent_id, key),
    CHECK ((status = 'done') = (result IS NOT NULL))
);

-- So deleting expired keys stays quick.
CREATE INDEX idempotency_keys_created_at ON idempotency_keys (created_at);

-- Unlike the logs, these rows are updated (running, then done) and deleted after 24 hours.
GRANT SELECT, INSERT, UPDATE, DELETE ON idempotency_keys TO gateway;

-- migrate:down
DROP TABLE idempotency_keys;
