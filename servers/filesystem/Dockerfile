# syntax=docker/dockerfile:1
# Official MCP Filesystem server (stdio only), exposed over Streamable HTTP by Supergateway.
# Build from the repo root, like the notes server:
#   docker build -f servers/filesystem/Dockerfile .

FROM node:24-slim
WORKDIR /app
COPY servers/filesystem/package.json servers/filesystem/package-lock.json ./
# npm ci installs exactly what package-lock.json lists and fails if it is out of date.
# --ignore-scripts stops dependencies from running install scripts.
# Installed as root, so the node user can run this code but not modify it.
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund && npm cache clean --force
# The only directory the server may touch. An empty volume mounted here copies this ownership.
RUN mkdir -p /projects/exports && chown node:node /projects/exports
USER node
EXPOSE 8001
# The slim image has no curl, so probe the health endpoint with Node's built-in fetch.
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["node", "-e", "fetch('http://127.0.0.1:8001/healthz').then(r => process.exit(r.ok ? 0 : 1), () => process.exit(1))"]
# --stateful keeps one Filesystem process per session instead of starting one per request.
# --healthCheck gateway checks Supergateway only, without starting an extra server each time.
ENTRYPOINT ["/app/node_modules/.bin/supergateway", \
     "--stdio", "/app/node_modules/.bin/mcp-server-filesystem /projects/exports", \
     "--outputTransport", "streamableHttp", "--stateful", \
     "--port", "8001", \
     "--healthEndpoint", "/healthz", "--healthCheck", "gateway"]
# At "info", Supergateway logs every request and response body, file contents included,
# and there is no errors-only level. So logs are off by default; compose can turn them
# on for debugging. Docker appends CMD to ENTRYPOINT, so both stay in exec form.
CMD ["--logLevel", "none"]
