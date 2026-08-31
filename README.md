# SEP Data Lifecycle Pipeline

An automated pipeline for ingesting, validating, enriching, and indexing
**Standard Essential Patent (SEP)** declarations, with a local-LLM agent layer
that enriches records and explains its own decisions.

Everything runs locally in Docker, on open-source components, with no external
API keys required.

---

## What it actually is

Five FastAPI services, a Postgres registry, a Manticore full-text index, and a
local Ollama runtime:

| Service | Port | What it does |
|---|---|---|
| `ingestion` | 8001 | Lands declarations into the raw zone from bundled JSON fixtures and real ETSI `ISLD-export.csv` files. Optional S3 archival. |
| `validation` | 8002 | Enforces the canonical schema, derives fields, deduplicates, flags over-declarations, upserts into Postgres. Calls the enrichment agents to fill gaps the rules can't. |
| `indexing` | 8003 | Pushes validated records into Manticore and exposes control-plane search. |
| `api` | 8000 | The public read-only REST query layer over Postgres + Manticore. API-key protected. |
| `ai-agents` | 8004 | Nine LangChain agents over local Ollama models, in three layers (enrichment, devops, search). |

The whole stack is Python. The agent layer was TypeScript until 2026-08-24 —
see [decisions.md](decisions.md) for why it moved.

## Running it

```bash
cd sep-pipeline
cp .env.example .env      # required — compose fails loudly without it
docker compose up --build -d
```

First run takes ~25 minutes (Ollama pulls ~2.2GB of models); after that, under a
minute. Then drive the pipeline by hand, in order:

```bash
curl -s -X POST http://localhost:8001/ingest   | python -m json.tool
curl -s -X POST http://localhost:8002/validate | python -m json.tool
curl -s -X POST http://localhost:8003/index    | python -m json.tool
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/records?technology=5G" | python -m json.tool
```

`POST /validate` calls the AI agents and can take minutes on CPU. Add `?ai=false`
for a fast, purely deterministic run.

### The dashboard

```
http://localhost:8000/ui
```

A single self-contained page served by `services/api` — no build step, no npm,
no CDN. It paste-prompts for the `API_KEY` from your `.env` (stored in
localStorage, sent as the `X-API-Key` header, never in a URL) and then reads
only this service's own read-only routes.

Five tabs: **Overview** (KPIs and breakdowns from `GET /stats`), **Records**
(all five FR-16 filters, four sort columns, pagination, click-through to a
record), **Search** (BM25 via Manticore), **Pipeline runs** (the `pipeline_runs`
ledger), and **Agent workflows** — a map of all nine agents showing which stage
calls each one and, more usefully, *when each actually fires*: four are
conditional, two are dormant in a routine green run, and one has its answer
discarded by design.

`GET /ui` itself needs no key — it returns markup, not data, and a browser has
to load the page before anyone can type a key into it. Every route it then
calls is gated exactly as before.

Or let Airflow do it. Since 2026-08-26 the stack ships an optional scheduler
that makes those same three calls at 02:00 UTC daily, with retries and a run
history — UI at http://localhost:8081 (`admin`/`admin`). The services are
unchanged and every stage stays runnable by hand; see
[AIRFLOW_SETUP.md](AIRFLOW_SETUP.md).

Or let DVC do it, and version the dataset while it runs. `dvc repro` drives the
same three endpoints, snapshots both data zones onto the host, records content
hashes in `dvc.lock`, and skips any stage whose inputs have not changed:

```bash
pip install "dvc==3.67.1" dvc-s3
dvc repro          # ingest -> validate -> index, skipping what is unchanged
dvc metrics show   # record counts for this dataset version
dvc push           # upload it to S3 (see docs/DVC_SETUP.md for credentials)
```

**[DEMO_RUNBOOK.md](DEMO_RUNBOOK.md) is the real "how do I run this" document** —
exact commands, expected output, and a troubleshooting table.

## Where to read next

| If you want to know... | Read |
|---|---|
| How do I run it, and what should I see? | [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md) |
| How do I run it on a schedule instead of by hand? | [AIRFLOW_SETUP.md](AIRFLOW_SETUP.md) |
| How are datasets versioned, and how do I restore an old one? | [docs/DVC_SETUP.md](docs/DVC_SETUP.md) |
| How do I deploy it to Kubernetes, and how do I roll back? | [deploy/README.md](deploy/README.md) |
| What calls what, in what order, with line numbers? | [flow.md](flow.md) |
| *Why* is it built this way? | [decisions.md](decisions.md) |
| How is the AI layer wired into the pipeline, and what is it not allowed to do? | [docs/ai_agent_integration.md](docs/ai_agent_integration.md) |
| What's the canonical record schema? | [docs/data_schema.md](docs/data_schema.md) |
| Which requirements are actually met, with evidence? | [docs/DELIVERABLES_AUDIT.md](docs/DELIVERABLES_AUDIT.md) |
| Why Manticore and not Elasticsearch? | [docs/OPEN_SOURCE_AUDIT.md](docs/OPEN_SOURCE_AUDIT.md) |

Note that [docs/architecture.md](docs/architecture.md) is partly aspirational —
`flow.md` is the accurate map of what exists.

## The AI layer, briefly

Nine agents, each a LangChain chain over a local Ollama model
(`qwen2.5:3b` + `nomic-embed-text`), each with a deterministic fallback:

```bash
curl -s http://localhost:8004/config | python -m json.tool          # what it's wired to
cd services/ai-agents && python demo.py                             # run all 9 live
cd services/ai-agents && python demo.py --offline                   # prove they degrade
```

Two rules the integration is built around, both enforced by tests:

- **The agents advise, they don't decide.** They fill fields the deterministic
  rules left empty; they never overwrite a derived value, never drop a record,
  never set the over-declaration flag, and never steer an index run.
- **A missing agent layer changes nothing.** Every call is best-effort. Turn it
  off (`AI_AGENTS_ENABLED=false`) or simply don't start it, and every stage
  behaves exactly as it did before the AI layer existed.

## Tests

```bash
cd services/ingestion  && pip install -r requirements.txt && pytest tests/ -v   # 34
cd services/validation && pip install -r requirements.txt && pytest tests/ -v   # 81
cd services/api        && pip install -r requirements.txt && pytest tests/ -v   # 43
cd services/indexing   && pip install -r requirements.txt && pytest tests/ -v   # 14
cd services/ai-agents  && pip install -r requirements.txt && pytest tests/ -v   # 32
```

All five suites are offline — no Docker, no database, no Ollama. The agent suite
points `OLLAMA_HOST` at a closed port on purpose: it proves the degradation
contract, never model quality.

The integration suite needs the stack already running:

```bash
export API_KEY=$(grep '^API_KEY=' .env | cut -d= -f2)
pip install -r tests/integration/requirements.txt
pytest tests/integration -v   # 22 tests against the live stack
```

All six run in CI ([.github/workflows/pipeline.yml](.github/workflows/pipeline.yml)).
