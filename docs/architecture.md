# SEP Pipeline — System Architecture

## Version 2.0 — Updated with Infrastructure & CI/CD Diagrams

---

## 1. High-Level System Architecture

```mermaid
graph TB
    subgraph Sources["Data Sources"]
        ETSI["ETSI IPR Database<br/>(CSV exports)"]
        EPO["EPO Open Patent<br/>Services API"]
        USPTO["USPTO PatentsView<br/>API"]
        GPP["3GPP Specifications<br/>Portal"]
    end

    subgraph Pipeline["Processing Pipeline (Docker)"]
        direction TB
        ING["Ingestion Service<br/>Fetch & store raw data"]
        VAL["Validation Service<br/>Schema checks, dedup"]
        ENR["Enrichment Service<br/>Metadata tagging, classification"]
        IDX["Indexing Service<br/>Push to search engine"]
    end

    subgraph Storage["Storage Layer"]
        PG["PostgreSQL 15<br/>(structured records)"]
        MS["Manticore Search 6.3<br/>(full-text & vector search)"]
        S3["S3 / MinIO<br/>(raw data staging)"]
        DVC["DVC<br/>(dataset versioning)"]
    end

    subgraph Serving["Serving Layer"]
        API["FastAPI<br/>REST API"]
        UI["Frontend / UI<br/>(consumer)"]
    end

    subgraph Ops["Operations"]
        PROM["Prometheus<br/>(metrics)"]
        GRAF["Grafana<br/>(dashboards)"]
        ELK["ELK Stack<br/>(audit logging)"]
    end

    ETSI --> ING
    EPO --> ENR
    USPTO --> ENR
    GPP --> ENR

    ING --> VAL
    VAL --> ENR
    ENR --> IDX

    ING --> S3
    ENR --> PG
    IDX --> ES
    ING --> DVC

    PG --> API
    ES --> API
    API --> UI

    Pipeline --> PROM
    PROM --> GRAF
    Pipeline --> ELK
```

---

## 2. Data Flow Diagram

```mermaid
flowchart LR
    A["ETSI CSV<br/>(ISLD-export.csv)"] -->|"HTTP download"| B["Raw Staging<br/>(data/raw/)"]
    B -->|"Read CSV"| C["Ingestion<br/>Module"]
    C -->|"Parsed records"| D["Validation<br/>Module"]
    D -->|"Clean records"| E["Enrichment<br/>Module"]
    E -->|"Enriched records"| F["Indexing<br/>Module"]

    D -->|"Rejected records"| R["Validation<br/>Report (JSON)"]

    E -->|"INSERT/UPDATE"| G["PostgreSQL"]
    F -->|"Bulk index"| H["Manticore Search"]

    C -->|"Track version"| I["DVC<br/>(Git + data hash)"]

    subgraph External["External API Calls"]
        E -->|"Patent lookup"| J["EPO OPS API"]
        E -->|"US patent data"| K["USPTO API"]
    end
```

---

## 3. CI/CD Pipeline Flow

```mermaid
flowchart LR
    subgraph Trigger["Trigger"]
        PUSH["Push to main"]
        PR["Pull Request"]
    end

    subgraph CI["GitHub Actions CI"]
        LINT["Lint<br/>(flake8/ruff)"]
        TEST["Unit Tests<br/>(pytest)"]
        BUILD["Docker Build<br/>(all services)"]
        PUSH_IMG["Push Image<br/>(Docker Hub/GHCR)"]
    end

    subgraph CD["GitHub Actions CD"]
        DVC_REPRO["DVC Repro<br/>(run pipeline)"]
        DEPLOY["Deploy<br/>(docker compose up)"]
        HEALTH["Health Check<br/>(curl endpoints)"]
    end

    PUSH --> LINT
    PR --> LINT
    LINT --> TEST
    TEST --> BUILD
    BUILD --> PUSH_IMG
    PUSH_IMG --> DVC_REPRO
    DVC_REPRO --> DEPLOY
    DEPLOY --> HEALTH
```

---

## 4. Infrastructure Diagram

```mermaid
graph TB
    subgraph Terraform["Terraform (IaC)"]
        TF["main.tf<br/>Docker Provider"]
    end

    subgraph DockerHost["Docker Host (Local)"]
        NET["sep_network<br/>(bridge)"]

        subgraph Services["Pipeline Services"]
            S1["ingestion_service<br/>:8001"]
            S2["validation_service<br/>:8002"]
            S3S["indexing_service<br/>:8003"]
        end

        subgraph Data["Data Services"]
            PG["sep_postgres<br/>:5432"]
            MS["sep_manticore<br/>:9308"]
        end

        subgraph Volumes["Persistent Volumes"]
            V1["pgdata"]
            V2["manticore_data"]
        end
    end

    TF -->|"Provisions"| NET
    TF -->|"Provisions"| Services
    TF -->|"Provisions"| Data

    S1 --- NET
    S2 --- NET
    S3S --- NET
    PG --- NET
    ES --- NET

    PG --- V1
    ES --- V2
```

---

## 5. Component Specifications

### 5.1 Ingestion Service
| Property | Value |
|---|---|
| Language | Python 3.11 |
| Input | ETSI CSV files (HTTP download) |
| Output | Parsed records → validation queue |
| Storage | Raw files → `data/raw/`, versioned via DVC |
| Container | `sep-ingestion:latest` |

### 5.2 Validation Service
| Property | Value |
|---|---|
| Language | Python 3.11 |
| Input | Parsed records from ingestion |
| Output | Clean records → enrichment, rejected → report |
| Logic | Schema validation, null checks, deduplication |
| Container | `sep-validation:latest` |

### 5.3 Enrichment Service
| Property | Value |
|---|---|
| Language | Python 3.11 |
| Input | Validated records |
| Output | Enriched records → PostgreSQL + indexing |
| External APIs | EPO OPS, USPTO PatentsView, 3GPP spec rules |
| Container | `sep-enrichment:latest` |

### 5.4 Indexing Service
| Property | Value |
|---|---|
| Language | Python 3.11 |
| Input | Enriched records from PostgreSQL |
| Output | Manticore Search index (`sep_records`) |
| Container | `sep-indexing:latest` |

---

## 6. Network & Port Mapping

| Service | Internal Port | External Port | Protocol |
|---|---|---|---|
| PostgreSQL | 5432 | 5432 | TCP |
| Manticore Search | 9308 / 9306 | 9308 / 9306 | HTTP / SQL |
| Ingestion | 8001 | 8001 | HTTP |
| Validation | 8002 | 8002 | HTTP |
| Indexing | 8003 | 8003 | HTTP |
| FastAPI (`services/api`, added 2026-08-17) | 8000 | 8000 | HTTP |
| Grafana (future) | 3000 | 3000 | HTTP |
| Prometheus (future) | 9090 | 9090 | HTTP |

---

## 7. Security Architecture (Planned)

| Layer | Mechanism |
|---|---|
| Secrets | Environment variables via `.env` (never committed) |
| DB Access | Username/password auth, connection via Docker network |
| API Access | RBAC — write requires auth, read is public |
| Containers | Non-root user, minimal base images (`python:3.11-slim`) |
| CI/CD | GitHub Secrets for credentials, no plaintext |
| Audit | Every record change logged with timestamp + actor |

---

## 8. DVC Data Versioning Strategy

```
Git repo (code)          DVC (data)
├── .dvc/config          ├── data/raw/ISLD-export.csv
├── data/raw/*.dvc  ────▶├── data/raw/GD-export.csv
├── data/processed/*.dvc ├── data/processed/enriched.json
└── dvc.lock             └── (stored in local DVC remote)
```

- Git tracks `.dvc` pointer files (small metadata files)
- DVC tracks actual data files (large CSVs, processed datasets)
- Every pipeline run creates a new DVC version
- `dvc repro` reruns the pipeline reproducibly
- Local DVC remote at `dvc_remote/` for development
