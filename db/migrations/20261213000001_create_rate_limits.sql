-- migrate:up
-- Rate-limit overrides. Every call takes a token from two buckets: the agent's overall
-- bucket and its bucket for that one tool. A row here sets one of those for one agent; with
-- no row, the gateway's defaults apply (120 calls a minute overall, 60 per tool).
CREATE TABLE rate_limits (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    agent_id    bigint NOT NULL REFERENCES agents (id),
    upstream_id bigint REFERENCES upstreams (id),  -- blank, with tool_name: the agent's overall limit
    tool_name   text CHECK (tool_name <> ''),       -- the upstream's own tool name
    -- The bucket holds this many calls and refills at this many a minute.
    per_minute  integer NOT NULL CHECK (per_minute BETWEEN 1 AND 1000000),
    created_at  timestamptz NOT NULL DEFAULT now(),
    -- One tool (both set) or overall (both blank); there's no "every tool on an upstream" limit.
    CHECK ((upstream_id IS NULL) = (tool_name IS NULL)),
    -- NULLS NOT DISTINCT: a plain UNIQUE treats blanks as different, so it would allow two
    -- overall limits for one agent.
    UNIQUE NULLS NOT DISTINCT (agent_id, upstream_id, tool_name)
);

GRANT SELECT ON rate_limits TO gateway;

-- migrate:down
DROP TABLE rate_limits;
