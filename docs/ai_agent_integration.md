# AI Agent Layer Integration Guide (`sep-pipeline`)

This document defines how the standalone Python microservices (`ingestion`, `validation`, `indexing`) interact over HTTP with the TypeScript AI Agent microservice group (`services/ai-agents`), running on `http://ai-agents:8004`.

---

## 1. Architecture Overview

The AI Agent Layer is implemented as an independent TypeScript microservice group using the **Vercel AI SDK** with **Ollama** (`qwen2.5:7b` for generation, `nomic-embed-text` for embeddings). All integration occurs over asynchronous REST POST calls over the shared `sep_network` bridge network.

```
+-------------------+           HTTP POST /enrichment/*           +--------------------+
|  Python Services  | ------------------------------------------> |  TS AI Agent Layer |
| (ingestion, etc.) | <------------------------------------------ | (Hono @ port 8004) |
+-------------------+            JSON (Zod Validated)             +--------------------+
```

---

## 2. Integration Mapping & Call Points

### Layer 1: AI Enrichment (`/enrichment/*`)
Sits between **Processing_ETL** (inside `validation`) and **DVC_Versioning**. Called by `services/validation/main.py` after initial structural schema validation and data cleaning.

| Endpoint | Called By | When Called in Pipeline Flow | Payload Description | Timeout & Fallback Behavior |
| :--- | :--- | :--- | :--- | :--- |
| `POST /enrichment/deduplication` | `validation` | Immediately after standardizing declarant names and patent numbers. | `targetRecord` against staged `candidateRecords`. | **Timeout:** 10s.<br>**Fallback:** Returns empty match list (`matches: []`). Unmerged records pass through for human review without halting ETL. |
| `POST /enrichment/metadata-tagging` | `validation` | When record text lacks explicit 3GPP release or technology metadata. | `raw_text` of the declaration/patent abstract. | **Timeout:** 15s.<br>**Fallback:** Returns default tags (`standard_project: "Unknown"`). Downstream rules process without AI tags. |
| `POST /enrichment/over-declaration` | `validation` | During essentiality audit phase before DVC snapshotting. | `claim_text` and `specification_number`. | **Timeout:** 15s.<br>**Fallback:** Defaults to `is_overdeclaration_suspected: false`. Prevents false positive rejections during AI outages. |
| `POST /enrichment/classification` | `validation` | Final step before saving cleaned data to `/app/data/processed`. | Patent title, abstract, and specification. | **Timeout:** 15s.<br>**Fallback:** Assigns baseline schema enum defaults (`3GPP`, `FRAND`). |

---

### Layer 2: AI DevOps (`/devops/*`)
Sits between **DVC_Versioning** and **CI_CD**, and consumes from the **Monitoring** stack. Called by orchestrators or CI/CD runner hooks.

| Endpoint | Called By | When Called in Pipeline Flow | Payload Description | Timeout & Fallback Behavior |
| :--- | :--- | :--- | :--- | :--- |
| `POST /devops/smart-triggers` | CI/CD / `indexing` | Before indexing starts, evaluating diff size of the processed DVC batch. | `records_modified_count`, `fields_changed`. | **Timeout:** 10s.<br>**Fallback:** Defaults to `decision: "incremental"`. Guarantees safe updates without expensive full re-indexes. |
| `POST /devops/failure-analysis` | CI/CD / Monitoring | Triggered by webhook when container healthchecks fail or pipeline exits non-zero. | Container `error_logs` and `failed_stage`. | **Timeout:** 15s.<br>**Fallback:** Returns summary directing manual inspection in ELK/Grafana with `requires_human_confirmation: true`. |
| `POST /devops/data-drift` | `ingestion` / CI/CD | Post-ingestion verification against rolling statistical baselines. | Current vs. baseline volume and null rates. | **Timeout:** 15s.<br>**Fallback:** Defaults to `drift_detected: false`. Prevents false alarms from stalling ETL pipelines. |

---

### Layer 3: AI Search (`/search/*`)
Sits between **Indexing** (`manticoresearch`) and **API_Layer**. Called by the external-facing API gateway or query service.

| Endpoint | Called By | When Called in Pipeline Flow | Payload Description | Timeout & Fallback Behavior |
| :--- | :--- | :--- | :--- | :--- |
| `POST /search/semantic-search` | API Gateway | When a user submits a natural language search query. | Query string and top-k candidate shortlist from Manticore Search. | **Timeout:** 15s.<br>**Fallback:** Returns retrieved vector search candidates in original order with `fallback_used: true`. |
| `POST /search/smart-ranking` | API Gateway | Applied to candidate results prior to returning JSON response to client. | Candidate list with similarity and essentiality signals. | **Timeout:** 15s.<br>**Fallback:** Automatically computes a deterministic weighted composite score without LLM text explanation. |

---

## 3. Timeout & Fallback Safety Protocol

To guarantee that an LLM outage or local Ollama GPU/CPU latency spike **never blocks data pipelines**, all endpoints enforce:
1. **Strict Timeout Race:** Every agent wrapper races `generateObject` / `embedMany` against a Promise timer (10s–15s).
2. **Deterministic Schema Fallbacks:** On timeout or networking failure, a predefined default object matching the exact Zod output schema is returned with `fallback_used: true`.
3. **Audit Logging:** Every fallback event is logged to `AUDIT_LOG_PATH` (`/app/data/logs/ai_agents_audit.log` by default) in JSON lines format with timestamp, agent name, error reason, and input payload for retrospective observability.
