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
# Runtime Stage: Slim production image running as non-root
# ============================================================
FROM python:3.11.9-slim-bookworm AS runtime

WORKDIR /app

RUN groupadd -r appgroup && useradd -r -g appgroup -u 1000 appuser

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# OLLAMA_HOST keeps its historical /api suffix so existing .env files stay
# valid; agents/shared/llm.py strips it for the Python ollama client.
ENV PORT=8004 \
    OLLAMA_HOST="http://ollama:11434/api" \
    OLLAMA_GENERATION_MODEL="qwen2.5:3b" \
    OLLAMA_EMBEDDING_MODEL="nomic-embed-text" \
    AUDIT_LOG_PATH="/app/data/logs/ai_agents_audit.log" \
    PYTHONUNBUFFERED=1

COPY --chown=appuser:appgroup . .

# Pre-create the audit log directory owned by the runtime user. The named volume
# mounted here inherits this ownership, so the non-root user can still write.
RUN mkdir -p /app/data/logs && chown -R appuser:appgroup /app/data

USER appuser

EXPOSE 8004

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8004/health', timeout=3).status == 200 else 1)"

CMD ["python", "main.py"]
