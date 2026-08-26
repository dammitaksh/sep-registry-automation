# ============================================================
# Builder Stage: Install dependencies into a virtualenv
# ============================================================
FROM python:3.11.9-slim-bookworm AS builder

WORKDIR /build

# Install build dependencies required for compiling Python packages
RUN apt-get update && \
    apt-get install -y --no-install-recommends build-essential gcc && \
    rm -rf /var/lib/apt/lists/*

# Create virtual environment
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Copy dependencies file first for layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# ============================================================
# Runtime Stage: Slim production image without build tools
# ============================================================
FROM python:3.11.9-slim-bookworm AS runtime

WORKDIR /app

# Create a non-root user and group
RUN groupadd -r appgroup && useradd -r -g appgroup -u 1000 appuser

# Copy virtual environment from builder stage
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Environment-specific defaults (overridden by docker-compose / runtime ENV)
ENV DATABASE_URL="postgresql://sep_user:sep_pass@localhost:5432/sep_registry" \
    MANTICORE_URL="http://localhost:9308" \
    FIXTURES_PATH="/app/fixtures" \
    ETSI_CSV_PATH="/app/fixtures/etsi_csv" \
    RAW_DATA_PATH="/app/data/raw" \
    AUDIT_LOG_PATH="/app/data/logs/ingestion_audit.log" \
    PORT=8001 \
    PYTHONUNBUFFERED=1

# Copy application source code with appropriate ownership
COPY --chown=appuser:appgroup . .

# Pre-create data directories owned by the runtime user. Named volumes mounted
# at these paths inherit this ownership, so the non-root user stays able to write.
RUN mkdir -p /app/data/raw /app/data/logs && \
    chown -R appuser:appgroup /app/data

# Switch to non-root user
USER appuser

EXPOSE 8001

# Healthcheck: HTTP liveness of the FastAPI application
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8001/health', timeout=3).status == 200 else 1)"

CMD ["python", "main.py"]
