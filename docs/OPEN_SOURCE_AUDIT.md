# Full Open-Source Audit & Compliance Report (`sep-pipeline`)

This document provides a comprehensive licensing and Open Source Initiative (OSI) approval audit for every component, library, and infrastructure dependency across the Standard Essential Patents (SEP) Data Lifecycle System (`sep-pipeline`).

---

## 1. Stack Component Audit Table

| Component / Dependency | Version / Image | License | OSI-Approved? | Compliance Notes & Rationale |
| :--- | :--- | :--- | :--- | :--- |
| **Manticore Search**<br>*(Search & Vector Engine)* | `manticoresearch/manticore:6.3.0` | GPLv2 / AGPLv3<br>*(component dependent)* | **YES** | **Replaced Elasticsearch.** Pre-7.11 Elasticsearch was Apache 2.0, but all modern versions (7.11+) are governed by the Server Side Public License (SSPL) / Elastic License, which are explicitly **NOT** OSI-approved open source. Manticore Search provides a genuine OSI-approved drop-in replacement with MySQL-wire compatibility (`port 9306`), HTTP JSON APIs (`port 9308`), and native HNSW/KNN vector search capabilities. |
| **PostgreSQL**<br>*(Relational Database)* | `postgres:15-alpine` | PostgreSQL License<br>*(Liberal MIT/BSD-like)* | **YES** | Core transactional store for staging raw and processed SEP declaration records. Fully open source and unrestricted for commercial use. |
| **Ollama**<br>*(Local LLM Runtime)* | `ollama/ollama:latest` | MIT License | **YES** | Lightweight local inference runtime for hosting generation (`qwen2.5:7b`) and embedding (`nomic-embed-text`) models over REST APIs. |
| **Vercel AI SDK (`ai`)**<br>*(TS Agent Framework)* | `^4.3.0` | Apache-2.0 | **YES** | Core TypeScript framework driving structured JSON generation (`generateObject`) and embedding array extraction (`embedMany`). Confirmed via `package.json`. |
| **ollama-ai-provider**<br>*(Ollama Provider Adapter)* | `^1.2.0` | Apache-2.0 | **YES** | Official Vercel AI SDK provider binding for Ollama. License verified directly in `node_modules/ollama-ai-provider/package.json`. |
| **Zod**<br>*(Runtime Schema Validation)* | `^3.25.0` | MIT License | **YES** | TypeScript-first schema declaration and runtime type validation library enforcing strict I/O contracts across all 9 AI agents. |
| **Hono & `@hono/node-server`**<br>*(HTTP Microservice Server)* | `^4.12.0` | MIT License | **YES** | Ultra-fast Web Standards routing framework providing the REST HTTP layer on port 8004. Verified via `LICENSE` and `package.json`. |
| **Docker Engine & Compose**<br>*(Container Orchestration)* | `v24+ / v2.20+` | Apache-2.0 | **YES** | Core container runtime and compose orchestrator are open source. **Note on Deployment Target:** While Docker Engine is Apache 2.0, the desktop GUI app *Docker Desktop* requires a paid commercial subscription for enterprises (>250 employees or >$10M annual revenue). For enterprise production deployments, run Docker Engine directly on Linux or via Colima/Rancher Desktop. |
| **Prometheus**<br>*(Metrics Collector)* | `prom/prometheus:latest` | Apache-2.0 | **YES** | Fully open-source time-series monitoring and alerting toolkit. |
| **Grafana (OSS Edition)**<br>*(Observability Dashboards)* | `grafana/grafana-oss:latest` | AGPLv3<br>*(since v7.5)* | **YES** | **Action Required on Edition Selection:** Grafana OSS is AGPLv3 (OSI-approved). Do **not** deploy `grafana/grafana-enterprise` builds, which bundle proprietary closed-source features. |
| **ELK Stack (Logstash / Kibana)**<br>*(Log Aggregation)* | *Deprecated / Avoid* | SSPL / Elastic License | **NO (VIOLATION)** | **Compliance Warning:** Just like Elasticsearch, Logstash and Kibana are SSPL/Elastic License and fail OSI compliance. **Recommendation:** For full open-source log aggregation, replace ELK with **Grafana Loki (AGPLv3)** and **Promtail (AGPLv3)**. |

---

## 2. Deep Dive: Elasticsearch vs. Manticore Search Migration

### Why Elasticsearch Was Flagged & Removed
In January 2021 (starting at v7.11), Elastic NV changed the licensing of Elasticsearch and Kibana from the Apache 2.0 license to a dual license under the Server Side Public License (SSPL) and the Elastic License. Neither of these licenses is recognized by the Open Source Initiative (OSI) due to discriminatory restrictions on cloud hosting and managed service deployments.

### Why Manticore Search Was Selected
1. **100% OSI-Approved Licensing:** Governed under GPLv2 and AGPLv3.
2. **Native Vector Search (KNN):** As of Manticore v6.2+, the engine supports native KNN similarity search, HNSW indexes, and vector distance metrics (`COSINE`, `L2`, `IP`), satisfying the exact requirements of Layer 3 (`AI_Search` -> `semantic-search` and `smart-ranking`).
3. **Protocol Flexibility:** Supports standard MySQL-wire protocol over TCP port `9306` (enabling raw SQL queries without custom client drivers) as well as an HTTP JSON search interface over port `9308`.
4. **No Elasticsearch-Only DSL Lock-in:** An audit of `services/indexing/main.py` and pipeline documentation confirmed that the pipeline does not rely on proprietary Elasticsearch aggregations or painless scripting DSLs.

---

## 3. Summary of Code & Configuration Changes for Manticore Migration
To eradicate all SSPL/Elastic License dependencies, the following architectural updates were enacted across the repository:
1. **`services/indexing/requirements.txt`**: Removed `elasticsearch`; added `manticoresearch>=4.0.0`.
2. **`services/indexing/Dockerfile` & `docker-compose.yml`**: Updated HEALTHCHECK polling instructions. Replaced HTTP cluster health checks (`/_cluster/health`) with Manticore socket/SQL readiness probes against `http://localhost:9308` and `port 9306`.
3. **`docker-compose.yml`**: Replaced `sep_elasticsearch` service container with `manticoresearch/manticore:6.3.0`, exposing ports `9306`, `9308`, and `9312` with named persistent volume `manticore_data`.
4. **`docs/architecture.md`**: Updated all system topology diagrams, storage layer references, and port mapping tables to specify Manticore Search 6.3.
