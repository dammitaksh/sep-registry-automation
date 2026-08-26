"""SEP Pipeline - Ingestion Service.

Lands source SEP declarations into the raw data zone and records each
execution in the pipeline_runs table. Two source formats are read, merged,
and normalized into the same internal shape before anything downstream ever
sees them: bundled JSON fixtures (FIXTURES_PATH) and real ETSI ISLD-export.csv
files (ETSI_CSV_PATH) -- see parse_etsi_csv() for the real, documented column
mapping (docs/data_sources.md section 1). GD-export.csv (blanket declarations
with no specific patent number) is out of scope: sep_records.patent_number is
NOT NULL (db/init.sql), so a GD-style declaration has nowhere to go in this
schema.
"""

import csv
import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import boto3
import psycopg
import uvicorn
from fastapi import FastAPI, HTTPException, Query

from ai_agents import AI_AGENTS_URL, agents_reachable, ai_enabled, call_agent

FIXTURES_PATH = Path(os.getenv("FIXTURES_PATH", "/app/fixtures"))
ETSI_CSV_PATH = Path(os.getenv("ETSI_CSV_PATH", "/app/fixtures/etsi_csv"))
RAW_DATA_PATH = Path(os.getenv("RAW_DATA_PATH", "/app/data/raw"))
AUDIT_LOG_PATH = Path(os.getenv("AUDIT_LOG_PATH", "/app/data/logs/ingestion_audit.log"))
DATABASE_URL = os.getenv("DATABASE_URL", "")
PIPELINE_VERSION = os.getenv("PIPELINE_VERSION", "0.1.0")

# FR-01: ISLD-export.csv's LICD_REC_CONDI_FLAG is a Y/N FRAND-commitment flag,
# not our licensing_terms enum directly -- Y maps to FRAND, N to Unknown
# (not "Other": a declarant who withheld the FRAND commitment isn't
# necessarily offering some *other* named licensing scheme, we just don't know).
ISLD_LICENSING_MAP = {"Y": "FRAND", "N": "Unknown"}

# FR-03: S3-compatible staging area for raw data. Optional — unset means the
# local RAW_DATA_PATH volume is the only staging area, exactly as before.
S3_BUCKET = os.getenv("RAW_DATA_S3_BUCKET", "")
S3_PREFIX = os.getenv("RAW_DATA_S3_PREFIX", "raw/")
_s3_client = None

# Standard-deviations-from-baseline the drift agent is told to treat as
# significant (docs/ai_agent_integration.md Layer 2).
DRIFT_Z_SCORE = float(os.getenv("DRIFT_Z_SCORE", "2.0"))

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


def upload_to_s3(run_id: str, declaration_id: str, record: dict) -> bool:
    """Best-effort archival copy of a raw record to S3. Never raises.

    This is an additional copy, not the read path: validation still reads
    from RAW_DATA_PATH. A slow or unreachable bucket must never fail an
    ingest run, so any error here is caught, audited, and swallowed.
    """
    global _s3_client
    if not S3_BUCKET:
        return False
    try:
        if _s3_client is None:
            _s3_client = boto3.client("s3")
        _s3_client.put_object(
            Bucket=S3_BUCKET,
            Key=f"{S3_PREFIX}{run_id}/{declaration_id}.json",
            Body=json.dumps(record, indent=2).encode("utf-8"),
            ContentType="application/json",
        )
        return True
    except Exception as exc:  # noqa: BLE001 - S3 must never break ingestion
        print(f"[s3] upload failed for {declaration_id}: {exc}", flush=True)
        audit("s3_upload_failed", run_id=run_id, declaration_id=declaration_id, error=str(exc))
        return False


def _etsi_date(value: str | None) -> str | None:
    """ETSI's 'Reflected Date' column is a full ISO datetime; our schema wants
    a bare date. IPRD_SIGNATURE_DATE is already date-only and passes through
    unchanged either way."""
    value = (value or "").strip()
    return value.split("T", 1)[0] if value else None


def parse_etsi_csv(path: Path) -> list[dict]:
    """Parse one real ISLD-export.csv file into our internal declaration shape.

    Column names match the real, documented ETSI export exactly (see
    docs/data_sources.md section 1) -- this is not a format we invented.
    Real-world declarations are self-declared and inconsistently filled in;
    a row missing Patent Number or Standard is still emitted (this service's
    only rejection rule, matching the JSON fixture path, is a missing
    declaration_id) -- field-level rejection is validation's job, not
    ingestion's, for both source formats alike.
    """
    records: list[dict] = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            iprd_id = (row.get("IPRD_ID") or "").strip()
            if not iprd_id:
                continue
            records.append({
                "declaration_id": f"ETSI-{iprd_id}",
                "patent_number": (row.get("Patent Number") or "").strip(),
                "declarant_company": (row.get("COMP_LEGAL_NAME") or "").strip(),
                "declarant_company_id": (row.get("IPR_COMP_ID") or "").strip() or None,
                "standard_project": (row.get("ETPR_ACRONYM") or "").strip() or "3GPP",
                "specification_number": (row.get("Standard") or "").strip() or None,
                "licensing_terms": ISLD_LICENSING_MAP.get(
                    (row.get("LICD_REC_CONDI_FLAG") or "").strip().upper(), "Unknown"
                ),
                "declaration_date": _etsi_date(row.get("IPRD_SIGNATURE_DATE")),
                "publication_date": _etsi_date(row.get("Reflected Date")),
                "source_url": f"https://ipr.etsi.org/declaration/{iprd_id}",
                "source_file": path.name,
                "_etsi_reference": (row.get("IPRD_REFERENCE") or "").strip() or None,
            })
    return records


def load_source_records() -> list[dict]:
    """Read every JSON fixture plus every ETSI ISLD CSV export.

    FIXTURES_PATH must exist (unchanged contract). ETSI_CSV_PATH is optional
    and silently contributes zero records if the directory is absent, so a
    JSON-fixture-only deployment behaves exactly as before this source was
    added.
    """
    if not FIXTURES_PATH.exists():
        raise FileNotFoundError(f"source path {FIXTURES_PATH} does not exist")
    records: list[dict] = []
    for path in sorted(FIXTURES_PATH.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        records.extend(payload if isinstance(payload, list) else [payload])

    if ETSI_CSV_PATH.exists():
        for path in sorted(ETSI_CSV_PATH.glob("*.csv")):
            records.extend(parse_etsi_csv(path))

    return records


def batch_profile(records: list[dict]) -> dict:
    """Statistical fingerprint of one ingested batch.

    Computed here, not by the model: an LLM asked to count nulls would be both
    slower and wrong. The agent's job is to interpret these numbers against the
    baseline and say what changed, not to derive them.
    """
    tracked = ["patent_number", "declarant_company", "specification_number", "declaration_date"]
    cells = len(records) * len(tracked)
    nulls = sum(1 for r in records for field in tracked if not r.get(field))
    declarants = sorted({str(r.get("declarant_company", "")) for r in records})
    return {
        "record_volume": len(records),
        "null_rate_percentage": round((nulls / cells) * 100, 2) if cells else 0.0,
        "declarant_distribution_hash": hashlib.sha1(
            "|".join(declarants).encode("utf-8")
        ).hexdigest()[:12],
    }


def historical_baseline() -> dict | None:
    """Rolling baseline from this stage's own run history in pipeline_runs.

    Returns None until there are at least two prior successful ingest runs --
    with fewer, a "baseline" is just the current batch restated, and every
    comparison against it is noise.
    """
    if not DATABASE_URL:
        return None
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=5) as conn:
            row = conn.execute(
                """
                SELECT AVG(records_output)::float, COALESCE(STDDEV_POP(records_output), 0)::float,
                       COUNT(*)
                FROM (
                    SELECT records_output FROM pipeline_runs
                    WHERE stage = 'ingestion' AND status = 'success'
                    ORDER BY started_at DESC LIMIT 20
                ) recent
                """
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 - drift detection must never break ingestion
        print(f"[drift] baseline query failed: {exc}", flush=True)
        return None

    if not row or not row[2] or row[2] < 2:
        return None
    return {
        "mean_volume": round(row[0] or 0, 2),
        "std_dev_volume": round(row[1] or 0, 2),
        # No historical null-rate column exists in pipeline_runs, so the
        # baseline null rate is the schema's expectation (a fully populated
        # record), not a measured average. Stated here rather than implied.
        "mean_null_rate": 0.0,
    }


def ai_detect_drift(run_id: str, records: list[dict]) -> dict | None:
    """docs/ai_agent_integration.md Layer 2: post-ingestion drift verification.

    Best-effort and advisory: a drift finding is reported and audited, never a
    reason to fail or hold a batch. Skipped entirely when there is no real
    baseline to compare against.
    """
    if not ai_enabled() or not records or not agents_reachable():
        return None
    baseline = historical_baseline()
    if baseline is None:
        audit("ai_drift_skipped", run_id=run_id, reason="insufficient run history for a baseline")
        return {"skipped": "insufficient run history for a baseline"}

    profile = batch_profile(records)
    result = call_agent("/devops/data-drift", {
        "batch_id": run_id,
        "current_stats": profile,
        "baseline_stats": baseline,
        "threshold_z_score": DRIFT_Z_SCORE,
    })
    if result is None:
        return None

    audit(
        "ai_drift_checked",
        run_id=run_id,
        drift_detected=result.get("drift_detected"),
        fallback_used=result.get("fallback_used"),
        **profile,
    )
    return {
        "drift_detected": result.get("drift_detected"),
        "drift_score": result.get("drift_score"),
        "flagged_metrics": result.get("flagged_metrics"),
        "analysis_summary": result.get("analysis_summary"),
        "fallback_used": result.get("fallback_used"),
        "current_stats": profile,
        "baseline_stats": baseline,
        "advisory_only": True,
    }


@app.get("/health")
def health() -> dict:
    return {
        "status": "healthy",
        "service": "ingestion",
        "raw_path_writable": os.access(RAW_DATA_PATH, os.W_OK) if RAW_DATA_PATH.exists() else False,
        "etsi_csv_files_found": len(list(ETSI_CSV_PATH.glob("*.csv"))) if ETSI_CSV_PATH.exists() else 0,
        "s3_configured": bool(S3_BUCKET),
        "s3_bucket": S3_BUCKET or None,
        # Reported, never gated on: drift detection is an optional signal.
        "ai_enabled": ai_enabled(),
        "ai_agents_url": AI_AGENTS_URL or None,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/ingest")
def ingest(
    ai: bool | None = Query(
        default=None,
        description=(
            "Override the AI drift check for this run. Defaults to the "
            "AI_AGENTS_ENABLED environment setting; pass ai=false for a fast, "
            "purely deterministic run."
        ),
    ),
) -> dict:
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
    s3_archived = 0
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
        if upload_to_s3(run_id, declaration_id, record):
            s3_archived += 1

    counts = {"input": len(source_records), "output": len(written), "failed": len(failed)}
    persisted = record_run(run_id, "success", counts)
    # Layer 2 agent, after the batch has landed and been recorded -- so this
    # run is itself part of the history the next run compares against.
    ai_drift = None if ai is False else ai_detect_drift(run_id, source_records)
    csv_count = sum(1 for r in source_records if str(r.get("source_file", "")).endswith(".csv"))
    audit(
        "ingest_completed", run_id=run_id, **counts, db_recorded=persisted,
        s3_archived=s3_archived, etsi_csv_records=csv_count,
    )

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
        "s3_bucket": S3_BUCKET or None,
        "records_archived_to_s3": s3_archived,
        "ai_drift": ai_drift,
        "sources": {"json_fixtures": counts["input"] - csv_count, "etsi_csv": csv_count},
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
