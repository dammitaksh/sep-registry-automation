# ============================================================
# Builder Stage: Install dependencies and compile TypeScript
# ============================================================
FROM node:20.18.0-slim AS builder

WORKDIR /build

# Copy package configuration files for layer caching
COPY package*.json ./
RUN npm install

# Copy source code and TypeScript config
COPY tsconfig.json ./
COPY shared/ ./shared/
COPY enrichment/ ./enrichment/
COPY devops/ ./devops/
COPY search/ ./search/
COPY index.ts ./

# Build TypeScript to JavaScript
RUN npm run build

# Remove development dependencies
RUN npm prune --production

# ============================================================
# Runtime Stage: Slim production image running as non-root
# ============================================================
FROM node:20.18.0-slim AS runtime

WORKDIR /app

# Set production environment defaults
ENV NODE_ENV=production \
    PORT=8004 \
    OLLAMA_HOST="http://ollama:11434/api" \
    AUDIT_LOG_PATH="/app/data/logs/ai_agents_audit.log"

# Copy compiled artifacts and production node_modules from builder
COPY --from=builder --chown=node:node /build/dist ./dist
COPY --from=builder --chown=node:node /build/node_modules ./node_modules
COPY --from=builder --chown=node:node /build/package.json ./package.json

# Pre-create the audit log directory owned by the runtime user. The named volume
# mounted here inherits this ownership, so the non-root user can still write.
RUN mkdir -p /app/data/logs && chown -R node:node /app/data

# Switch to official unprivileged node user (UID 1000)
USER node

EXPOSE 8004

# Healthcheck: check Hono HTTP server liveness on /health endpoint
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD node -e "require('http').get('http://localhost:8004/health', (r) => { if (r.statusCode !== 200) process.exit(1); r.resume(); }).on('error', () => process.exit(1))"

CMD ["node", "dist/index.js"]
