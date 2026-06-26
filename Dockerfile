# syntax=docker/dockerfile:1
# Multi-stage production image for mcp-tradingview-server
FROM python:3.12-slim AS builder
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends gcc && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml .
COPY README.md .
RUN python -m venv /venv && /venv/bin/pip install --upgrade pip && /venv/bin/pip install .

FROM python:3.12-slim AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/* && groupadd --system app && useradd --system --gid app --create-home app
WORKDIR /app
COPY --from=builder /venv /venv
ENV PATH=/venv/bin:$PATH
COPY . .
USER app
ENV FASTMCP_PORT=8001
EXPOSE 8001
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD curl -f http://localhost:8001/health || curl -f http://localhost:8001 || exit 1
CMD mcp-tradingview --transport http --host 0.0.0.0 --port 8001
