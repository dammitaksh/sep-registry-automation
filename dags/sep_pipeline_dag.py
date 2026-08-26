"""
SEP Pipeline Orchestration DAG

Automatically orchestrates the three pipeline stages:
  1. Ingest (POST /ingest) — read fixtures + ETSI CSV, write to raw_data
  2. Validate (POST /validate) — schema check, dedup, enrich, write to Postgres
  3. Index (POST /index) — build Manticore index

Schedule: Daily at 02:00 UTC
Retry: 3 attempts per task, 60s delay between retries
Dependencies: Ingest → Validate → Index (fail-fast; if one fails, downstream don't run)
"""

from airflow import DAG
from airflow.operators.http import SimpleHttpOperator
from datetime import datetime, timedelta
import logging

logger = logging.getLogger(__name__)

# Default arguments (apply to all tasks)
default_args = {
    'owner': 'sep-pipeline',
    'description': 'SEP Registry automatic pipeline orchestration',
    'retries': 3,  # Retry up to 3 times on failure
    'retry_delay': timedelta(seconds=60),  # Wait 60 seconds between retries
    'start_date': datetime(2026, 8, 26),
    'catchup': False,  # Don't backfill missed runs
}

# DAG definition
dag = DAG(
    'sep_pipeline_orchestration',
    default_args=default_args,
    description='Ingest → Validate → Index SEP declarations daily',
    schedule_interval='0 2 * * *',  # Cron: Daily at 02:00 UTC
    tags=['sep', 'pipeline', 'orchestration'],
    max_active_runs=1,  # Only allow one run at a time
)

# ============================================================
# Task 1: Ingest
# ============================================================
ingest_task = SimpleHttpOperator(
    task_id='ingest',
    http_conn_id='sep_ingestion',
    endpoint='/ingest',
    method='POST',
    response_check=lambda response: response.status_code == 200,
    do_xcom_push=True,  # Push response to XCom for downstream tasks
    dag=dag,
)

# ============================================================
# Task 2: Validate
# ============================================================
validate_task = SimpleHttpOperator(
    task_id='validate',
    http_conn_id='sep_validation',
    endpoint='/validate',
    method='POST',
    response_check=lambda response: response.status_code == 200,
    do_xcom_push=True,
    dag=dag,
)

# ============================================================
# Task 3: Index
# ============================================================
index_task = SimpleHttpOperator(
    task_id='index',
    http_conn_id='sep_indexing',
    endpoint='/index',
    method='POST',
    response_check=lambda response: response.status_code == 200,
    do_xcom_push=True,
    dag=dag,
)

# ============================================================
# Task Dependencies (execution order)
# ============================================================
# ingest must complete successfully before validate can run
# validate must complete successfully before index can run
ingest_task >> validate_task >> index_task

# ============================================================
# DAG Behavior
# ============================================================
# If ingest fails:
#   → Airflow retries ingest 3 times
#   → If all 3 retries fail, mark DAG as failed
#   → validate and index do NOT run (dependency gate)
#
# If validate fails:
#   → Airflow retries validate 3 times
#   → If all 3 retries fail, mark DAG as failed
#   → index does NOT run (dependency gate)
#
# If index fails:
#   → Airflow retries index 3 times
#   → If all 3 retries fail, mark DAG as failed
#
# If all tasks succeed:
#   → DAG status is success
#   → Next run scheduled for tomorrow 02:00 UTC
