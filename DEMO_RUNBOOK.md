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

**A `.env` file is required as of 2026-08-17 (NFR-06).** Copy `.env.example`
to `.env` and set `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` —
`docker-compose.yml` has no fallback default for these on purpose, so
`docker compose up` fails immediately with a clear message if `.env` is
missing:

```bash
cp .env.example .env
```

The demo values in `.env.example` (`sep_user`/`sep_pass`) work fine for a
local-only run; change them before this is ever reachable from outside your
machine. Every other variable `docker-compose.yml` sets directly in its own
`environment:` blocks, same as before — `.env.example` documents those too.

**No external API keys are required.** Ingestion reads bundled fixtures from
`services/ingestion/fixtures/`. Live connectors (EPO OPS OAuth2, ETSI login) are
described in `docs/data_sources.md` but are not implemented.

**Optional: S3 archival (FR-03).** Ingestion can also write a best-effort
archival copy of every raw record to S3, alongside (not instead of) the local
`raw_data` volume it already writes to — validation still reads from the local
volume, so this is purely additive. Off by default. To turn it on, create a
`.env` file in `sep-pipeline/` (gitignored, auto-loaded by Compose) with
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`,
`RAW_DATA_S3_BUCKET`, `RAW_DATA_S3_PREFIX` — see `.env.example`. `GET
:8001/health` reports `s3_configured`; `POST :8001/ingest`'s response reports
`records_archived_to_s3`.

### Ports used — all must be free

| Port | Service |
|---|---|
| 5432 | PostgreSQL |
| 8000 | api (registry query REST API) |
| 8001 / 8002 / 8003 | ingestion / validation / indexing |
| 8004 | ai-agents (FastAPI + LangChain) |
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
| Service builds | ~8 min | pip installs ×5 (no Node toolchain since 2026-08-24) |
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
[SEP AI Agents] Starting FastAPI agent layer on port 8004...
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

Expect `records_read: 11, records_written: 11, records_failed: 0`,
`pipeline_run_persisted: true`, and
`"sources": {"json_fixtures": 6, "etsi_csv": 5}` — the 5 comes from the
bundled `ISLD-export-sample.csv` (FR-01, real ETSI export format, see §4.1a).

### 4.1a Real ETSI CSV source (FR-01)

`services/ingestion/fixtures/etsi_csv/ISLD-export-sample.csv` ships in the
image, using the real, documented ETSI ISLD-export column layout
(`docs/data_sources.md` §1) — this is not a format invented for this repo.
To use a genuine export instead: download `ISLD-export.csv` yourself from
https://ipr.etsi.org/ (public, no login) and drop it into that same
directory (or point `ETSI_CSV_PATH` at wherever you put it), then re-run
`docker compose up --build -d ingestion`. Nothing here downloads it for
you — an automated fetch attempt against the site returned HTTP 403 (bot
detection), and working around that is out of scope.

### 4.2 Show it landed in raw storage

```bash
docker compose exec ingestion ls -la /app/data/raw
```

Eleven files: six `DEC-2026-000N.json` (JSON fixtures) and five
`ETSI-*.json` (parsed from the CSV), all owned by `appuser`.

### 4.3 Validate

```bash
curl -s -X POST http://localhost:8002/validate | python -m json.tool
```

Expect `records_valid: 8, records_rejected: 2, records_skipped_as_duplicate: 1,
overdeclarations_flagged: 4`. Two records are **designed to fail**, one from
each source — proof validation treats both formats identically:

```
"rejected": [
  {"declaration_id": "DEC-2026-0005", "errors": ["patent_number: String should have at least 1 character", "declaration_date: Input should be a valid date or datetime, invalid character in year"]},
  {"declaration_id": "ETSI-88205",    "errors": ["patent_number: String should have at least 1 character"]}
]
```

### 4.4 Show Postgres, with derived fields

```bash
docker compose exec postgres psql -U sep_user -d sep_registry -c "SELECT declaration_id, patent_number, specification_number, specification_series, technology_generation, is_overdeclaration FROM sep_records ORDER BY declaration_id;"
```

`specification_series` and `technology_generation` are **derived** by the
validation service per `docs/data_schema.md` §4, not present in the fixtures.
Two independent pairs are flagged `t` — same patent declared against two
different series: `DEC-2026-0001`/`DEC-2026-0004` (`EP3991201B1`, series 38 vs.
36, from the JSON fixtures) and `ETSI-88201`/`ETSI-88204` (`EP3789012B1`,
series 38 vs. 36, from the CSV) — the second pair exists specifically to prove
this logic runs identically regardless of source format.

### 4.5 Index

```bash
curl -s -X POST http://localhost:8003/index | python -m json.tool
```

Expect `records_indexed: 8`.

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

## 4.8 Query the registry through the public API

Added 2026-08-17. Unlike `/search` and `/candidates` on `indexing:8003`
(internal control-plane endpoints), `api:8000` is the actual public,
read-only REST API (FR-21/22/23) — it reads Postgres and Manticore directly.

**Every route below except `/health` requires an API key (NFR-07, added
2026-08-17)** — the value in your local `.env`'s `API_KEY`:

```bash
export API_KEY=$(grep '^API_KEY=' .env | cut -d= -f2)   # bash/Git Bash
```
```powershell
$env:API_KEY = (Select-String '^API_KEY=' .env).Line.Split('=')[1]   # PowerShell
```

```bash
curl -s http://localhost:8000/health | python -m json.tool
```

```bash
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/records?technology=5G&sort_by=family_size&sort_dir=desc" | python -m json.tool
```

```bash
curl -s -H "X-API-Key: $API_KEY" http://localhost:8000/records/DEC-2026-0001 | python -m json.tool
```

```bash
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/search?q=5G%20handover" | python -m json.tool
```

Missing or wrong key → `401`. `API_KEY` unset server-side (shouldn't happen —
`docker-compose.yml` requires it) → `503`, distinct from a bad key on
purpose: one means "fix your request," the other means "fix the deployment."

Filters: `company` (partial match), `standard`, `release`, `technology`,
`status` (all exact match). Sort: `sort_by=declaration_date|family_size|patent_number|declarant_company`,
`sort_dir=asc|desc`. Pagination: `limit` (max 100), `offset`.

### 4.9 Automated end-to-end verification (D8)

Everything in §4.1–§4.8 above, automated. `tests/integration/` runs the real
pipeline against your already-running stack and asserts the exact outcomes
this runbook documents by hand:

```bash
pip install -r tests/integration/requirements.txt
export API_KEY=$(grep '^API_KEY=' .env | cut -d= -f2)
pytest tests/integration -v
```

18 tests, ~5 seconds. If the stack isn't up, every test is skipped (not
failed) with a message telling you to `docker compose up` first.

---

## 5. AI agent demo

Confirm what the agents are wired to before demoing:

```bash
curl -s http://localhost:8004/config | python -m json.tool
```

```json
{
  "ollama_host": "http://ollama:11434/api",
  "ollama_base_url": "http://ollama:11434",
  "generation_model": "qwen2.5:3b",
  "embedding_model": "nomic-embed-text",
  "fallback_timeout_ms": 150000,
  "framework": "langchain"
}
```

`ollama_host` keeps its historical `/api` suffix so existing `.env` files stay
valid; `ollama_base_url` is what the Python client is actually given.

### Verified agent latency (CPU, ~6.9 tok/s, model warm)

All 9 returned genuine model output (`fallback_used: false`) on the 2026-07-31 run.

| Agent | Time | Note |
|---|---|---|
| deduplication | 4.6s | embeddings only, fastest |
| smart-triggers | 8.2s | |
| classification | 8.4s | |
| metadata-tagging | 16.8s | |
| data-drift | 31.6s | |
| over-declaration | 42.0s | |
| failure-analysis | 47.1s | |
| semantic-search | 58.2s | embedding + generation |
| **smart-ranking** | **69.1s** | **slowest — timed out twice at a 90s budget before the limit was raised to 150s** |

**Warm the model before demoing.** The first call after a cold start pays ~24s
of model load on top of generation. One throwaway call to
`/enrichment/classification` is enough.

### The one field that matters: `fallback_used`

Every agent returns `fallback_used`. **`false` = genuine model output.
`true` = canned default, no inference happened.** Point at this during the demo.

### Endpoints — all `POST`, port 8004

| Layer | Endpoint | Also called automatically by |
|---|---|---|
| Enrichment | `/enrichment/classification` | `validation` |
| Enrichment | `/enrichment/metadata-tagging` | `validation` |
| Enrichment | `/enrichment/over-declaration` | `validation` |
| Enrichment | `/enrichment/deduplication` | `validation` |
| DevOps | `/devops/smart-triggers` | `indexing` |
| DevOps | `/devops/failure-analysis` | `indexing` (on failure) |
| DevOps | `/devops/data-drift` | `ingestion` |
| Search | `/search/semantic-search` | `api` (`/search/semantic`) |
| Search | `/search/smart-ranking` | `api` (`/search/semantic?rank=true`) |

Since 2026-08-24 these are wired into the pipeline, not only callable by hand —
see [docs/ai_agent_integration.md](docs/ai_agent_integration.md). Calling them
directly, as below, still works and is the fastest way to demo one agent.

Example:

```bash
curl -s -X POST http://localhost:8004/enrichment/classification -H 'Content-Type: application/json' -d '{"declaration_id":"DEC-2026-0001","patent_title":"Radio Resource Control Connection Re-establishment for 5G NR Handover","specification_number":"TS 38.331"}' | python -m json.tool
```

### Search → agent chaining

The `api` service now does this chaining for you (one call, API-key protected):

```bash
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/search/semantic?q=5G%20handover%20latency" | python -m json.tool
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/search/semantic?q=5G%20handover&rank=true" | python -m json.tool
```

Retrieval is Manticore's; the LLM only reorders the shortlist. The `ai` block in
the response says whether re-ranking actually happened — with the agent layer
down you get the same rows `GET /search` would return.

To do it by hand instead, pull candidates and paste them into the agent:

```bash
curl -s "http://localhost:8003/candidates?q=5G%20handover&top_k=3" | python -m json.tool
```

---

## 6. Failure-mode behaviour

Agents degrade instead of crashing. `agents/shared/llm.py` wraps every call in
`execute_with_fallback()`, which on timeout, connection failure, or model output
that fails schema validation logs an audit event and returns a schema-valid
default.

The pipeline services degrade too, one level up: each probes the agent layer once
per run and skips its AI pass entirely if it is absent, so stopping `ai-agents`
mid-demo makes `/ingest`, `/validate`, and `/index` behave exactly as they did
before the AI layer existed — they just report `reachable: false`.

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

1. **No frontend / UI.** The registry query API (`api:8000`, §4.8) exists,
   is read-only (FR-21/22/23, NFR-08), and requires an API key (NFR-07) as of
   2026-08-17 — but it's one shared key, not per-caller credentials, and
   there's no UI consuming it — `curl`/Postman is the only client today.
2. **Ingestion reads bundled fixtures plus a real ETSI CSV parser (FR-01,
   §4.1a), not a live connector.** `parse_etsi_csv()` handles the genuine
   `ISLD-export.csv` column format, but nothing downloads it automatically —
   ETSI's site returned HTTP 403 on a read-only fetch attempt. EPO/USPTO
   remain unimplemented; `docs/data_sources.md` is a plan for those, not
   shipped behaviour.
3. **`python demo.py --offline` is a resilience test, not an AI demo.** It
   forces `OLLAMA_HOST` to a closed port so every agent falls back. Plain
   `python demo.py` runs live.
4. **CPU inference is slow.** Expect tens of seconds per generation agent.
   Timeout is 90 s; agents exceeding it return fallbacks.
5. **Demo credentials are still weak, just no longer hardcoded in the compose
   file.** As of 2026-08-17 (NFR-06), `POSTGRES_USER`/`PASSWORD`/`DB` come from
   a required `.env` (§1) instead of literals in `docker-compose.yml` — but
   `.env.example`'s own demo values are still `sep_user`/`sep_pass`. Change
   them in your real `.env` before this is ever reachable from outside your
   machine; the mechanism to do that safely now exists, using it is still on
   you.
6. **DVC is initialised but unused.** `.dvc/config` points at a placeholder
   `s3://your-bucket/path`. No stages are defined; `dvc repro` does nothing.
7. **No monitoring stack.** Prometheus/Grafana and the ELK stack from the tech
   stack document are not deployed. Observability today is `pipeline_runs`,
   `audit_log`, and the JSONL audit files under `/app/data/logs`.
8. **The AI path is slow — measured on this box, 2026-08-24.** `POST /validate`
   275s for 11 records (12 agent calls, no fallbacks); `POST /index` ~100s (one
   smart-triggers call); `GET /search/semantic` 120s. Every stage takes
   `?ai=false` for a fast, purely deterministic run — that is what the
   integration suite uses. Stage-level bounds are in `.env.example`.
