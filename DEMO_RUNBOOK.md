# SEP Pipeline — Demo Runbook

Everything needed to bring this stack up on a clean machine and drive it live.
Verified end-to-end on Windows 11 + Docker Desktop 28.5.1, CPU-only, on 2026-07-29.

> **Read this first:** the `--offline` flag on the agent demo deliberately points
> Ollama at a dead port so every agent returns a canned fallback. It proves
> resilience, **not** model capability. Never run it as your AI demo. See
> [Known limitations](#8-known-limitations--not-working-yet).

---

## 1. Prerequisites

| Requirement | Why | Check |
|---|---|---|
| Docker Desktop running | Everything is containerised | `docker info` must print a Server version |
| ~12 GB free disk | Images ~6 GB + models ~2.2 GB + volumes | `docker system df` |
| Internet on first run | Pulls images and Ollama models | — |

**No `.env` file is required.** `docker-compose.yml` sets every variable in its own
`environment:` blocks. `.env.example` documents them for a deployed environment.

**No external API keys are required.** Ingestion reads bundled fixtures from
`services/ingestion/fixtures/`. Live connectors (EPO OPS OAuth2, ETSI login) are
described in `docs/data_sources.md` but are not implemented.

### Ports used — all must be free

| Port | Service |
|---|---|
| 5432 | PostgreSQL |
| 8001 / 8002 / 8003 | ingestion / validation / indexing |
| 8004 | ai-agents (Hono) |
| 9306 / 9308 / 9312 | Manticore SQL / HTTP / binary |
| 11434 | Ollama |

Check on Windows:

```bash
powershell -Command "5432,8001,8002,8003,8004,9306,9308,9312,11434 | ForEach-Object { if (Get-NetTCPConnection -LocalPort $_ -State Listen -ErrorAction SilentlyContinue) { \"$_ IN USE\" } else { \"$_ free\" } }"
```

---

## 2. Cold start

Run from `sep-pipeline/`.

```bash
docker compose down -v --remove-orphans
```

```bash
docker compose up --build -d
```

### Expected timeline (first run, cold cache)

| Phase | Duration | What you'll see |
|---|---|---|
| Image pulls | 3–6 min | ollama image alone is 3.1 GB |
| Service builds | ~10 min | pip installs ×3, `npm install` + `tsc` |
| postgres / manticore / ollama healthy | ~20 s after start | — |
| ingestion → validation → indexing healthy | ~30–70 s, sequential | Chain is health-gated, not timed |
| `ollama-init` pulls models | ~5–7 min | 1.9 GB + 274 MB |
| ai-agents healthy | right after `ollama-init` exits 0 | — |

**Total first run: roughly 25 minutes.** Subsequent `up` with warm cache and
populated `ollama_cache` volume: under a minute.

`ollama-init` is a one-shot bootstrap. `Exited (0)` is success, not a failure.

### Verify — every service must say `healthy`

```bash
docker compose ps -a
```

Expected:

```
SERVICE           STATE     STATUS
ai-agents         running   Up 28 seconds (healthy)
indexing          running   Up 7 minutes (healthy)
ingestion         running   Up 7 minutes (healthy)
manticoresearch   running   Up 8 minutes (healthy)
ollama            running   Up 8 minutes (healthy)
ollama-init       exited    Exited (0) 28 seconds ago
postgres          running   Up 8 minutes (healthy)
validation        running   Up 7 minutes (healthy)
```

Confirm the agent layer found its models:

```bash
docker compose logs ai-agents | tail -5
```

```
[SEP AI Agents Smoke Test] Ollama responded OK. Available models: [ 'nomic-embed-text:latest', 'qwen2.5:3b' ]
[SEP AI Agents Smoke Test] SUCCESS: All required models present. Proceeding to boot HTTP server...
[SEP AI Agents] Starting Hono HTTP microservice layer on port 8004...
```

---

## 3. Models

`ollama-init` pulls these automatically. To pull manually:

```bash
docker compose exec ollama ollama pull qwen2.5:3b
```

```bash
docker compose exec ollama ollama pull nomic-embed-text
```

`qwen2.5:3b` (~1.9 GB) is the CPU-friendly default. On a GPU box you can raise
quality by setting `OLLAMA_GENERATION_MODEL=qwen2.5:7b` on the `ai-agents`
service and uncommenting the `deploy:` GPU block on `ollama` (requires NVIDIA
Container Toolkit). The startup check reads the configured model names, so no
code change is needed.

---

## 4. Pipeline demo — data actually flowing

### 4.1 Ingest

```bash
curl -s -X POST http://localhost:8001/ingest | python -m json.tool
```

Expect `records_read: 5, records_written: 5, records_failed: 0` and
`pipeline_run_persisted: true`.

### 4.2 Show it landed in raw storage

```bash
docker compose exec ingestion ls -la /app/data/raw
```

Five `DEC-2026-000N.json` files owned by `appuser`.

### 4.3 Validate

```bash
curl -s -X POST http://localhost:8002/validate | python -m json.tool
```

Expect `records_valid: 4, records_rejected: 1, overdeclarations_flagged: 2`.
`DEC-2026-0005` is **designed to fail** — it proves validation is real:

```
"errors": [
  "patent_number: String should have at least 1 character",
  "declaration_date: Input should be a valid date or datetime, invalid character in year"
]
```

### 4.4 Show Postgres, with derived fields

```bash
docker compose exec postgres psql -U sep_user -d sep_registry -c "SELECT declaration_id, patent_number, specification_number, specification_series, technology_generation, is_overdeclaration FROM sep_records ORDER BY declaration_id;"
```

`specification_series` and `technology_generation` are **derived** by the
validation service per `docs/data_schema.md` §4, not present in the fixtures.
`DEC-2026-0001` and `DEC-2026-0004` are flagged `t` — same patent `EP3991201B1`
declared against both series 38 and 36.

### 4.5 Index

```bash
curl -s -X POST http://localhost:8003/index | python -m json.tool
```

Expect `records_indexed: 4`.

### 4.6 Query Manticore directly (bypasses our service — strongest proof)

```bash
docker compose exec manticoresearch mysql -h127.0.0.1 -P9306 -e "SELECT declaration_id, patent_number, patent_title, weight() FROM sep_records WHERE MATCH('5G handover') ORDER BY weight() DESC;"
```

### 4.7 Show the audit trail

```bash
docker compose exec postgres psql -U sep_user -d sep_registry -c "SELECT run_id, stage, status, records_input, records_output, records_failed FROM pipeline_runs ORDER BY started_at;"
```

```bash
docker compose exec postgres psql -U sep_user -d sep_registry -c "SELECT id, table_name, record_id, action, changed_by FROM audit_log ORDER BY id LIMIT 10;"
```

`audit_log` rows are written by a Postgres trigger, not application code.

---

## 5. AI agent demo

Confirm what the agents are wired to before demoing:

```bash
curl -s http://localhost:8004/config | python -m json.tool
```

```json
{
  "ollama_host": "http://ollama:11434/api",
  "generation_model": "qwen2.5:3b",
  "embedding_model": "nomic-embed-text",
  "fallback_timeout_ms": 90000
}
```

### The one field that matters: `fallback_used`

Every agent returns `fallback_used`. **`false` = genuine model output.
`true` = canned default, no inference happened.** Point at this during the demo.

### Endpoints — all `POST`, port 8004

| Layer | Endpoint |
|---|---|
| Enrichment | `/enrichment/classification` |
| Enrichment | `/enrichment/metadata-tagging` |
| Enrichment | `/enrichment/over-declaration` |
| Enrichment | `/enrichment/deduplication` |
| DevOps | `/devops/smart-triggers` |
| DevOps | `/devops/failure-analysis` |
| DevOps | `/devops/data-drift` |
| Search | `/search/semantic-search` |
| Search | `/search/smart-ranking` |

Example:

```bash
curl -s -X POST http://localhost:8004/enrichment/classification -H 'Content-Type: application/json' -d '{"declaration_id":"DEC-2026-0001","patent_title":"Radio Resource Control Connection Re-establishment for 5G NR Handover","specification_number":"TS 38.331"}' | python -m json.tool
```

### Search → agent chaining

Pull real candidates out of Manticore, then re-rank them with the LLM:

```bash
curl -s "http://localhost:8003/candidates?q=5G%20handover&top_k=3" | python -m json.tool
```

Feed that `candidate_records` array into `/search/semantic-search`.

---

## 6. Failure-mode behaviour

Agents degrade instead of crashing. `shared/ollama.ts` wraps every call in
`executeWithFallback`, which on timeout or connection failure logs an audit
event and returns a schema-valid default.

Kill Ollama mid-demo:

```bash
docker compose stop ollama
```

Agents keep returning HTTP 200 with `fallback_used: true`. Recover with:

```bash
docker compose start ollama
```

Inspect fallback audit events:

```bash
docker compose exec ai-agents cat /app/data/logs/ai_agents_audit.log
```

---

## 7. If X breaks, do Y

| Symptom | Cause | Fix |
|---|---|---|
| `docker info` errors on `//./pipe/dockerDesktopLinuxEngine` | Docker Desktop not started | Launch Docker Desktop, wait for the whale icon |
| `ai-agents` exits immediately, log says `Required Ollama models missing` | `ollama-init` didn't finish | `docker compose up -d ollama-init` then `docker compose up -d ai-agents` |
| `ai-agents` stuck in `Created` | Waiting on `ollama-init` — normal during first pull | `docker compose logs ollama-init` to watch progress |
| Every agent returns `fallback_used: true` | Ollama unreachable, model missing, or inference exceeded timeout | `curl localhost:11434/api/tags`; raise `FALLBACK_TIMEOUT_MS`; check `docker compose logs ai-agents` for `Fallback triggered:` |
| Agents very slow (30 s+) | CPU inference | Expected. Use `qwen2.5:3b`, keep prompts short, or enable GPU |
| `validation` returns `raw zone is empty` | Ingestion not run | `curl -X POST localhost:8001/ingest` first |
| `indexing` returns `processed zone is empty` | Validation not run | `curl -X POST localhost:8002/validate` first |
| `indexing` returns 503 `Manticore unavailable` | Search engine down | `docker compose ps manticoresearch`, `docker compose restart manticoresearch` |
| Port already allocated | Conflict with a local Postgres/Elasticsearch | Stop the local service, or remap the left side of `ports:` in compose |
| `ls: cannot access 'C:/Program Files/Git/app/...'` | Git Bash rewrites container paths | Prefix with `MSYS_NO_PATHCONV=1` |
| Postgres schema changes not applied | `init.sql` only runs on first volume creation | `docker compose down -v` then `up` |

### Full reset

```bash
docker compose down -v --remove-orphans && docker compose up --build -d
```

This wipes the `ollama_cache` volume too, forcing a re-pull of ~2.2 GB of models.
To keep the models, remove only the data volumes instead:

```bash
docker compose down && docker volume rm sep-pipeline_pgdata sep-pipeline_manticore_data sep-pipeline_raw_data sep-pipeline_processed_data
```

---

## 8. Known limitations — not working yet

Be upfront about these rather than getting caught out live.

1. **No API layer or frontend.** `docs/architecture.md` describes an API_Layer;
   it does not exist. `fastapi` is a dependency but there is no aggregate API
   service and no UI. The three pipeline services expose their own endpoints,
   which is what this runbook drives — that is not the same thing.
2. **Ingestion reads bundled fixtures only.** No live ETSI/EPO/USPTO connector
   is implemented. `docs/data_sources.md` is a plan, not shipped behaviour.
3. **`npm run demo -- --offline` is a resilience test, not an AI demo.** It
   forces `OLLAMA_HOST` to a closed port so every agent falls back. The default
   `npm run demo` runs live.
4. **CPU inference is slow.** Expect tens of seconds per generation agent.
   Timeout is 90 s; agents exceeding it return fallbacks.
5. **Demo credentials are hardcoded.** `sep_user`/`sep_pass` sit in
   `docker-compose.yml`. Local-only. Must change before any shared deployment.
6. **DVC is initialised but unused.** `.dvc/config` points at a placeholder
   `s3://your-bucket/path`. No stages are defined; `dvc repro` does nothing.
7. **No monitoring stack.** Prometheus/Grafana and the ELK stack from the tech
   stack document are not deployed. Observability today is `pipeline_runs`,
   `audit_log`, and the JSONL audit files under `/app/data/logs`.
8. **No automated tests run in CI for the new services.** `tests/` at the repo
   root is empty; `services/ai-agents/tests/fallback.test.ts` exists but is not
   wired into `.github/workflows/`.
