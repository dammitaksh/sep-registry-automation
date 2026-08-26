"""
sep_pipeline_orchestration -- the scheduler the pipeline never had.

Until now the three ETL stages were driven by hand, in order, with curl:

    POST :8001/ingest  ->  POST :8002/validate  ->  POST :8003/index

Nothing chained them; skipping a step just made the next one return 400.
This DAG is that chain, on a schedule, with retries and a run history.

It calls exactly the same HTTP endpoints a human would, so the services
themselves needed no changes and remain independently runnable (FR-26).

Connections are supplied as AIRFLOW_CONN_* environment variables in
docker-compose.yml, so there is no manual "create three connections in the
UI" step -- see AIRFLOW_SETUP.md.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

from airflow import DAG
from airflow.providers.http.operators.http import SimpleHttpOperator

# CPU inference costs 30-150s per generation call, so a full AI pass over
# /validate was measured at 275s for 11 records. Set SEP_PIPELINE_AI=false to
# run the stages deterministically (what tests/integration/ uses) -- the query
# string is the documented per-stage switch, identical to `?ai=false` by hand.
_AI_ENABLED = os.getenv("SEP_PIPELINE_AI", "true").strip().lower() != "false"
_AI_QS = "" if _AI_ENABLED else "?ai=false"

default_args = {
    "owner": "sep-pipeline",
    # Transient causes only -- a Postgres connection blip, Manticore mid-restart.
    # A 400 ("raw zone is empty") is deterministic and will fail all 3 attempts,
    # which is the correct outcome: it means the previous stage produced nothing.
    "retries": 3,
    "retry_delay": timedelta(seconds=60),
    "retry_exponential_backoff": True,
}


def _summarise(stage: str):
    """Log the stage's own run summary into the Airflow task log.

    Without this the task log only proves HTTP 200; with it, the counts the
    runbook documents by hand (records_read / records_valid / records_indexed)
    are visible per run in the UI, and stay queryable in the Airflow DB.
    """

    def _filter(response):
        try:
            body = response.json()
        except ValueError:
            print(f"[{stage}] non-JSON response: {response.text[:500]}")
            return None
        print(f"[{stage}] {json.dumps(body, indent=2, default=str)[:4000]}")
        return body

    return _filter


with DAG(
    dag_id="sep_pipeline_orchestration",
    description="Ingest -> validate -> index the SEP registry",
    default_args=default_args,
    start_date=datetime(2026, 8, 26),
    schedule="0 2 * * *",  # 02:00 UTC daily -- off-peak, results ready by morning
    catchup=False,  # a missed night is not worth replaying; the sources are cumulative
    max_active_runs=1,  # stages share the raw/processed volumes; never overlap runs
    tags=["sep", "etl"],
) as dag:
    ingest = SimpleHttpOperator(
        task_id="ingest",
        http_conn_id="sep_ingestion",
        endpoint=f"/ingest{_AI_QS}",
        method="POST",
        response_check=lambda r: r.status_code == 200,
        response_filter=_summarise("ingest"),
        execution_timeout=timedelta(minutes=10),
    )

    validate = SimpleHttpOperator(
        task_id="validate",
        http_conn_id="sep_validation",
        endpoint=f"/validate{_AI_QS}",
        method="POST",
        response_check=lambda r: r.status_code == 200,
        response_filter=_summarise("validate"),
        # The slowest stage by far: 4 enrichment agents per record on CPU.
        execution_timeout=timedelta(minutes=30),
    )

    index = SimpleHttpOperator(
        task_id="index",
        http_conn_id="sep_indexing",
        endpoint=f"/index{_AI_QS}",
        method="POST",
        response_check=lambda r: r.status_code == 200,
        response_filter=_summarise("index"),
        execution_timeout=timedelta(minutes=15),
    )

    # Strictly sequential, and each edge is a real data dependency, not just
    # ordering: validate reads what ingest wrote to the raw volume, index reads
    # what validate wrote to the processed volume. A failed upstream leaves the
    # downstream stage with nothing to do, so Airflow's default trigger rule
    # (all_success) skipping it is exactly the behaviour we want.
    ingest >> validate >> index
