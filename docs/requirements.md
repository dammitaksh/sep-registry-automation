# SEP Data Lifecycle Pipeline — Requirements Document

## 1. Project Objective

Design and implement a CI/CD pipeline that supports the full data lifecycle management of a Standard Essential Patents (SEP) Registry. This includes automating the ingestion, validation, classification, enrichment, indexing, storage, and publishing of SEP datasets.

---

## 2. Functional Requirements

### 2.1 Data Ingestion
- **FR-01:** Ingest SEP declaration data from ETSI IPR database (CSV exports: `ISLD-export.csv`, `GD-export.csv`)
- **FR-02:** Support additional data sources: EPO OPS API, USPTO PatentsView API, 3GPP specifications
- **FR-03:** Store raw ingested data in a staging area (S3-compatible or local MinIO)
- **FR-04:** Log every ingestion run with timestamp, source, record count, and status

### 2.2 Data Validation
- **FR-05:** Validate ingested records against the defined SEP data schema
- **FR-06:** Enforce null checks on required fields (declaration_id, patent_number, declarant_company)
- **FR-07:** Validate patent number format (EPO normalization rules)
- **FR-08:** Deduplicate records using composite key: `patent_number + specification_number`
- **FR-09:** Generate validation report per pipeline run (JSON summary with pass/fail/skip counts)

### 2.3 Data Enrichment
- **FR-10:** Tag records with 3GPP release classification based on spec version number
- **FR-11:** Classify specs by technology generation (3G/4G/5G) using series numbering rules
- **FR-12:** Flag potential overdeclarations (same patent declared against multiple unrelated specs)
- **FR-13:** Enrich with EPO bibliographic data (filing date, grant status, patent family members)
- **FR-14:** Look up USPTO data for US patent numbers

### 2.4 Data Indexing
- **FR-15:** Push enriched records to Elasticsearch for full-text search
- **FR-16:** Support filtering by: company, standard, release, technology, status
- **FR-17:** Support ranking by declaration date, patent family size

### 2.5 Data Storage
- **FR-18:** Store structured records in PostgreSQL
- **FR-19:** Store raw/unprocessed data in S3-compatible object storage
- **FR-20:** Version all datasets using DVC alongside Git

### 2.6 Data Publishing / API
- **FR-21:** Expose REST API (FastAPI) for querying the SEP registry
- **FR-22:** Expose search endpoint backed by Elasticsearch
- **FR-23:** Support pagination, filtering, and sorting in API responses

### 2.7 Pipeline Orchestration
- **FR-24:** Trigger-based workflows: push to `main` triggers full pipeline
- **FR-25:** Pipeline stages: ingest → validate → enrich → index → deploy
- **FR-26:** Each stage is independently runnable and testable

---

## 3. Non-Functional Requirements

### 3.1 Reproducibility
- **NFR-01:** Pipeline runs are reproducible — same input + same code = same output
- **NFR-02:** Dataset versions are tracked via DVC with Git commit hashes

### 3.2 Observability
- **NFR-03:** Prometheus metrics: pipeline run duration, error rate, data volume per run
- **NFR-04:** Grafana dashboards for pipeline health and data quality
- **NFR-05:** Centralized logging via ELK stack (Elasticsearch + Logstash + Kibana)

### 3.3 Security & Governance
- **NFR-06:** No hardcoded secrets — use environment variables and secret managers
- **NFR-07:** RBAC for registry write access
- **NFR-08:** Read-only public API for search
- **NFR-09:** Audit trail for every record change (who, what, when)
- **NFR-10:** Container image scanning for vulnerabilities

### 3.4 Reliability
- **NFR-11:** Rollback mechanism — tag stable releases, one-command rollback
- **NFR-12:** Automated backup routines for PostgreSQL and Elasticsearch
- **NFR-13:** Graceful failure handling — partial pipeline failures don't corrupt data

### 3.5 Performance
- **NFR-14:** Pipeline processes full ETSI dataset within 30 minutes
- **NFR-15:** Search API responds within 500ms for typical queries
- **NFR-16:** Elasticsearch indexing completes within 5 minutes of pipeline run

---

## 4. Deliverables Mapped to Timeline

| # | Deliverable | Target Week | Status |
|---|---|---|---|
| D1 | Environment setup + data source research | Week 1 | ✅ |
| D2 | Architecture doc v1 + data schema + tech stack | Week 2 | ✅ |
| D3 | Infrastructure skeleton (Docker + DVC + CI) | Week 3 | ✅ |
| D4 | IaC scripts + architecture v2 + acceptance criteria | Week 4 | ✅ |
| D5 | Ingestion module + unit tests | Week 5-6 | ⬜ |
| D6 | Validation module + dedup + reports | Week 6-7 | ⬜ |
| D7 | Enrichment module + 3GPP classification | Week 7-8 | ⬜ |
| D8 | End-to-end ETL pipeline + integration tests | Week 8-9 | ⬜ |
| D9 | Full CI/CD pipeline + indexing | Week 10 | ⬜ |
| D10 | Deployment + RBAC + rollback | Week 11 | ⬜ |
| D11 | Monitoring stack (Prometheus + Grafana + ELK) | Week 12 | ⬜ |
| D12 | Final documentation + handoff | Week 15-16 | ⬜ |

---

## 5. Technology Stack

See [SEP_Tech_Stack_Decision.md](../SEP_Tech_Stack_Decision.md) for full justification.

| Layer | Tool | Purpose |
|---|---|---|
| Language | Python 3.11 | Core pipeline development |
| Containers | Docker + Compose | Environment standardization |
| CI/CD | GitHub Actions | Workflow automation |
| Data Versioning | DVC | Dataset tracking + reproducibility |
| Relational DB | PostgreSQL 15 | Structured record storage |
| Search Engine | Elasticsearch 8.12 | Full-text indexing + search |
| API | FastAPI | REST data access layer |
| IaC | Terraform (Docker provider) | Environment provisioning |
| Monitoring | Prometheus + Grafana | Metrics + dashboards |
| Logging | ELK Stack | Centralized audit logging |

---

## 6. Constraints

- All data sources are public and freely accessible
- ETSI IPR data is self-declared — no essentiality verification
- EPO OPS API has rate limits (~4 GB/week)
- Pipeline must run on commodity hardware (developer laptop)
- No cloud infrastructure required for Weeks 1-4 (local Docker only)
