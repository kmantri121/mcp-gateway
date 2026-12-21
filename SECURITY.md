# Security

The gateway's job is access control, so security reports are welcome.

## Reporting a problem

Please report it privately through GitHub: **Security → Report a vulnerability** on this repository ([direct link](https://github.com/kmantri121/mcp-gateway/security/advisories/new)). Don't open a public issue.

Include what you found, how to reproduce it, and what an attacker could do with it. You'll get a reply within 7 days.

## Scope

In scope: anything that lets a caller get past a step the gateway promises (API key, permission, rate limit, audit log), read another agent's data or an upstream's token, or change the audit log without it showing.

Known limits, already documented in the README's threat model: keys don't expire, the rate limiter fails open if Redis is unreachable, and tool results pass through unchanged.

Please don't load-test or attack the live demo server; run the stack locally instead (`docker compose up -d --build`).

## Supported versions

Only the latest release gets fixes.
