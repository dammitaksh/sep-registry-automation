"""SEP Pipeline - Ingestion Service.

Lands source SEP declarations into the raw data zone and records each
execution in the pipeline_runs table. Source is a bundled ETSI ISLD fixture
export; the same interface accepts live source connectors later.
"""

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import uvicorn
from fastapi import FastAPI, HTTPException

FIXTURES_PATH = Path(os.getenv("FIXTURES_PATH", "/app/fixtures"))
RAW_DATA_PATH = Path(os.getenv("RAW_DATA_PATH", "/app/data/raw"))
AUDIT_LOG_PATH = Path(os.getenv("AUDIT_LOG_PATH", "/app/data/logs/ingestion_audit.log"))
DATABASE_URL = os.getenv("DATABASE_URL", "")
PIPELINE_VERSION = os.getenv("PIPELINE_VERSION", "0.1.0")

app = FastAPI(title="SEP Ingestion Service", version=PIPELINE_VERSION)


def audit(event: str, **fields) -> None:
    """Append a structured audit entry. Never raises."""
    try:
        AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": "ingestion",
            "event": event,
            **fields,
        }
        with AUDIT_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError as exc:
        print(f"[audit] failed to write {AUDIT_LOG_PATH}: {exc}", flush=True)


def record_run(run_id: str, status: str, counts: dict, error: str | None = None) -> bool:
    """Best-effort write to pipeline_runs. Returns True if persisted."""
    if not DATABASE_URL:
        return False
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=5) as conn:
            conn.execute(
                """
                INSERT INTO pipeline_runs
                    (run_id, status, stage, records_input, records_output,
                     records_failed, completed_at, error_message, dvc_version, metadata)
                VALUES (%s, %s, 'ingestion', %s, %s, %s, NOW(), %s, %s, %s)
                ON CONFLICT (run_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    completed_at = EXCLUDED.completed_at,
                    records_output = EXCLUDED.records_output,
                    error_message = EXCLUDED.error_message
                """,
                (
                    run_id,
                    status,
                    counts.get("input", 0),
                    counts.get("output", 0),
                    counts.get("failed", 0),
                    error,
                    PIPELINE_VERSION,
                    json.dumps({"source": str(FIXTURES_PATH)}),
                ),
            )
        return True
    except Exception as exc:  # noqa: BLE001 - DB must never break ingestion
        print(f"[pipeline_runs] write failed: {exc}", flush=True)
        audit("db_write_failed", run_id=run_id, error=str(exc))
        return False


def load_source_records() -> list[dict]:
    """Read every JSON fixture in the source directory."""
    if not FIXTURES_PATH.exists():
        raise FileNotFoundError(f"source path {FIXTURES_PATH} does not exist")
    records: list[dict] = []
    for path in sorted(FIXTURES_PATH.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        records.extend(payload if isinstance(payload, list) else [payload])
    return records


@app.get("/health")
def health() -> dict:
    return {
        "status": "healthy",
        "service": "ingestion",
        "raw_path_writable": os.access(RAW_DATA_PATH, os.W_OK) if RAW_DATA_PATH.exists() else False,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/ingest")
def ingest() -> dict:
    """Land all source records into the raw zone as individual JSON documents."""
    run_id = f"ingest-{uuid.uuid4().hex[:12]}"
    RAW_DATA_PATH.mkdir(parents=True, exist_ok=True)

    try:
        source_records = load_source_records()
    except (OSError, json.JSONDecodeError) as exc:
        record_run(run_id, "failed", {}, str(exc))
        audit("ingest_failed", run_id=run_id, error=str(exc))
        raise HTTPException(status_code=500, detail=f"source read failed: {exc}") from exc

    written, failed = [], []
    for record in source_records:
        declaration_id = record.get("declaration_id")
        if not declaration_id:
            failed.append({"reason": "missing declaration_id", "record": record})
            continue
        record["_ingested_at"] = datetime.now(timezone.utc).isoformat()
        record["_run_id"] = run_id
        record["_pipeline_version"] = PIPELINE_VERSION
        target = RAW_DATA_PATH / f"{declaration_id}.json"
        target.write_text(json.dumps(record, indent=2), encoding="utf-8")
        written.append(declaration_id)

    counts = {"input": len(source_records), "output": len(written), "failed": len(failed)}
    persisted = record_run(run_id, "success", counts)
    audit("ingest_completed", run_id=run_id, **counts, db_recorded=persisted)

    return {
        "run_id": run_id,
        "status": "success",
        "records_read": counts["input"],
        "records_written": counts["output"],
        "records_failed": counts["failed"],
        "written_to": str(RAW_DATA_PATH),
        "declaration_ids": written,
        "failures": failed,
        "pipeline_run_persisted": persisted,
    }


@app.get("/records")
def list_records() -> dict:
    """List declaration IDs currently sitting in the raw zone."""
    if not RAW_DATA_PATH.exists():
        return {"count": 0, "records": []}
    ids = sorted(p.stem for p in RAW_DATA_PATH.glob("*.json"))
    return {"count": len(ids), "records": ids, "raw_path": str(RAW_DATA_PATH)}


@app.get("/records/{declaration_id}")
def get_record(declaration_id: str) -> dict:
    path = RAW_DATA_PATH / f"{declaration_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"{declaration_id} not found in raw zone")
    return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    RAW_DATA_PATH.mkdir(parents=True, exist_ok=True)
    print(f"[SEP Ingestion] source={FIXTURES_PATH} raw={RAW_DATA_PATH}", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8001")))
