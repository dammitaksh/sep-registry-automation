# AI Agent Layer Integration Guide (`sep-pipeline`)

How the Python pipeline services (`ingestion`, `validation`, `indexing`, `api`) call
the AI agent layer (`services/ai-agents`, `http://ai-agents:8004`), and — just as
importantly — what the agents are *not* allowed to do to the data.

> **Status: implemented.** This file described a design that did not exist in the
> code until 2026-08-24; the gap was called out in [flow.md](../flow.md) §3.2 and
> in `docs/DELIVERABLES_AUDIT.md`. Every call point below is now real and has a
> test pinning it. Where the original design and the implementation differ, the
> difference is stated explicitly rather than quietly resolved — see §4.

---

## 1. Architecture Overview

The agent layer is a FastAPI service exposing nine agents, each built with
**LangChain** over a local **Ollama** runtime (`qwen2.5:3b` for generation,
`nomic-embed-text` for embeddings). Every generation agent is a
`ChatPromptTemplate | ChatOllama.with_structured_output(schema)` chain;
`deduplication` and the embedding half of `semantic-search` use `OllamaEmbeddings`
directly. Integration is plain REST over the shared `sep_network` bridge.

```
+----------------------+    HTTP POST /enrichment|devops|search/*    +----------------------+
|   Python pipeline    | -------------------------------------------> |   AI agent layer     |
| ingestion validation | <------------------------------------------- | (FastAPI @ 8004,     |
| indexing  api        |          JSON (Pydantic validated)           |  LangChain + Ollama) |
+----------------------+                                              +----------------------+
```

The whole stack is Python as of 2026-08-24 — the agent layer was previously
TypeScript/Hono on the Vercel AI SDK. See [decisions.md](../decisions.md) for why
it moved and what changed in the port.

**The agent layer is never a startup dependency.** No pipeline service declares
`depends_on: ai-agents` in `docker-compose.yml`, because `ai-agents` waits on
~2.2GB of model pulls and the pipeline has to be usable long before that
finishes. Each service instead probes `GET /health` once per run and skips its AI
pass entirely if the layer is absent.

---

## 2. Integration Mapping & Call Points

### Layer 1: AI Enrichment (`/enrichment/*`)

Called by `services/validation/main.py` (`ai_enrich()`), between the deterministic
rules and persistence — so a filled field lands in both the processed zone and
Postgres.

| Endpoint | When it is called | What is done with the answer |
| :--- | :--- | :--- |
| `POST /enrichment/classification` | Only when `derive_fields()` could not derive `technology_generation` (no parseable specification number). | Fills `technology_generation` if the model returns a real one. Never overwrites a derived value. |
| `POST /enrichment/metadata-tagging` | Only when the record has no `release_version` and has title/abstract text to read. | Fills `release_version` only. The agent also returns a `patent_family_id`; validation deliberately discards it — see §4. |
| `POST /enrichment/over-declaration` | For every record carrying both an abstract and a specification number. | **Advisory only.** Reported in `ai_enrichment.overdeclaration_suspected` and audited. Never sets `is_overdeclaration`. |
| `POST /enrichment/deduplication` | Once per record in the shortlist, against all the others. | **Advisory only.** Reported in `ai_enrichment.near_duplicates` and audited. Never drops a record. |

Any record the agents touched gets `normalization_status = "ai-enriched"`, so an
AI-filled record can never be mistaken for a rules-normalized one.

`POST /validate?ai=false` forces a purely deterministic run regardless of config.

### Layer 2: AI DevOps (`/devops/*`)

| Endpoint | Called by | When | What is done with the answer |
| :--- | :--- | :--- | :--- |
| `POST /devops/data-drift` | `ingestion` (`ai_detect_drift()`) | After the batch has landed and been recorded, so this run joins the history the next one compares against. | Reported in the `/ingest` response as `ai_drift` and audited. Baseline comes from the last 20 successful ingest runs in `pipeline_runs`; skipped when fewer than 2 exist, since a "baseline" of one run is just the current batch restated. |
| `POST /devops/smart-triggers` | `indexing` (`ai_index_decision()`) | Before `ensure_index()`, with the batch's diff profile and the live document count. | **Advisory only** (`advisory_only: true` in the response). See §4. |
| `POST /devops/failure-analysis` | `indexing` (`ai_diagnose_failure()`) | When Manticore is unreachable and the stage is about to return 503. | Attached to the 503 body as `ai_diagnosis`. `requires_human_confirmation` is pinned true on every path. |

### Layer 3: AI Search (`/search/*`)

Called by `services/api/main.py` on `GET /search/semantic` (API-key protected like
every other data route).

| Endpoint | When | What is done with the answer |
| :--- | :--- | :--- |
| `POST /search/semantic-search` | On every `/search/semantic` request, with the top `2 × top_k` Manticore hits as the candidate shortlist. | Reorders the Manticore rows and attaches `relevance_score` / `relevance_rationale`. |
| `POST /search/smart-ranking` | Only when `?rank=true` — it is a second LLM call (30-150s on CPU). | Re-sorts by `composite_score` and attaches `ranking_explanation`. |

Retrieval is always Manticore's. The LLM only reorders a shortlist it was handed;
it never sees or scores the full index.

---

## 3. Timeout & Fallback Safety Protocol

Two independent layers of degradation, because they fail differently:

**Inside the agent service** (`agents/shared/llm.py`, `execute_with_fallback`):
every agent races its LangChain chain against a timeout. Timeout, connection
failure, or model output that fails schema validation all collapse to the same
outcome — the agent's deterministic fallback, `fallback_used: true`, **HTTP 200**.
A stuck model must never look like a broken service. Every fallback is appended to
`AUDIT_LOG_PATH` (`ai_agents_audit.log`) as JSON lines with timestamp, agent name,
reason, and the input payload.

**Inside each pipeline service** (`ai_agents.py`, duplicated verbatim per service
because each builds from its own Docker context): one liveness probe per run, then
per-call `requests` timeouts. Any failure returns `None`, which every caller reads
as "no AI signal for this record" and continues. The stage's own summary always
reports what happened (`ai_enrichment`, `ai_drift`, `ai_trigger`, `ai`).

A `fallback_used: true` response is treated as *no answer*, not as an answer: no
field is ever filled from a fallback, and the API never presents fallback ordering
as AI ranking.

---

## 4. Where the implementation deliberately departs from the original design

The original version of this document assigned the agents more authority than the
pipeline actually grants them. Three departures, each deliberate:

1. **`smart-triggers` decides nothing.** The design had it gating indexing
   strategy. Honouring `full_reindex` would let a 3B model trigger a TRUNCATE of
   the live index; honouring `skip` would let it silently drop a batch a human
   asked to index. The decision and its rationale are recorded next to every run —
   that is the value — but `POST /index` indexes the same records either way.
   Pinned by `TestSmartTriggerIsAdvisory` in `services/indexing/tests/`.

2. **Enrichment fills gaps, it does not correct.** An agent is called only where
   the deterministic derivation left a field empty. The rules are auditable and
   reproducible; the model is neither, so where they disagree the rules win by
   construction — the model is never asked.

3. **The essentiality and duplicate findings never mutate a record.** Both are
   surfaced for human review. `is_overdeclaration` stays owned by
   `flag_overdeclarations()` and record-dropping stays owned by `deduplicate()`,
   both of which a human can re-derive by hand from the data.

**A fourth rule the code enforces that this document originally did not state:**
gap-filling is limited to fields the declaration *text can support*, not every
field that happens to be empty. `patent_family_id` is the counterexample that
made the rule explicit — it is an EPO INPADOC id, a foreign key into an external
database, and asked for one the model answered with the specification number
(`"TS 38.321"`). A wrong-but-plausible external identifier silently corrupts the
registry's linkage to real patent databases and is strictly worse than the null
it replaced. Filling it correctly needs FR-13 (a real EPO OPS lookup), not an
LLM. Pinned by `test_patent_family_id_is_never_written_from_a_model`.

Model output is also never trusted to be well-formed even when it parses: a
`declaration_id` the model returns that was not in the input shortlist is dropped
(observed live — `qwen2.5:3b` invented a third result for a two-candidate
shortlist), and 0-1 scores are re-scaled and clamped rather than rejected
(observed live — the model answers `confidence: 95` meaning 95%).

---

## 5. Cost, and why the bounds exist

CPU-only inference of `qwen2.5:3b` measures 30-150s per generation call on the
demo box. Every bound in the integration exists because of that number, not from
caution in the abstract:

| Bound | Default | Why |
| :--- | :--- | :--- |
| `AI_ENRICHMENT_MAX_RECORDS` | 25 | An unbounded enrichment pass over a real ETSI export would turn `POST /validate` into an hour-long request. |
| `AI_DEDUP_MAX_CANDIDATES` | 10 | Near-duplicate review is a human activity; the shortlist is what a reviewer can realistically read. |
| `AI_AGENTS_TIMEOUT_SECONDS` | 180 | Per-call ceiling from a pipeline service. |
| `AI_AGENTS_PROBE_TIMEOUT_SECONDS` | 3 | One liveness probe per run, so an absent agent layer costs 3 seconds, not one failed call per record. |
| `?rank=true` (off by default) | — | Smart-ranking is a second LLM call on top of re-ranking. |

Turning the whole integration off — `AI_AGENTS_ENABLED=false`, or simply not
starting `ai-agents` — returns every stage to exactly the behaviour it had before
this layer existed. That is what CI's `integration-tests` job does.

Full environment reference: [.env.example](../.env.example).
