-- migrate:up
-- The two demo upstreams, so a fresh stack starts with them. Before this, they were listed
-- in gateway/upstreams.toml. To add, change, or disable one now, edit this table; the
-- gateway picks it up within 30 seconds, without a restart.
INSERT INTO upstreams (name, url) VALUES
    ('notes', 'http://notes:8001/mcp'),
    ('fs', 'http://filesystem:8001/mcp')
ON CONFLICT (name) DO NOTHING;

-- migrate:down
DELETE FROM upstreams WHERE name IN ('notes', 'fs');
