-- migrate:up
-- Crash safety and the hash chain for audit_log.
--
-- A call to any tool that isn't read-only is only sent after a "started" row for it is saved.
-- Its full row follows later, through the gateway's queue, with the same call_id. A "started"
-- row with no full row means the gateway stopped while that call was in flight.
--
-- Full rows form one hash chain: row_hash is a SHA-256 of the row's fields and prev_hash, the
-- hash of the full row before it. "Started" rows stay out of the chain (both hashes blank),
-- so saving one never waits for the chain's lock.
ALTER TABLE audit_log ADD COLUMN call_id uuid;

ALTER TABLE audit_log DROP CONSTRAINT audit_log_decision_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_decision_check
    CHECK (decision IN ('started', 'allowed', 'denied', 'rate_limited'));

-- Every full row is in the chain; no "started" row is. Both hashes are 32 bytes (SHA-256).
-- coalesce because a CHECK that comes out NULL passes, and length(NULL) is NULL.
ALTER TABLE audit_log ADD CONSTRAINT audit_log_chain_check CHECK (
    CASE WHEN decision = 'started'
         THEN prev_hash IS NULL AND row_hash IS NULL
         ELSE coalesce(length(prev_hash), 0) = 32 AND coalesce(length(row_hash), 0) = 32
    END
);

-- A "started" row names its call, and only one "started" row may name it.
ALTER TABLE audit_log ADD CONSTRAINT audit_log_started_call_check
    CHECK (decision <> 'started' OR call_id IS NOT NULL);
CREATE UNIQUE INDEX audit_log_started_call_id ON audit_log (call_id) WHERE decision = 'started';
-- So matching each "started" row to its full row stays fast.
CREATE INDEX audit_log_call_id ON audit_log (call_id) WHERE call_id IS NOT NULL;

-- migrate:down
DROP INDEX audit_log_call_id;
DROP INDEX audit_log_started_call_id;
ALTER TABLE audit_log DROP CONSTRAINT audit_log_started_call_check;
ALTER TABLE audit_log DROP CONSTRAINT audit_log_chain_check;
ALTER TABLE audit_log DROP CONSTRAINT audit_log_decision_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_decision_check
    CHECK (decision IN ('allowed', 'denied', 'rate_limited'));
ALTER TABLE audit_log DROP COLUMN call_id;
