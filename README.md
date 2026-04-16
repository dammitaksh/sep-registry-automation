
## Repository Structure

```
sep-pipeline/
├── main.py                    # Root entry point (stub)
├── requirements.txt           # Python dependencies
├── Dockerfile                 # Root Docker image (Python 3.11-slim)
├── docker-compose.yml         # Orchestrates 3 services
├── .env.example               # DATABASE_URL, API_KEY, ELASTICSEARCH_URL
├── .gitignore
├── .dockerignore
├── .dvcignore
├── SEP_Tech_Stack_Decision.md # Architecture decision document
├── README.md                  # Project overview (incomplete)
│
├── src/                       # ⚠️ EMPTY — intended for pipeline code
│
├── services/                  # Microservices (Docker containers)
│   ├── ingestion/
│   │   ├── main.py            # Stub: "Running ingestion service..."
│   │   └── Dockerfile
│   ├── validation/
│   │   ├── main.py            # Stub: "Running validation service..."
│   │   └── Dockerfile
│   └── indexing/
│       ├── main.py            # Stub: "Running indexing service..."
│       └── Dockerfile
│
├── data/                      # Data directories (all empty)
│   ├── raw/
│   ├── processed/
│   └── external/
│
├── notebooks/                 # ⚠️ EMPTY
├── tests/                     # ⚠️ EMPTY
├── docs/                      # ⚠️ EMPTY
│
├── .dvc/                      # DVC initialized
│   └── config                 # Remote: s3://your-bucket/path (placeholder)
│
├── .github/workflows/
│   ├── hello.yml              # Smoke test CI (echo + python -c)
│   └── pipeline.yml           # Full CI: install, run, docker build, dvc
│
└── venv/                      # Local virtual environment
```

# SEP Data Lifecycle Pipeline

## Overview

Pipeline for ingestion, processing, enrichment, and indexing of SEP data.

## Stack

- Python
- Docker
- DVC (planned)
- Elasticsearch (planned)

## Structure

Explain folders briefly

## Setup

How to run locally
