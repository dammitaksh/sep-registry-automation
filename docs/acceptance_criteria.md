# Acceptance Criteria — SEP Pipeline Deliverables

## Overview

This document defines the acceptance criteria for all 12 project deliverables. Each deliverable must meet **all** listed criteria to be considered complete.

---

## D1: Environment Setup + Data Source Research

**Target:** Week 1

| # | Criterion | Verification |
|---|---|---|
| 1.1 | Local dev environment runs: Docker, Python 3.11+, Git, VS Code | `docker --version`, `python --version`, `git --version` |
| 1.2 | Git repo initialized with branch strategy (main, develop, feature branches) | `git branch -a` shows all branches |
| 1.3 | All data sources identified and documented | `docs/data_sources.md` exists with ≥5 sources |
| 1.4 | ETSI IPR data structure understood — key fields documented | Data source doc includes field-level detail |
| 1.5 | 3GPP spec numbering system documented | Series table + version format documented |

---

## D2: Architecture Doc v1 + Data Schema + Tech Stack

**Target:** Week 2

| # | Criterion | Verification |
|---|---|---|
| 2.1 | System architecture diagram showing all components | `docs/architecture.md` with Mermaid diagrams |
| 2.2 | Data flow diagram: source → pipeline → storage → serving | Diagram shows all 4 layers |
| 2.3 | SEP data schema defined with all fields | `docs/data_schema.md` with Python class + SQL DDL |
| 2.4 | PostgreSQL table DDL with indexes | SQL is valid and creates indexes |
| 2.5 | Elasticsearch index mapping defined | JSON mapping covers all fields |
| 2.6 | Tech stack decision document with justifications | `SEP_Tech_Stack_Decision.md` covers all tools |

---

## D3: Infrastructure Skeleton

**Target:** Week 3

| # | Criterion | Verification |
|---|---|---|
| 3.1 | Docker containers defined for ingestion, validation, indexing | 3 Dockerfiles build successfully |
| 3.2 | `docker-compose.yml` orchestrates all services | `docker compose config` passes |
| 3.3 | PostgreSQL container starts and accepts connections | `pg_isready` returns success |
| 3.4 | Elasticsearch container starts and responds | `curl localhost:9200` returns cluster info |
| 3.5 | DVC initialized with local remote | `dvc status` runs without error |
| 3.6 | GitHub Actions "hello" workflow passes on push | Green check on GitHub |
| 3.7 | GitHub Actions pipeline workflow has correct YAML | `pipeline.yml` passes YAML lint |

---

## D4: IaC Scripts + Architecture v2 + Acceptance Criteria

**Target:** Week 4

| # | Criterion | Verification |
|---|---|---|
| 4.1 | Terraform config provisions all containers | `terraform validate` passes |
| 4.2 | Terraform can `plan` and `apply` the full stack | `terraform plan` shows all resources |
| 4.3 | Architecture v2 includes infrastructure + CI/CD diagrams | 4 Mermaid diagrams in architecture doc |
| 4.4 | Acceptance criteria defined for all 12 deliverables | This document exists and is complete |
| 4.5 | README enables clone-to-run in <10 minutes | README has prerequisites + step-by-step setup |

---

## D5: Ingestion Module + Unit Tests

**Target:** Weeks 5–6

| # | Criterion | Verification |
|---|---|---|
| 5.1 | Python script downloads ETSI CSV exports | Script fetches `ISLD-export.csv` successfully |
| 5.2 | Raw data stored in staging area (`data/raw/`) | Files appear in `data/raw/` after run |
| 5.3 | Ingestion logs: timestamp, source, record count, status | JSON log output per run |
| 5.4 | Unit tests cover: download, parsing, error handling | `pytest tests/test_ingestion.py` all pass |
| 5.5 | ≥80% code coverage for ingestion module | Coverage report shows ≥80% |

---

## D6: Validation Module + Dedup + Reports

**Target:** Weeks 6–7

| # | Criterion | Verification |
|---|---|---|
| 6.1 | Schema validation catches malformed records | Test with intentionally bad data passes |
| 6.2 | Null checks on required fields (declaration_id, patent_number, company) | Null records are rejected |
| 6.3 | Deduplication by composite key (patent_number + spec_number) | Duplicates are removed, count logged |
| 6.4 | Validation report generated per run (JSON) | Report includes pass/fail/skip counts |
| 6.5 | Unit tests for all validation rules | `pytest tests/test_validation.py` all pass |

---

## D7: Enrichment Module + 3GPP Classification

**Target:** Weeks 7–8

| # | Criterion | Verification |
|---|---|---|
| 7.1 | 3GPP release auto-classified from spec version | `V17.6.0` → Release 17 correctly |
| 7.2 | Technology generation derived from spec series | `38.xxx` → 5G correctly |
| 7.3 | Overdeclaration flagging works | Same patent in unrelated specs gets flagged |
| 7.4 | EPO API integration returns bibliographic data | Test patent returns title + dates |
| 7.5 | Enriched records written to PostgreSQL | `SELECT COUNT(*) FROM sep_records` > 0 |

---

## D8: End-to-End ETL Pipeline

**Target:** Weeks 8–9

| # | Criterion | Verification |
|---|---|---|
| 8.1 | Pipeline runs ingest → validate → enrich → index without errors | Single command runs full pipeline |
| 8.2 | DVC tracks each pipeline run | `dvc repro` creates new version |
| 8.3 | Integration tests cover full flow | `pytest tests/test_integration.py` passes |
| 8.4 | Performance benchmarks recorded | Run time, memory, throughput documented |
| 8.5 | Input/output contracts documented per module | Each module has spec doc |

---

## D9: Full CI/CD Pipeline + Indexing

**Target:** Week 10

| # | Criterion | Verification |
|---|---|---|
| 9.1 | GitHub Actions: lint → test → build → push | All stages pass on push to main |
| 9.2 | Push to main triggers indexing + deploy | Elasticsearch updated after merge |
| 9.3 | Enriched data searchable in Elasticsearch | Query returns results within 5 min of pipeline |
| 9.4 | Docker images pushed to registry | Images available on GHCR/Docker Hub |

---

## D10: Deployment + RBAC + Rollback

**Target:** Week 11

| # | Criterion | Verification |
|---|---|---|
| 10.1 | Kubernetes manifests OR Docker Compose for staging | `kubectl apply` or `docker compose up` works |
| 10.2 | One-command rollback to previous stable version | Rollback script documented and tested |
| 10.3 | Automated database backups | Backup cron/script runs, restore tested |
| 10.4 | RBAC: write access requires authentication | Unauthenticated write request returns 403 |
| 10.5 | Read-only public API accessible | GET request returns data without auth |

---

## D11: Monitoring Stack

**Target:** Week 12

| # | Criterion | Verification |
|---|---|---|
| 11.1 | Prometheus collects pipeline metrics | `/metrics` endpoint returns data |
| 11.2 | Grafana dashboard shows pipeline health | Dashboard accessible at :3000 |
| 11.3 | ELK stack captures audit logs | Kibana shows pipeline log entries |
| 11.4 | Audit trail for every record change | Changed records have audit entries |

---

## D12: Final Documentation + Handoff

**Target:** Weeks 15–16

| # | Criterion | Verification |
|---|---|---|
| 12.1 | Architecture doc is final and complete | All diagrams updated to reflect reality |
| 12.2 | Runbooks for common ops tasks | Runbook covers ≥5 scenarios |
| 12.3 | Developer onboarding guide | New developer can run from scratch |
| 12.4 | Handoff package: repo, docs, credentials, runbooks | Package reviewed by mentor |
| 12.5 | Retrospective write-up | Lessons learned documented |
