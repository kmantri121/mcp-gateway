-- migrate:up
-- Every change, whether a person made it ("karan disabled agent research-bot") or the
-- gateway detected it ("gateway: upstream fs down"). Append-only, like the audit log.
CREATE TABLE events (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at           timestamptz NOT NULL DEFAULT now(),
    actor        text NOT NULL CHECK (actor <> ''),  -- a person's name, or "gateway"
    action       text NOT NULL,                      -- e.g. agent_disabled, upstream_down
    subject_type text NOT NULL,                      -- agent, api_key, upstream, or policy
    subject_name text NOT NULL,                      -- e.g. research-bot, fs
    reason       text,
    before       jsonb,                              -- e.g. {"disabled_at": null}
    after        jsonb
);

CREATE INDEX events_at ON events (at);
CREATE INDEX events_subject ON events (subject_type, subject_name, at);

GRANT SELECT, INSERT ON events TO gateway;

-- migrate:down
DROP TABLE events;
