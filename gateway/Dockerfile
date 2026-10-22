# syntax=docker/dockerfile:1
# Build from the repo root so the shared pyproject.toml and uv.lock are in the context:
#   docker build -f gateway/Dockerfile .

# Stage 1: install the locked dependencies into /app/.venv.
FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev

# Stage 2: runtime image with only the venv and the gateway package, no uv.
FROM python:3.12-slim
RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY gateway/ ./gateway/
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 HOST=0.0.0.0 GATEWAY_CONFIG=/app/gateway/upstreams.toml
USER app
EXPOSE 8000
# Healthy means the gateway answers; it stays healthy when an upstream is down.
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]
CMD ["python", "-m", "gateway.server"]
