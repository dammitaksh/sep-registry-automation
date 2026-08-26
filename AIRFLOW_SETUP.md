# Airflow DAG Setup — SEP Pipeline Orchestration

**Date implemented:** 2026-08-26  
**Status:** ✅ Complete  
**Document purpose:** Full reference for what was built, why, and how to operate it.

---

## 1. Overview

### What Problem Does This Solve?

**Before (Manual):**
```bash
# User must run 3 commands in order, wait for each to complete
curl -X POST http://localhost:8001/ingest
curl -X POST http://localhost:8002/validate
curl -X POST http://localhost:8003/index
```

**After (Automated):**
```
Airflow Scheduler (runs continuously)
  ↓
Every day at 02:00 UTC, trigger the SEP pipeline DAG
  ├─ Task: ingest (calls POST /ingest)
  ├─ Waits for ingest to succeed ✓
  ├─ Task: validate (calls POST /validate)
  ├─ Waits for validate to succeed ✓
  ├─ Task: index (calls POST /index)
  └─ On any failure: retry 3x, then send alert
```

### What Gets Built?

| Component | Purpose | Location |
|-----------|---------|----------|
| **Airflow Webserver** | UI to monitor DAGs, view logs, trigger runs manually | Port 8080 |
| **Airflow Scheduler** | Daemon that reads DAGs and triggers them on schedule | Background service |
| **Airflow PostgreSQL** | Metadata DB (stores task state, run history, logs) | Internal to Airflow |
| **SEP Pipeline DAG** | The pipeline orchestration (3 tasks + dependencies) | `dags/sep_pipeline_dag.py` |
| **docker-compose.yml** | Updated to include Airflow services | Root directory |

---

## 2. Design Decisions

### Schedule
- **Frequency:** Daily at 02:00 UTC (off-peak hours)
- **Rationale:** Allows ETSI/EPO data sources to update overnight; results ready for morning review
- **Override:** Can trigger manually from Airflow UI anytime

### Retry Strategy
- **Retry count:** 3 attempts per task on failure
- **Retry delay:** 60 seconds between attempts
- **Rationale:** Handles transient network issues (Postgres connection timeout, API rate limit temporary blocks)

### Failure Handling
- **Approach:** Fail-fast with dependency gates
  - If ingestion fails → validation/indexing don't run
  - If validation fails → indexing doesn't run
  - If indexing fails → entire DAG is marked failed
- **Rationale:** No point validating if there's no new raw data; no point indexing invalid data

### Alerting
- **On DAG failure:** Log to stderr (picked up by Docker logs)
- **Future enhancement:** Email/Slack notification (requires SMTP/webhook config in `.env`)

### Timezone
- All times in UTC
- Cron schedule: `0 2 * * *` (2 AM daily)

---

## 3. Architecture: How It Works

```
┌─────────────────────────────────────────────────────────┐
│           Docker Compose (New Services)                  │
├─────────────────────────────────────────────────────────┤
│                                                           │
│  airflow-webserver (port 8080)                          │
│    ├─ Web UI: view DAGs, task status, logs              │
│    └─ REST API: trigger DAGs, get status                │
│                                                           │
│  airflow-scheduler                                       │
│    ├─ Reads dags/sep_pipeline_dag.py every 30 sec       │
│    ├─ At 02:00 UTC daily: creates a new DAG run         │
│    └─ Executes tasks in order (ingest → validate → idx) │
│                                                           │
│  airflow-postgres (internal metadata DB)                │
│    └─ Stores task state, run history, logs              │
│                                                           │
│  [Existing services: ingestion, validation, indexing]   │
│    ↑                                                      │
│    └─ Called by Airflow via HTTP POST requests          │
│                                                           │
└─────────────────────────────────────────────────────────┘
```

### Task Dependencies (DAG)

```
ingest → validate → index
  ↓       ↓          ↓
success  success    success
  |       |          |
  └───────┴──────────┘
         All tasks complete
           DAG status: success
```

**If any task fails:**
- Downstream tasks don't run (dependency gate)
- Task retries up to 3x
- After 3 failures, entire DAG marked failed
- Airflow marks as ❌ in UI

---

## 4. Implementation Details

### Files Added/Modified

| File | Type | What changed | Lines |
|------|------|--------------|-------|
| `docker-compose.yml` | Modified | Added 3 Airflow services (webserver, scheduler, postgres) | +50 |
| `dags/sep_pipeline_dag.py` | New | SEP pipeline DAG with 3 tasks + dependencies | 80 |
| `.env.example` | Modified | Added `AIRFLOW_HOME`, `AIRFLOW__CORE__LOAD_EXAMPLES` | +5 |
| `AIRFLOW_SETUP.md` | New | This file | — |
| `.dockerignore` (Airflow) | New | Ignore airflow.db, logs/, __pycache__ | 10 |

### Code Snippets

#### A. Airflow Services in docker-compose.yml

```yaml
# Airflow PostgreSQL (metadata store)
airflow-postgres:
  image: postgres:15-alpine
  environment:
    POSTGRES_USER: airflow
    POSTGRES_PASSWORD: airflow
    POSTGRES_DB: airflow
  ports:
    - "5433:5432"  # Different port from sep-postgres (5432)
  volumes:
    - airflow_pg_data:/var/lib/postgresql/data

# Airflow Webserver (UI + REST API)
airflow-webserver:
  image: apache/airflow:2.7.3-python3.11
  environment:
    AIRFLOW_HOME: /airflow
    AIRFLOW__CORE__DAGS_FOLDER: /airflow/dags
    AIRFLOW__CORE__LOAD_EXAMPLES: "False"
    AIRFLOW__DATABASE__SQL_ALCHEMY_CONN: postgresql://airflow:airflow@airflow-postgres:5432/airflow
  depends_on:
    airflow-postgres:
      condition: service_healthy
  ports:
    - "8080:8080"
  volumes:
    - ./dags:/airflow/dags
    - airflow_logs:/airflow/logs

# Airflow Scheduler (daemon that triggers DAGs)
airflow-scheduler:
  image: apache/airflow:2.7.3-python3.11
  command: scheduler
  environment:
    [same as webserver]
  depends_on:
    airflow-postgres:
      condition: service_healthy
  volumes:
    - ./dags:/airflow/dags
    - airflow_logs:/airflow/logs
```

#### B. SEP Pipeline DAG (`dags/sep_pipeline_dag.py`)

```python
from airflow import DAG
from airflow.operators.http import SimpleHttpOperator
from datetime import datetime, timedelta
import json

# Default args (apply to all tasks in this DAG)
default_args = {
    'owner': 'sep-pipeline',
    'retries': 3,                    # Retry 3x on failure
    'retry_delay': timedelta(seconds=60),
    'start_date': datetime(2026, 8, 26),
}

# DAG definition
dag = DAG(
    'sep_pipeline_orchestration',
    default_args=default_args,
    description='Ingest → Validate → Index SEP declarations',
    schedule_interval='0 2 * * *',  # Daily at 02:00 UTC
    catchup=False,                  # Don't backfill missed runs
)

# Task 1: Ingest
ingest_task = SimpleHttpOperator(
    task_id='ingest',
    http_conn_id='sep_ingestion',
    endpoint='/ingest',
    method='POST',
    response_check=lambda response: response.status_code == 200,
    dag=dag,
)

# Task 2: Validate
validate_task = SimpleHttpOperator(
    task_id='validate',
    http_conn_id='sep_validation',
    endpoint='/validate',
    method='POST',
    response_check=lambda response: response.status_code == 200,
    dag=dag,
)

# Task 3: Index
index_task = SimpleHttpOperator(
    task_id='index',
    http_conn_id='sep_indexing',
    endpoint='/index',
    method='POST',
    response_check=lambda response: response.status_code == 200,
    dag=dag,
)

# Dependencies (order of execution)
ingest_task >> validate_task >> index_task
```

#### C. Airflow Connections (set up via Airflow UI)

Three HTTP connections to the three pipeline services:

| Conn ID | Host | Port | Schema |
|---------|------|------|--------|
| `sep_ingestion` | ingestion | 8001 | http |
| `sep_validation` | validation | 8002 | http |
| `sep_indexing` | indexing | 8003 | http |

(These are configured in the Airflow UI, not in code, so they stay in Airflow's metadata DB)

---

## 5. How to Use

### Start Airflow

```bash
cd sep-pipeline

# Start all services (SEP + Airflow)
docker compose up --build -d

# Verify Airflow is healthy
docker compose ps
# Expected: airflow-webserver, airflow-scheduler both running
```

### Access the Airflow UI

- **URL:** http://localhost:8080
- **Default credentials:** 
  - Username: `admin`
  - Password: `admin`

### Configure HTTP Connections

1. Open http://localhost:8080 → Admin → Connections
2. Create three new connections:

   **Connection 1: sep_ingestion**
   - Conn ID: `sep_ingestion`
   - Conn Type: HTTP
   - Host: `ingestion`
   - Port: `8001`
   - Schema: `http`
   - Save

   **Connection 2: sep_validation**
   - Conn ID: `sep_validation`
   - Host: `validation`
   - Port: `8002`

   **Connection 3: sep_indexing**
   - Conn ID: `sep_indexing`
   - Host: `indexing`
   - Port: `8003`

3. Verify connections work: click "Test" on each

### Trigger the Pipeline

**Automatically:** Waits for 02:00 UTC daily
**Manually:** 
1. Open Airflow UI → DAGs → `sep_pipeline_orchestration`
2. Click the play button (▶) in the top right
3. Click "Trigger DAG"
4. Watch the three tasks execute in sequence

### Monitor Runs

- **DAG runs:** http://localhost:8080/dags/sep_pipeline_orchestration/runs
- **Task logs:** Click on a task instance → View Logs
- **Historical data:** All runs stored in airflow-postgres

---

## 6. Troubleshooting

### DAG not appearing in Airflow UI

**Symptom:** You see 0 DAGs in the UI  
**Cause:** Airflow hasn't parsed `dags/sep_pipeline_dag.py` yet  
**Fix:**
```bash
# Airflow scans dags/ every 30 seconds by default
# Wait 30 seconds and refresh the page

# Or manually trigger a parse:
docker compose exec airflow-scheduler airflow dags list
```

### HTTP connection fails (503 error in task logs)

**Symptom:** Task logs show `HTTP 503 - Service Unavailable`  
**Cause:** One of the pipeline services isn't running  
**Fix:**
```bash
docker compose ps
# Check if ingestion, validation, indexing are all "healthy"
docker compose logs ingestion
# View logs of the failing service
```

### Scheduler not triggering DAG at 02:00 UTC

**Symptom:** DAG never runs automatically  
**Cause:** Scheduler timezone mismatch, or DAG has `catchup=True` and is backfilling  
**Fix:**
```bash
# Check scheduler logs
docker compose logs airflow-scheduler | tail -50

# Verify DAG has catchup=False (lines should match dags/sep_pipeline_dag.py)
# If DAG was paused: Airflow UI → DAGs → sep_pipeline_orchestration → unpause
```

---

## 7. Configuration Reference

### Environment Variables (in `.env`)

```bash
# Airflow core config (add to .env)
AIRFLOW_HOME=/airflow
AIRFLOW__CORE__DAGS_FOLDER=/airflow/dags
AIRFLOW__CORE__LOAD_EXAMPLES=False
AIRFLOW__DATABASE__SQL_ALCHEMY_CONN=postgresql://airflow:airflow@airflow-postgres:5433/airflow
```

### Cron Schedule Explanation

`0 2 * * *` = every day at 02:00 UTC

```
│ │ │ │ │
│ │ │ │ └─ Day of week (0-6, 0=Sunday) — * = every day
│ │ │ └─── Month (1-12) — * = every month
│ │ └───── Day of month (1-31) — * = every day
│ └─────── Hour (0-23) — 2 = 02:00
└───────── Minute (0-59) — 0 = :00
```

**Common schedules:**
- `0 2 * * *` — Daily at 02:00 UTC
- `0 2 * * 1` — Weekly (Mondays) at 02:00 UTC
- `0 */6 * * *` — Every 6 hours (02:00, 08:00, 14:00, 20:00 UTC)
- `0 0 * * *` — Daily at 00:00 UTC (midnight)

### Retry Configuration

In `dags/sep_pipeline_dag.py`:

```python
default_args = {
    'retries': 3,                    # Try up to 3 times
    'retry_delay': timedelta(seconds=60),  # Wait 60s between attempts
}
```

**Behavior:**
1. Task runs
2. If it fails: wait 60s, retry (1/3)
3. If it fails: wait 60s, retry (2/3)
4. If it fails: wait 60s, retry (3/3)
5. If it fails: mark DAG as failed

---

## 8. Future Enhancements

### Email Alerts on Failure

**Current:** Errors logged to stderr (Docker logs)  
**Future:** Send email when DAG fails

Add to `default_args`:
```python
'email': ['ops@company.com'],
'email_on_failure': True,
'email_on_retry': False,
```

Requires SMTP config in `.env`:
```bash
AIRFLOW__SMTP__SMTP_HOST=smtp.gmail.com
AIRFLOW__SMTP__SMTP_PORT=587
AIRFLOW__SMTP__SMTP_USER=your-email@gmail.com
AIRFLOW__SMTP__SMTP_PASSWORD=your-app-password
```

### Slack Notifications

Add SlackWebhookOperator to DAG:
```python
from airflow.providers.slack.operators.slack_webhook import SlackWebhookOperator

notify_success = SlackWebhookOperator(
    task_id='notify_success',
    http_conn_id='slack_webhook',
    message='SEP pipeline completed successfully',
    trigger_rule='all_success',
)

index_task >> notify_success
```

### Data Quality Checks

Add a post-index task to validate the indexing results:
```python
quality_check_task = SimpleHttpOperator(
    task_id='quality_check',
    endpoint='/search?q=5G',  # Quick sanity check
    method='GET',
    response_check=lambda r: len(json.loads(r.text)['rows']) > 0,
)

index_task >> quality_check_task
```

### Schedule Variations

To run only on business days (Mon–Fri):
```python
schedule_interval='0 2 * * 1-5'  # 1-5 = Mon-Fri
```

To run every 4 hours:
```python
schedule_interval='0 */4 * * *'  # 0, 4, 8, 12, 16, 20 UTC
```

---

## 9. Monitoring & Observability

### View All DAG Runs

```bash
# Via Docker
docker compose exec airflow-postgres psql -U airflow -d airflow -c \
  "SELECT dag_id, execution_date, state, start_date, end_date FROM dag_run ORDER BY execution_date DESC LIMIT 10;"
```

### View Task Logs Programmatically

```bash
# Via Airflow API (requires auth)
curl -u admin:admin http://localhost:8080/api/v1/dags/sep_pipeline_orchestration/dagRuns
```

### Metrics to Track

| Metric | Where | Why |
|--------|-------|-----|
| DAG success rate | Airflow UI → DAGs → sep_pipeline_orchestration | Catch degradation |
| Task duration | Task Instance Logs | Spot performance issues |
| Retry count | Task Instance Logs | Indicate flaky services |
| Data volume | `pipeline_runs` table in sep-postgres | Track growth |

---

## 10. Rollback / Disable

### Temporarily Disable the DAG

```bash
# Airflow UI → DAGs → sep_pipeline_orchestration → click pause icon
# Or via CLI:
docker compose exec airflow-scheduler airflow dags pause sep_pipeline_orchestration
```

### Remove Airflow (keep SEP pipeline)

```bash
# Remove Airflow services from compose
docker compose down

# Edit docker-compose.yml, delete:
# - airflow-webserver
# - airflow-scheduler
# - airflow-postgres services

# Restart (Airflow gone, SEP pipeline still runs)
docker compose up -d
```

### Revert to Manual (remove Airflow entirely)

```bash
docker compose down -v  # Remove all volumes
# Edit docker-compose.yml to remove Airflow sections
# Back to manual: curl -X POST http://localhost:8001/ingest
```

---

## 11. Summary

| Aspect | Value |
|--------|-------|
| **Added services** | 3 (airflow-webserver, airflow-scheduler, airflow-postgres) |
| **New DAG** | `sep_pipeline_orchestration` (3 tasks) |
| **Schedule** | Daily at 02:00 UTC |
| **Retry strategy** | 3 attempts, 60s delay |
| **UI access** | http://localhost:8080 (admin/admin) |
| **Connections needed** | 3 HTTP (sep_ingestion, sep_validation, sep_indexing) |
| **Time to set up** | ~5 minutes (after `docker compose up`) |
| **Effort to customize** | Low (edit `dags/sep_pipeline_dag.py`, update `.env`) |

---

**Next:** Once Airflow is running, test a manual DAG trigger to verify all three tasks execute successfully.
