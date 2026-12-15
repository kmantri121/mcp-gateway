-- migrate:up
-- Credentials for upstreams that need one (a GitHub token, an API key). The row holds only
-- the NAME of an environment variable; the token itself is in upstream-secrets.env, which
-- only the gateway container reads. So a database dump or a leaked database login never
-- exposes a token.
--
-- The name must start with UPSTREAM_: otherwise anyone who can edit this row could point it
-- at PGPASSWORD or REDIS_PASSWORD, and the gateway would send its own password to that server.
ALTER TABLE upstreams
    ADD COLUMN auth_env text CHECK (auth_env ~ '^UPSTREAM_[A-Z0-9_]{1,100}$'),
    -- Authorization sends "Bearer <token>"; any other header (X-API-Key) sends the token as is.
    -- Headers the MCP connection itself depends on are refused.
    ADD COLUMN auth_header text NOT NULL DEFAULT 'Authorization' CHECK (
        auth_header ~ '^[A-Za-z0-9-]{1,64}$'
        AND lower(auth_header) NOT IN (
            'host', 'content-type', 'content-length', 'accept', 'connection',
            'transfer-encoding', 'mcp-session-id', 'mcp-protocol-version', 'last-event-id'
        )
    );

-- migrate:down
ALTER TABLE upstreams DROP COLUMN auth_header, DROP COLUMN auth_env;
