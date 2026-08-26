# ============================================================
# Builder Stage: Install dependencies into a virtualenv
# ============================================================
FROM python:3.11.9-slim-bookworm AS builder

WORKDIR /build

RUN apt-get update && \
    apt-get install -y --no-install-recommends build-essential gcc && \
    rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# ============================================================
# Runtime Stage: Slim production image without build tools
# ============================================================
FROM python:3.11.9-slim-bookworm AS runtime

WORKDIR /app

RUN groupadd -r appgroup && useradd -r -g appgroup -u 1000 appuser

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Environment-specific defaults (overridden by docker-compose / runtime ENV)
ENV DATABASE_URL="postgresql://sep_user:sep_pass@localhost:5432/sep_registry" \
    MANTICORE_URL="http://localhost:9308" \
    INDEX_NAME="sep_records" \
    PORT=8000 \
    PYTHONUNBUFFERED=1

COPY --chown=appuser:appgroup . .

# No local data directories -- this service is stateless: every read goes
# over the network to Postgres or Manticore, nothing is written to disk.
USER appuser

EXPOSE 8000

# Healthcheck: HTTP liveness of the FastAPI application. Backend reachability
# is reported inside the payload rather than gating liveness (see main.py's
# /health docstring) -- same pattern as `indexing`.
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health', timeout=3).status == 200 else 1)"

CMD ["python", "main.py"]
