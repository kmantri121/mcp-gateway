-- migrate:up
-- Allow or deny rules: this agent, on this upstream, this tool (or all its tools).
-- Deny beats allow. With no matching rule, the gateway's defaults apply: reads allowed,
-- writes and destructive tools denied.
CREATE TABLE policies (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    agent_id    bigint NOT NULL REFERENCES agents (id),
    upstream_id bigint NOT NULL REFERENCES upstreams (id),
    tool_name   text,  -- the upstream's own tool name; blank means every tool on that upstream
    effect      text NOT NULL CHECK (effect IN ('allow', 'deny')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    -- One rule per agent, upstream, and tool. NULLS NOT DISTINCT also makes the
    -- "every tool" rule unique, which a plain UNIQUE would not.
    UNIQUE NULLS NOT DISTINCT (agent_id, upstream_id, tool_name)
);

GRANT SELECT ON policies TO gateway;

-- migrate:down
DROP TABLE policies;
