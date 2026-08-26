# flow.md — How this application actually runs

This is the execution map: entry points, boot order, and exactly what calls what,
in what order, with file:line references. It complements [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md)
(exact commands + expected output + troubleshooting) rather than duplicating it —
read that for "how do I run this", read this for "what happens when I do".

Verified against the code on 2026-08-24. Where a doc elsewhere in the repo disagrees
with what the code actually does, that's called out explicitly below — don't trust
a doc over this file without re-checking the source.

---

## 1. The one command that runs everything

```bash
cd sep-pipeline
cp .env.example .env   # first time only — required since 2026-08-17 (NFR-06), see §7
docker compose up --build -d
```

`docker-compose.yml` **is** the real entry point of this application. There is no
orchestrator script, no `make`, no top-level `run.sh`. Eight containers come up,
gated by healthchecks (§2), and then you drive the pipeline by hand with `curl`
(§3) because there is no scheduler wiring the stages together (§4 explains why
that matters).

Root-level `main.py` / `Dockerfile` / `requirements.txt` are **not** part of this
stack — see §6.

---

## 2. Boot order (healthcheck-gated, not timed)

From `docker-compose.yml`'s own header comment plus its `depends_on: condition:` blocks:

```
postgres ──┐                                    ollama ──▶ ollama-init ──▶ ai-agents
           ├─▶ ingestion ─▶ validation ─▶ indexing
manticore ─┘                    │
           │                    └─▶ (also waits on manticore + postgres)
           └─▶ api  (independent — doesn't wait on ingestion/validation/indexing,
                      just needs postgres + manticore themselves to be up)
```

- `postgres` healthy when `pg_isready` succeeds → runs `db/init.sql` once, only on
  a **fresh volume** (first-ever start, or after `docker compose down -v`).
- `manticoresearch` healthy when its SQL port answers `SHOW STATUS`.
- `ingestion` → `validation` → `indexing` come up strictly in that order because
  each one's `depends_on` requires the previous one `service_healthy`. All three
  are just long-running FastAPI apps with a `GET /health` — "healthy" means the
  process is listening, **not** that any pipeline stage has actually run yet.
- `ollama-init` is a one-shot container (`ollama pull qwen2.5:3b && ollama pull
  nomic-embed-text`, exit 0 on success) that only exists so `ai-agents` never
  boots against an empty model store. `ollama-init` exited `(0)` is success, not
  a crash.
- `ai-agents` waits on `ollama-init` completing successfully, then on its own
  startup runs `runOllamaSmokeTest()` (`services/ai-agents/index.ts:131`) which
  hits `GET {OLLAMA_HOST}/tags` and `process.exit(1)`s if the required models
  aren't present — a second, redundant safety check on top of `ollama-init`.

First cold run: ~25 minutes (model pulls dominate). Warm cache: under a minute.
Full detail and exact timings: [DEMO_RUNBOOK.md §2](DEMO_RUNBOOK.md#2-cold-start).

---

## 3. The stages chain only if Airflow is running — otherwise you trigger each by hand

**Updated 2026-08-26 (P4).** This section used to open by saying there was no
cron, no message queue, and no orchestrator. That is no longer true, with one
important qualification: the chaining lives *outside* the services, not inside
them.

Each of the three Python services still exposes an HTTP endpoint that runs one
stage when POSTed to, and **no service calls the next one**. Nothing in
`services/` changed. What changed is that there is now an optional scheduler
container that makes those same three calls for you, in order, on a schedule:

- **With the `airflow-*` services up** — the `sep_pipeline_orchestration` DAG
  (`dags/sep_pipeline_dag.py`) POSTs to all three endpoints at 02:00 UTC daily,
  gated so a failed stage stops the ones after it. See
  [AIRFLOW_SETUP.md](AIRFLOW_SETUP.md).
- **Without them** — behaviour is exactly as it always was: you run three
  `curl` commands in order.

So `docs/architecture.md`'s `ING --> VAL --> ENR --> IDX` arrow is now half
real: an orchestrator does drive that sequence, but it drives it from the
outside by calling public endpoints, exactly as a human does. There is still no
service-to-service handoff, and every stage remains independently runnable
(FR-26).

```
you: POST :8001/ingest   ──▶  writes raw_data/*.json     (services/ingestion/main.py)
you: POST :8002/validate ──▶  reads raw_data, writes processed_data/*.json + Postgres
you: POST :8003/index    ──▶  reads processed_data, writes into Manticore
```

Each of those three stages *does* now call the AI agent layer at :8004 on its own
(since 2026-08-24 — see §3.4), but that's within a stage, not between stages. The
stage-to-stage chaining is Airflow's, or yours — never the services' own.

If you skip a step, the next one fails loudly and says why:
`validation` returns 400 `raw zone is empty - run ingestion first`;
`indexing` returns 400 `processed zone is empty - run validation first`.
(`services/validation/main.py:286`, `services/indexing/main.py:167`)

### 3.1 Stage 1 — Ingestion (`services/ingestion/main.py`, port 8001)

```
POST /ingest  (main.py:100)
 ├─ load_source_records()            main.py:~140 (moved when CSV support was added)
 │    reads every *.json under FIXTURES_PATH (bundled demo fixture)
 │    + every *.csv under ETSI_CSV_PATH via parse_etsi_csv()   (FR-01, added 2026-08-17)
 │      real ISLD-export.csv column layout (docs/data_sources.md §1) →
 │      internal shape. Additive: JSON-only deployments are unaffected.
 │      GD-export.csv is out of scope (see decisions.md — no patent_number
 │      column to map, and sep_records.patent_number is NOT NULL).
 │      NOT a live download connector — see §6: automated fetch from
 │      ipr.etsi.org hit bot detection (HTTP 403); a real export must be
 │      placed in ETSI_CSV_PATH by hand.
 ├─ for each record:
 │    reject if no declaration_id → failed[]
 │    else stamp _ingested_at / _run_id / _pipeline_version
 │    write to RAW_DATA_PATH/{declaration_id}.json   (main.py:122-124)
 │    upload_to_s3(run_id, declaration_id, record)   main.py:~89 (FR-03, added 2026-08-17)
 │      best-effort archival copy — no-ops unless RAW_DATA_S3_BUCKET is set;
 │      failure is caught, audited, and never raised. Not the read path —
 │      validation still reads from RAW_DATA_PATH, not S3.
 ├─ record_run(run_id, "success", counts)   main.py:71  → INSERT/UPSERT pipeline_runs
 ├─ ai_detect_drift(run_id, source_records)   main.py:257  (added 2026-08-24)
 │    best-effort AI_DevOps call. batch_profile() computes volume / null rate /
 │    declarant hash in Python; historical_baseline() reads mean+stddev of the
 │    last 20 successful ingest runs out of pipeline_runs; POST :8004
 │    /devops/data-drift interprets one against the other. Returns None (and
 │    changes nothing) if the agent layer is off or unreachable; returns
 │    {"skipped": ...} if there are fewer than 2 prior runs to build a baseline
 │    from. Advisory — drift never fails or holds a batch.
 ├─ audit("ingest_completed", ...)          main.py:55  → append JSONL to AUDIT_LOG_PATH
 └─ return {run_id, records_written, records_failed, records_archived_to_s3,
            ai_drift, ...}
```

### 3.2 Stage 2 — Validation (`services/validation/main.py`, port 8002)

The heaviest logic in the system, and since 2026-08-24 the one place where AI
enrichment actually touches persisted data.

```
POST /validate  (main.py:276)
 ├─ for each raw_data/*.json:
 │    SEPRecord(**payload)                  main.py:51  (Pydantic model)
 │      ├─ field_validator check_patent_number    main.py:82  (regex: jurisdiction prefix + digits)
 │      ├─ field_validator check_licensing_terms  main.py:93  (enum: FRAND/FRAND-RF/Other/Unknown)
 │      └─ field_validator check_status           main.py:101 (enum: active/withdrawn/superseded)
 │    on ValidationError → rejected[] + audit("record_rejected")
 │    on success → derive_fields(record)    main.py:110
 │      parses specification_number (e.g. "TS 38.331") → specification_series (38)
 │      → technology_generation via SERIES_TO_GENERATION map (main.py:30)
 ├─ deduplicate(valid)                       main.py:137
 │    collapses records sharing (patent_number, specification_number);
 │    first occurrence wins, rest → skipped[] + audit("record_deduplicated")
 │    (this exists because the DB has a UNIQUE constraint on that pair — without
 │     this pass, a genuine duplicate would abort the whole batch)
 ├─ flag_overdeclarations(valid)             main.py:132
 │    same patent_number declared against >1 specification_series → is_overdeclaration=true
 ├─ ai_enrich(valid)                        main.py:175  (added 2026-08-24)
 │    AI_Enrichment pass. Runs BEFORE the writes below, so a filled field lands
 │    in both the processed zone and Postgres. Skipped entirely (one 3s probe,
 │    no per-record calls) when the agent layer is off or unreachable, and
 │    forced off by POST /validate?ai=false.
 │    ├─ per record, gap-filling only — an agent is called only where the
 │    │  deterministic rules left a field empty:
 │    │    technology_generation is None  → POST /enrichment/classification
 │    │    release_version is None + text → POST /enrichment/metadata-tagging
 │    │  A fallback_used:true answer fills nothing. A record that was filled
 │    │  gets normalization_status="ai-enriched" so it can't be mistaken for
 │    │  a rules-normalized one.
 │    ├─ per record with abstract+spec → POST /enrichment/over-declaration
 │    │    ADVISORY. Reported + audited; never writes is_overdeclaration.
 │    └─ ai_near_duplicates(...)         main.py:294
 │         POST /enrichment/deduplication per record against the others
 │         (embedding-based, so cheap). ADVISORY. Reported + audited; never
 │         drops a record — only deduplicate() above may do that. Ids the
 │         model returns that weren't in the shortlist are discarded.
 ├─ write each surviving record to PROCESSED_DATA_PATH/{id}.json
 ├─ upsert_records(valid)                    main.py:165
 │    for each record: conn.transaction() (a savepoint) → INSERT ... ON CONFLICT
 │    (declaration_id) DO UPDATE; a UniqueViolation on the composite key is caught
 │    per-row → conflicts[] + audit(), the transaction rolls back only that
 │    savepoint, the rest of the batch still commits
 ├─ record_run(...) → pipeline_runs
 ├─ audit("validation_completed", ...)
 └─ return {records_valid, records_rejected, records_skipped_as_duplicate,
            overdeclarations_flagged, postgres_upserted, postgres_conflicts,
            ai_enrichment, ...}
```

> **Docs-vs-code callout (resolved 2026-08-24):** `docs/ai_agent_integration.md`
> described `validation` calling the four `/enrichment/*` agents. Until
> 2026-08-24 that integration **did not exist** — this file said so, and said to
> treat that doc as a design spec rather than current behaviour. It is now
> implemented, with three deliberate departures from the original design, all
> listed in that doc's §4. The short version: the deterministic
> `deduplicate()` and `flag_overdeclarations()` passes above are still the only
> things that may drop or flag a record. The agents of the same name in
> `services/ai-agents/agents/enrichment/` produce *advice* alongside them, on
> the cases plain Python can't see (a near-duplicate under a different patent
> number; claim language broader than the cited spec) — they never overrule the
> rules, and they never fill a field the rules already filled.
>
> Still true and unchanged: `SCHEMA_PATH` is mounted into the validation
> container and checked for existence in `/health` (main.py:452) but its
> contents are never parsed — the real schema is the hand-written Pydantic
> model.

### 3.3 Stage 3 — Indexing (`services/indexing/main.py`, port 8003)

```
POST /index  (main.py:229)
 ├─ ai_index_decision(run_id, len(files))   main.py:135  (added 2026-08-24)
 │    POST :8004 /devops/smart-triggers with the batch diff profile and the
 │    live document count. ADVISORY ONLY — the returned full_reindex /
 │    incremental / skip decision is recorded in the response and the audit
 │    log, and the same records are indexed either way. Honouring full_reindex
 │    would mean a 3B model can TRUNCATE the live index; honouring skip would
 │    mean it can silently drop a batch a human asked for.
 │    Pinned by TestSmartTriggerIsAdvisory (services/indexing/tests/).
 ├─ ensure_index()                    main.py:69   CREATE TABLE IF NOT EXISTS sep_records (Manticore)
 │    on failure → ai_diagnose_failure()   main.py:169
 │      POST /devops/failure-analysis; the reading is attached to the 503 body
 │      as ai_diagnosis. requires_human_confirmation is pinned true.
 ├─ for each processed_data/*.json:
 │    to_document(record)             main.py:89   flattens/stringifies for Manticore's column types
 │    POST {MANTICORE_URL}/replace    main.py:186  (id = doc_id() = sha1(declaration_id)[:12] as int)
 ├─ FLUSH RAMCHUNK <index>            (forces immediate searchability)
 ├─ record_run(...) → pipeline_runs
 └─ return {records_indexed, ai_trigger, ...}

GET /search?q=...      main.py:213  raw Manticore MATCH() full-text query
GET /candidates?q=...  main.py:232  same search, reshaped for the ai-agents
                                     semantic-search agent's input schema —
                                     this is the one place a Python service's
                                     output is explicitly shaped for ai-agents
                                     consumption, but you still have to paste
                                     the result into the agent call by hand
                                     (see DEMO_RUNBOOK.md §5, "Search → agent
                                     chaining")
```

### 3.4 The AI agent layer (`services/ai-agents/`, port 8004)

Entry point: `main.py`. A FastAPI app that runs the Ollama smoke test at startup
(§2), then serves 9 `POST` agent endpoints in 3 layers plus `/health` and
`/config`. **Python + LangChain since 2026-08-24** — this was a TypeScript/Hono
service on the Vercel AI SDK until then, and the repo now contains no TypeScript
at all. Every endpoint path, request field, and response field survived the port
unchanged (see decisions.md).

Unlike before, these endpoints are no longer only called by hand: `ingestion`
(§3.1), `validation` (§3.2), `indexing` (§3.3), and `api` (§3.5) each call them
at specific points. You can still drive any of them directly with `curl`, or run
all nine in-process with `python demo.py`.

Every one of the 9 agents has the identical shape — this is the load-bearing
pattern of the whole service:

```
POST /enrichment/classification   (main.py)
 └─ dispatch(request, run_classification_agent)
      └─ run_classification_agent(body)   agents/enrichment/classification.py
           ├─ ClassificationInput.model_validate(body)   — 400 on bad input
           └─ execute_with_fallback(name, call, fallback, timeout_ms, input)
                                            agents/shared/llm.py
                ├─ asyncio.wait_for(call(), timeout)
                │     call() = structured_chain(PROMPT, Schema, timeout).ainvoke({...})
                │       structured_chain()  agents/shared/llm.py
                │         = ChatPromptTemplate
                │           | ChatOllama(...).with_structured_output(
                │                 schema, method="json_schema")
                │           (Ollama's structured-output API — compiles the JSON
                │            schema to a GBNF grammar and constrains decoding to
                │            it. The direct equivalent of the old TS provider's
                │            structuredOutputs:true; see decisions.md)
                ├─ on success → Pydantic-validated output, fallback_used:false
                └─ on timeout/any exception → log_audit_fallback(name, reason, input)
                     (appends JSONL to AUDIT_LOG_PATH) → return the hardcoded
                     fallback, fallback_used:true, HTTP 200 (never a 5xx —
                     a stuck LLM must never look like a broken service)
```

Record text always reaches the model as *prompt variables*, never spliced into
the template string — a patent abstract containing braces would otherwise be
re-parsed as a template placeholder and raise before the model is reached.

Two agents deviate from "call the chat model once":

- `agents/enrichment/deduplication.py` never calls the chat model at all. It
  embeds target + candidates with `OllamaEmbeddings.aembed_documents()` in one
  call and compares cosine similarity. Cheapest agent in the service, and the
  only one whose output is reproducible.
- `agents/search/semantic_search.py` calls `aembed_query()` for the query vector
  and *then* the chat model to re-rank a candidate shortlist. It deliberately
  omits the 0-1 bound from the schema handed to the model, normalizing after
  generation with `normalize_unit_interval()` (`agents/shared/llm.py`), because
  Ollama drops numeric bounds when compiling the schema to a grammar — a bound
  there can only reject a good answer, never steer generation. Since 2026-08-24
  that same helper is applied by every agent with a 0-1 field, and re-ranked ids
  are filtered against the shortlist that was actually sent (`qwen2.5:3b` was
  observed inventing a third result for a two-candidate shortlist).

The 9 endpoints, by layer:

| Layer | Endpoints | Called by |
|---|---|---|
| Enrichment | `/enrichment/classification`, `/enrichment/metadata-tagging`, `/enrichment/over-declaration`, `/enrichment/deduplication` | `validation` |
| DevOps | `/devops/smart-triggers`, `/devops/failure-analysis` | `indexing` |
| DevOps | `/devops/data-drift` | `ingestion` |
| Search | `/search/semantic-search`, `/search/smart-ranking` | `api` |

Full request/response examples and measured per-agent latency:
[DEMO_RUNBOOK.md §5](DEMO_RUNBOOK.md#5-ai-agent-demo).

---

### 3.5 The public query API (`services/api/main.py`, port 8000) — added 2026-08-17

Unlike the other three Python services, this one is **read-only and
independent of the pipeline sequence** — it doesn't need `/ingest`,
`/validate`, or `/index` to have run in this session, it just serves
whatever's already in Postgres/Manticore from any prior run. It's also the
only service that talks to Postgres and Manticore directly rather than going
through another service's endpoint.

Every route below except `/health` requires a valid `X-API-Key` header
(NFR-07, added 2026-08-17) — `require_api_key()` (`main.py`) runs as a route
`dependencies=[...]` entry before the handler body, fails closed (503) if
`API_KEY` isn't configured server-side, 401 on a missing/wrong key.

```
GET /records?company=&standard=&release=&technology=&status=&limit=&offset=&sort_by=&sort_dir=
 (main.py: list_records, dependencies=[Depends(require_api_key)])
 ├─ build_records_query(filters, limit, offset, sort_by, sort_dir)   main.py:~40
 │    pure function — no DB call. Unknown filter keys / empty values dropped.
 │    sort_by validated against SORT_COLUMNS whitelist (falls back to
 │    declaration_date on an unrecognized value — column names can't be
 │    parameterized, so this whitelist is the SQL-injection guard)
 ├─ get_db_connection() → psycopg.connect(DATABASE_URL)   raises HTTPException(503) on failure
 ├─ cur.execute(sql, params) → SELECT * , COUNT(*) OVER() AS total_count FROM sep_records ...
 └─ return {total, limit, offset, sort_by, sort_dir, filters_applied, results}

GET /records/{declaration_id}
 └─ SELECT * FROM sep_records WHERE declaration_id = %s → 404 if no row

GET /search?q=&limit=&offset=
 └─ manticore_sql()  (same MATCH()-query pattern as services/indexing/main.py:213,
                       but this is the public copy — indexing's /search is an
                       internal control-plane endpoint, not meant for external callers)

GET /search/semantic?q=&top_k=&rank=       (added 2026-08-24)
 ├─ search(q, limit=top_k*2)                — the SAME Manticore query as above;
 │                                            retrieval is never the LLM's job
 ├─ _record_details(ids)                     one Postgres query for the ranking
 │                                            signals the index doesn't carry
 ├─ POST :8004 /search/semantic-search       re-ranks the shortlist, attaches
 │                                            relevance_score + rationale
 └─ POST :8004 /search/smart-ranking         only when ?rank=true (a second LLM
                                             call, 30-150s on CPU)
    A declaration_id the model returns that Manticore never returned is dropped
    here as well as inside the agent. A fallback_used:true re-rank is reported
    as such and NOT presented as AI ranking — you get Manticore's order back.
    With the agent layer off or unreachable: identical rows to GET /search.

GET /health
 └─ always HTTP 200. Reports `database`, `manticore`, and `ai_enabled`
    reachability inside the payload rather than gating liveness — identical
    philosophy to services/indexing/main.py's /health (see decisions.md's
    rationale in both places).
```

Why this matters for the mental model: **`indexing:8003/search` and
`api:8000/search` are two different endpoints that do almost the same thing**
for different audiences — `indexing`'s is a control-plane/debugging endpoint
inside the pipeline's own network, `api`'s is the actual public surface
(FR-21/22/23, NFR-08). Don't confuse them when giving someone a URL to query
the registry from outside the Docker network — it's port **8000**, not 8003.

---

### 3.6 Integration tests (`tests/integration/test_pipeline_e2e.py`) — added 2026-08-17

Not a service — a pytest suite that assumes the stack from §1–§3.5 is
already running and drives it exactly like a human would per
`DEMO_RUNBOOK.md`: real `POST /ingest` → real `POST /validate` → real
`POST /index` → real queries against `api:8000`. This is the one place in
the repo that proves the services work *together*, not just individually —
every other test suite (`services/ingestion/tests/`, `services/api/tests/`)
is deliberately offline/mocked.

```
pytest session start
 └─ _require_live_stack (session-scoped, autouse)
      GET /health on ingestion/validation/indexing/api
      → any unreachable: pytest.skip() the whole module, don't fail it
 └─ pipeline_run (session-scoped, first test that needs it triggers this)
      POST ingestion:8001/ingest
      POST validation:8002/validate
      POST indexing:8003/index
      → cached; every dependent test reuses this one real pipeline run
 └─ TestIngestion / TestValidation / TestIndexing
      assert against pipeline_run's actual response bodies
 └─ TestApiReflectsPipelineOutput
      GET api:8000/records, /records/{id}, /search  (with X-API-Key)
      GET api:8000/records with no key → 401 (NFR-07)
```

Every stage is driven with `?ai=false` (added 2026-08-24). This suite asserts the
deterministic contract, which the AI layer is not allowed to change; letting the
LLM run would make it depend on 30-150s-per-call inference for behaviour it
doesn't test. `TestAiIsOptional` is the one AI claim it does make, and the only
one that needs a live stack: that a real deployment with a real agent layer
configured produces identical records when told not to use it.

Doesn't start Docker itself — `docker compose up --build -d --wait` (or the
full stack) has to already be running. CI (`.github/workflows/pipeline.yml`,
job `integration-tests`) starts only the 6 core services this suite needs,
deliberately excluding `ollama`/`ollama-init`/`ai-agents` (model pulls would
add ~10 min per CI run for behavior this suite doesn't test).

---

## 4. Data-on-disk / volumes — who owns what

| Volume | Written by | Read by | Purpose |
|---|---|---|---|
| `raw_data` | ingestion | validation | landed source records, 1 JSON file per declaration |
| `processed_data` | validation | indexing | validated + derived records |
| `pgdata` | postgres | validation, indexing (queries) | `sep_records`, `audit_log`, `pipeline_runs` |
| `manticore_data` | manticoresearch | indexing (search) | the `sep_records` full-text index |
| `pipeline_logs` | ingestion, validation, indexing | (manual inspection) | one JSONL audit file per Python service |
| `ai_agents_logs` | ai-agents | (manual inspection) | `ai_agents_audit.log` — fallback events only. An empty file after a run of the stack is the good outcome: it means no agent degraded. |
| `ollama_cache` | ollama, ollama-init | ollama, ai-agents (via inference) | pulled model weights, survives `down` (not `down -v`) |
| S3 bucket (`RAW_DATA_S3_BUCKET`, external, not a Docker volume) | ingestion | (manual/archival) | optional, off by default — best-effort archival copy of raw records, added 2026-08-17 (FR-03); **not** read by validation |

Postgres tables are the durable source of truth for pipeline execution history
(`pipeline_runs`) and record state (`sep_records`, with `audit_log` populated by
DB triggers in `db/init.sql:142`, not application code).

---

## 5. What each doc in this repo actually is (so you don't have to re-derive it)

| File | What it actually is |
|---|---|
| [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md) | **Accurate, verified.** The real "how to run this" doc — exact commands, expected output, troubleshooting table. Defer to it over this file for command syntax. |
| [docs/DELIVERABLES_AUDIT.md](docs/DELIVERABLES_AUDIT.md) | **Canonical, most current.** Dated 2026-07-31. Evidence-based, requirement-by-requirement status. |
| `deliverables_audit.md` (repo root) | Superseded draft of the above, dated 2026-07-29. Stale duplicate — read `docs/DELIVERABLES_AUDIT.md` instead. |
| [docs/architecture.md](docs/architecture.md) | Aspirational "v2" design (Elasticsearch, a separate Enrichment service, Terraform, Prometheus/Grafana/ELK). Less aspirational than it was — the API layer landed 2026-08-17 and the enrichment integration 2026-08-24 (inside `validation`, not as a separate service) — but Elasticsearch, Terraform, and the observability stack still don't exist. Cross-check against this file before trusting a diagram. |
| [docs/ai_agent_integration.md](docs/ai_agent_integration.md) | **Accurate as of 2026-08-24** — rewritten when the integration it described was actually implemented. Documents every call point, and (§4) the three places the implementation deliberately gives the agents less authority than the original design did. |
| [docs/data_schema.md](docs/data_schema.md) | The canonical field/derivation reference. Hand-mirrored (not parsed at runtime) by the `SEPRecord` Pydantic model in `validation/main.py` and by `db/init.sql`. |
| [docs/OPEN_SOURCE_AUDIT.md](docs/OPEN_SOURCE_AUDIT.md) | License audit; explains the Elasticsearch→Manticore decision in detail (see decisions.md). |
| [SEP_Tech_Stack_Decision.md](SEP_Tech_Stack_Decision.md) | Original stack rationale from before the Manticore swap and before the AI layer existed. Partially superseded — and doubly so since 2026-08-24: the TypeScript half of the stack is gone. |
| [docs/requirements.md](docs/requirements.md) | The FR-xx / NFR-xx numbering used throughout code comments and tests. |
| `Untitled.java` (repo root) | **Not code.** A byte-for-byte duplicate of `docs/requirements.md`'s text, accidentally saved with a `.java` extension. `services/ingestion/tests/test_ingestion.py`'s docstring cites it by name — harmless (it's just a comment), but it means that test file is pointing at the stray copy instead of `docs/requirements.md`. Left in place, flagged here. |
| `README.md` | Rewritten 2026-08-24 to describe the actual five-service stack. Still a front door, not a map — use this file for the call graph. |

---

## 6. Dead / vestigial code — not part of the running system

- **Automated ETSI download.** `parse_etsi_csv()` (§3.1) is a real parser for
  ETSI's actual CSV export format, but nothing in this repo fetches that file
  automatically — one read-only fetch attempt against `ipr.etsi.org` returned
  HTTP 403 (bot detection), and working around that is out of bounds. A real
  export has to be placed in `ETSI_CSV_PATH` by a human.

- **Root `main.py`, `Dockerfile`, `requirements.txt`** — the original scaffold.
  `main.py` just prints `"SEP Pipeline Initialized"`. Still built by
  `.github/workflows/pipeline.yml`'s `build` job (`docker build -t sep-pipeline .`
  then `python main.py`) as a CI smoke check, but that image is never referenced
  by `docker-compose.yml` and plays no role in the actual demo stack.
- **`.dvc/`** — initialized, remote is the placeholder `s3://your-bucket/path`,
  zero stages defined. `dvc repro` (run in CI) does nothing.
- **Node.js anywhere.** As of 2026-08-24 there is no TypeScript, no
  `package.json`, and no Node runtime in this repo — `services/ai-agents` was
  ported to Python/LangChain. If you find a reference to `npm run demo`,
  `vitest`, Hono, or the Vercel AI SDK in a doc, that doc is stale.

- **Prometheus / Grafana / ELK** — named in `SEP_Tech_Stack_Decision.md` and
  `docs/architecture.md`, never deployed. Current observability is
  `pipeline_runs` + `audit_log` (Postgres) + the per-service JSONL files (§4).
- **`src/`, `notebooks/`, `data/`** (repo-root level, distinct from the
  service-level `data/raw`, `data/processed` inside containers) — empty,
  unused.

---

## 7. Exact commands cheat-sheet

Full explanations and troubleshooting: [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md). This
is just the copy-paste table, run from `sep-pipeline/`.

```bash
# One-time setup: required since 2026-08-17 (NFR-06) — docker-compose.yml has
# no fallback default for POSTGRES_USER/PASSWORD/DB, `up` fails without this.
cp .env.example .env

# Bring the whole stack up (first run ~25 min, warm cache <1 min)
docker compose up --build -d

# Check every service is "healthy"
docker compose ps -a

# Full reset (wipes DB + model cache — re-pulls ~2.2GB)
docker compose down -v --remove-orphans && docker compose up --build -d

# Run the pipeline, in order
curl -s -X POST http://localhost:8001/ingest   | python -m json.tool
curl -s -X POST http://localhost:8002/validate | python -m json.tool
curl -s -X POST http://localhost:8003/index    | python -m json.tool

# Query the search index directly (internal/control-plane endpoint)
curl -s "http://localhost:8003/search?q=5G%20handover" | python -m json.tool

# Query the registry through the actual public API (added 2026-08-17)
# Requires -H "X-API-Key: ..." since 2026-08-17 (NFR-07) on every route but /health.
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/records?technology=5G&sort_by=family_size&sort_dir=desc" | python -m json.tool
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/records/DEC-2026-0001" | python -m json.tool
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/search?q=5G%20handover" | python -m json.tool

# Confirm what the AI layer is wired to before calling it
curl -s http://localhost:8004/config | python -m json.tool

# Call one AI agent by hand
curl -s -X POST http://localhost:8004/enrichment/classification \
  -H 'Content-Type: application/json' \
  -d '{"declaration_id":"DEC-2026-0001","patent_title":"..."}' | python -m json.tool

# Run all 9 AI agents sequentially outside Docker (needs Ollama reachable)
cd services/ai-agents && pip install -r requirements.txt
cd services/ai-agents && python demo.py
cd services/ai-agents && python demo.py --offline    # forces every agent to fall back

# Query the registry through the AI search path (slow: 30-150s per LLM call)
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/search/semantic?q=5G%20handover%20latency" | python -m json.tool
curl -s -H "X-API-Key: $API_KEY" "http://localhost:8000/search/semantic?q=5G%20handover&rank=true" | python -m json.tool

# Skip AI enrichment for a fast, purely deterministic validation run
curl -s -X POST "http://localhost:8002/validate?ai=false" | python -m json.tool

# Run the existing test suites
cd services/ingestion  && pip install -r requirements.txt && pytest tests/ -v   # 34 tests
cd services/validation && pip install -r requirements.txt && pytest tests/ -v   # 80 tests
cd services/api        && pip install -r requirements.txt && pytest tests/ -v   # 43 tests
cd services/indexing   && pip install -r requirements.txt && pytest tests/ -v   # 14 tests
cd services/ai-agents  && pip install -r requirements.txt && pytest tests/ -v   # 32 tests

# Integration tests (needs the stack already running -- docker compose up first)
export API_KEY=$(grep '^API_KEY=' .env | cut -d= -f2)
pip install -r tests/integration/requirements.txt
pytest tests/integration -v   # 22 tests
```

All six (`ingestion-tests`, `validation-tests`, `api-tests`, `indexing-tests`,
`ai-agents-tests`, `integration-tests`) run in CI as of 2026-08-24. Every Python
service now has its own offline suite — `indexing` was the last one without,
and `ai-agents` is covered by pytest rather than the vitest suite that nothing
ever ran. 204 offline tests in total, plus 22 live integration tests.

`integration-tests` still starts only the six core services and sets
`AI_AGENTS_ENABLED=false` — pulling 2.2GB of models would add ~10 minutes to
every CI run, and the AI layer's own contract is covered offline. That job is
therefore also the proof that the whole stack still works with the AI layer
switched off.

---

## 8. Session change log — what Claude has actually touched

Keep this section append-only, newest entry first. Every future session that
changes code (not just docs) should add a row here pointing at the reasoning
in `decisions.md`.

| Date | Session | Files touched | Summary |
|---|---|---|---|
| 2026-08-24 | this session (8th change) | `services/ai-agents/**` (rewritten: `main.py`, `demo.py`, `agents/`, `tests/`, `Dockerfile`, `requirements.txt`; deleted: all `.ts`, `package.json`, `package-lock.json`, `tsconfig.json`), `services/{ingestion,validation,indexing,api}/ai_agents.py` (new), `services/{ingestion,validation,indexing,api}/main.py`, `services/indexing/tests/*` (new), `services/validation/tests/test_ai_enrichment.py` (new), `services/api/tests/test_semantic_search.py` (new), `docker-compose.yml`, `.env.example`, `.github/workflows/pipeline.yml`, `README.md`, `docs/ai_agent_integration.md`, `docs/DELIVERABLES_AUDIT.md`, `DEMO_RUNBOOK.md`, `decisions.md`, `flow.md` | Ported the AI agent layer from TypeScript/Hono/Vercel-AI-SDK to Python/FastAPI/LangChain (repo is now 100% Python), then implemented `docs/ai_agent_integration.md` for real: all four pipeline services now call the agents, best-effort and advisory. Found and fixed 4 defects by running it live, two inherited from the TypeScript version and one (a corrupted `patent_family_id`) created by the integration itself (see `decisions.md`). 204 offline tests passing (up from 137), 22 integration (up from 18); `indexing` and `ai-agents` got their first CI-wired suites. Live-verified end to end against the running stack. |
| 2026-08-17 | this session (7th change) | `services/validation/requirements.txt`, `services/validation/tests/*` (new: `conftest.py`, `test_validation.py`, `__init__.py`), `.github/workflows/pipeline.yml`, `docs/DELIVERABLES_AUDIT.md`, `decisions.md`, `flow.md` | Closed D6's real gap: 69 unit tests for `services/validation` (previously zero). Explicit false-positive coverage for dedup and over-declaration flagging (user-directed focus), plus `TestSourceFormatParity` proving both offline what the integration suite proves live — JSON-fixture-shaped and ETSI-CSV-shaped records behave identically, independently and mixed. 69/69 passing, one run, no fixes needed. Found and documented (not silently resolved) a real edge case: two records sharing a patent number with both `specification_number=None` collide under the current dedup key. |
| 2026-08-17 | this session (6th change) | `tests/integration/*` (new: `test_pipeline_e2e.py`, `requirements.txt`, `__init__.py`), `.github/workflows/pipeline.yml`, `docs/DELIVERABLES_AUDIT.md`, `decisions.md`, `flow.md` | Closed D8: 18-test integration suite against the real running stack (not mocked) — proves cross-service behavior (dedup, over-declaration flagging, rejection, api reflecting pipeline output) no unit test suite can. 18/18 passing locally, twice (normal run + skip-on-unreachable). Wired into CI as `integration-tests`; that CI job itself not yet run in GitHub Actions (flagged explicitly, not claimed as verified). |
| 2026-08-17 | this session (5th change) | `services/api/main.py`, `services/api/tests/test_api.py`, `docker-compose.yml`, `.env` (local), `.env.example`, `DEMO_RUNBOOK.md`, `docs/DELIVERABLES_AUDIT.md`, `decisions.md`, `flow.md` | Closed NFR-07: required `X-API-Key` header on every `api` data route (`/records`, `/records/{id}`, `/search`), `/health` exempt, fails closed (503) if unconfigured. 34/34 tests (26 → 34), live-verified all four paths (no key, wrong key, correct key, health needs nothing). |
| 2026-08-17 | this session (4th change) | `docker-compose.yml`, `.env` (local, not committed), `.env.example`, `DEMO_RUNBOOK.md`, `docs/DELIVERABLES_AUDIT.md`, `decisions.md`, `flow.md` | Closed NFR-06: Postgres credentials moved from hardcoded compose literals to a required `.env` (`${VAR:?message}`, no fallback — user's explicit choice over a softer default). Verified compose fails loudly without `.env`; verified live stack still authenticates correctly post-change, zero data loss (same credential value, not rotated — rotating would need `down -v`, which wipes `ollama_cache` too). |
| 2026-08-17 | this session (3rd change) | `services/ingestion/main.py`, `services/ingestion/fixtures/etsi_csv/ISLD-export-sample.csv` (new), `services/ingestion/tests/test_ingestion.py`, `docker-compose.yml`, `services/ingestion/Dockerfile`, `docs/DELIVERABLES_AUDIT.md`, `decisions.md`, `flow.md` | Implemented FR-01 (partial): real `ISLD-export.csv` parser (`parse_etsi_csv()`), additive to the JSON fixture path. `GD-export.csv` and automated download explicitly out of scope (see `decisions.md`). 34/34 tests passing (up from 24), live-verified end-to-end including over-declaration detection on CSV-sourced records. |
| 2026-08-17 | this session (2nd change) | `services/api/*` (new: `main.py`, `requirements.txt`, `Dockerfile`, `tests/test_api.py`), `docker-compose.yml`, `.github/workflows/pipeline.yml`, `docs/DELIVERABLES_AUDIT.md`, `docs/architecture.md`, `DEMO_RUNBOOK.md`, `decisions.md`, `flow.md` | Implemented FR-21/22/23 (+closed FR-16, FR-17, NFR-08 as a side effect): new standalone `api` service (port 8000), read-only REST query layer over Postgres + Manticore. 26/26 tests passing, wired into CI, live-verified against real data. Reasoning in `decisions.md`; call graph in §3.5 above. |
| 2026-08-17 | this session (1st change) | `services/ingestion/main.py`, `services/ingestion/requirements.txt`, `services/ingestion/tests/test_ingestion.py`, `docker-compose.yml`, `.env.example`, `.gitignore`, `DEMO_RUNBOOK.md`, `decisions.md`, `flow.md` | Implemented FR-03: optional best-effort S3 archival of raw records from `ingestion`, off by default. Added 2 tests (24/24 passing). Reasoning in `decisions.md` 2026-08-17 entry; call graph updated in §3.1 above. |
| 2026-08-16 | prior session | `flow.md`, `decisions.md` (both new) | Read every service's source, both compose/db configs, and every doc in the repo to build an accurate execution map. Wrote this file and `decisions.md`. No application code was changed. |
