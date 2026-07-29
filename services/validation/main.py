"""SEP Pipeline - Validation Service.

Reads raw declarations, enforces the canonical schema from docs/data_schema.md,
applies the documented field-derivation rules, flags over-declarations, and
upserts conforming records into PostgreSQL.
"""

import json
import os
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import psycopg
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, ValidationError, field_validator

RAW_DATA_PATH = Path(os.getenv("RAW_DATA_PATH", "/app/data/raw"))
PROCESSED_DATA_PATH = Path(os.getenv("PROCESSED_DATA_PATH", "/app/data/processed"))
SCHEMA_PATH = Path(os.getenv("SCHEMA_PATH", "/app/docs/data_schema.md"))
AUDIT_LOG_PATH = Path(os.getenv("AUDIT_LOG_PATH", "/app/data/logs/validation_audit.log"))
DATABASE_URL = os.getenv("DATABASE_URL", "")
PIPELINE_VERSION = os.getenv("PIPELINE_VERSION", "0.1.0")

# Derivation rule: specification series -> technology generation (docs/data_schema.md S4)
SERIES_TO_GENERATION = {45: "2G", 51: "2G", 25: "3G", 34: "3G", 36: "4G", 37: "4G", 38: "5G"}
PATENT_NUMBER_RE = re.compile(r"^(EP|US|CN|KR|JP|WO|DE|GB|FR)[0-9]{5,}[A-Z0-9]*$")

app = FastAPI(title="SEP Validation Service", version=PIPELINE_VERSION)


def audit(event: str, **fields) -> None:
    try:
        AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": "validation",
            "event": event,
            **fields,
        }
        with AUDIT_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError as exc:
        print(f"[audit] failed to write {AUDIT_LOG_PATH}: {exc}", flush=True)


class SEPRecord(BaseModel):
    """Canonical SEP record. Mirrors docs/data_schema.md and db/init.sql."""

    declaration_id: str = Field(min_length=1, max_length=50)
    patent_number: str = Field(min_length=1, max_length=50)
    patent_family_id: str | None = None
    declarant_company: str = Field(min_length=1, max_length=255)
    declarant_company_id: str | None = None
    standard_project: str = "3GPP"
    specification_number: str | None = None
    specification_series: int | None = None
    technology_generation: str | None = None
    release_version: str | None = None
    licensing_terms: str = "FRAND"
    declaration_date: date | None = None
    publication_date: date | None = None
    patent_filing_date: date | None = None
    patent_grant_date: date | None = None
    status: str = "active"
    normalization_status: str = "un-normalized"
    is_overdeclaration: bool = False
    patent_legal_status: str | None = None
    patent_title: str | None = None
    patent_abstract: str | None = None
    inventors: list[str] = Field(default_factory=list)
    cpc_codes: list[str] = Field(default_factory=list)
    family_members: list[str] = Field(default_factory=list)
    source_url: str | None = None
    source_file: str | None = None
    pipeline_version: str | None = None

    @field_validator("patent_number")
    @classmethod
    def check_patent_number(cls, value: str) -> str:
        normalized = value.replace(" ", "").upper()
        if not PATENT_NUMBER_RE.match(normalized):
            raise ValueError(
                f"'{value}' is not a recognised patent number "
                "(expected a jurisdiction prefix such as EP/US/CN followed by digits)"
            )
        return normalized

    @field_validator("licensing_terms")
    @classmethod
    def check_licensing_terms(cls, value: str) -> str:
        allowed = {"FRAND", "FRAND-RF", "Other", "Unknown"}
        if value not in allowed:
            raise ValueError(f"licensing_terms '{value}' not in {sorted(allowed)}")
        return value

    @field_validator("status")
    @classmethod
    def check_status(cls, value: str) -> str:
        allowed = {"active", "withdrawn", "superseded"}
        if value not in allowed:
            raise ValueError(f"status '{value}' not in {sorted(allowed)}")
        return value


def derive_fields(record: SEPRecord) -> SEPRecord:
    """Apply the derivation rules documented in docs/data_schema.md section 4."""
    if record.specification_number:
        match = re.search(r"(\d{2})\.", record.specification_number)
        if match:
            series = int(match.group(1))
            record.specification_series = series
            record.technology_generation = SERIES_TO_GENERATION.get(series)
    record.pipeline_version = PIPELINE_VERSION
    return record


def flag_overdeclarations(records: list[SEPRecord]) -> int:
    """A patent declared against specs in more than one series is an over-declaration."""
    series_by_patent: dict[str, set[int]] = defaultdict(set)
    for record in records:
        if record.specification_series is not None:
            series_by_patent[record.patent_number].add(record.specification_series)

    flagged = 0
    for record in records:
        if len(series_by_patent.get(record.patent_number, set())) > 1:
            record.is_overdeclaration = True
            flagged += 1
    return flagged


def upsert_records(records: list[SEPRecord]) -> tuple[int, str | None]:
    """Upsert validated records into sep_records. Returns (count, error)."""
    if not DATABASE_URL:
        return 0, "DATABASE_URL not configured"
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                for record in records:
                    cur.execute(
                        """
                        INSERT INTO sep_records (
                            declaration_id, patent_number, patent_family_id,
                            declarant_company, declarant_company_id,
                            standard_project, specification_number, specification_series,
                            technology_generation, release_version, licensing_terms,
                            declaration_date, publication_date, patent_filing_date,
                            patent_grant_date, status, normalization_status,
                            is_overdeclaration, patent_legal_status, patent_title,
                            patent_abstract, inventors, cpc_codes, family_members,
                            source_url, source_file, pipeline_version
                        ) VALUES (
                            %(declaration_id)s, %(patent_number)s, %(patent_family_id)s,
                            %(declarant_company)s, %(declarant_company_id)s,
                            %(standard_project)s, %(specification_number)s, %(specification_series)s,
                            %(technology_generation)s, %(release_version)s, %(licensing_terms)s,
                            %(declaration_date)s, %(publication_date)s, %(patent_filing_date)s,
                            %(patent_grant_date)s, %(status)s, %(normalization_status)s,
                            %(is_overdeclaration)s, %(patent_legal_status)s, %(patent_title)s,
                            %(patent_abstract)s, %(inventors)s, %(cpc_codes)s, %(family_members)s,
                            %(source_url)s, %(source_file)s, %(pipeline_version)s
                        )
                        ON CONFLICT (declaration_id) DO UPDATE SET
                            patent_number = EXCLUDED.patent_number,
                            is_overdeclaration = EXCLUDED.is_overdeclaration,
                            normalization_status = EXCLUDED.normalization_status,
                            specification_series = EXCLUDED.specification_series,
                            technology_generation = EXCLUDED.technology_generation,
                            pipeline_version = EXCLUDED.pipeline_version
                        """,
                        record.model_dump(),
                    )
        return len(records), None
    except Exception as exc:  # noqa: BLE001 - DB failure must not lose validated files
        print(f"[sep_records] upsert failed: {exc}", flush=True)
        audit("db_upsert_failed", error=str(exc))
        return 0, str(exc)


def record_run(run_id: str, counts: dict, error: str | None = None) -> None:
    if not DATABASE_URL:
        return
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=5) as conn:
            conn.execute(
                """
                INSERT INTO pipeline_runs
                    (run_id, status, stage, records_input, records_output,
                     records_failed, completed_at, error_message, dvc_version)
                VALUES (%s, %s, 'validation', %s, %s, %s, NOW(), %s, %s)
                ON CONFLICT (run_id) DO NOTHING
                """,
                (
                    run_id,
                    "failed" if error else "success",
                    counts.get("input", 0),
                    counts.get("output", 0),
                    counts.get("failed", 0),
                    error,
                    PIPELINE_VERSION,
                ),
            )
    except Exception as exc:  # noqa: BLE001
        print(f"[pipeline_runs] write failed: {exc}", flush=True)


@app.get("/health")
def health() -> dict:
    return {
        "status": "healthy",
        "service": "validation",
        "schema_readable": SCHEMA_PATH.exists() and os.access(SCHEMA_PATH, os.R_OK),
        "schema_path": str(SCHEMA_PATH),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/validate")
def validate() -> dict:
    """Validate every raw record, derive fields, flag over-declarations, persist."""
    run_id = f"validate-{uuid.uuid4().hex[:12]}"
    if not RAW_DATA_PATH.exists():
        raise HTTPException(status_code=400, detail=f"raw zone {RAW_DATA_PATH} does not exist")

    PROCESSED_DATA_PATH.mkdir(parents=True, exist_ok=True)
    raw_files = sorted(RAW_DATA_PATH.glob("*.json"))
    if not raw_files:
        raise HTTPException(status_code=400, detail="raw zone is empty - run ingestion first")

    valid: list[SEPRecord] = []
    rejected: list[dict[str, Any]] = []

    for path in raw_files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            rejected.append({"file": path.name, "errors": [f"malformed JSON: {exc}"]})
            continue

        payload = {k: v for k, v in payload.items() if not k.startswith("_")}
        try:
            valid.append(derive_fields(SEPRecord(**payload)))
        except ValidationError as exc:
            errors = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()]
            rejected.append({
                "file": path.name,
                "declaration_id": payload.get("declaration_id"),
                "errors": errors,
            })
            audit("record_rejected", file=path.name, errors=errors)

    flagged = flag_overdeclarations(valid)

    for record in valid:
        target = PROCESSED_DATA_PATH / f"{record.declaration_id}.json"
        target.write_text(record.model_dump_json(indent=2), encoding="utf-8")

    upserted, db_error = upsert_records(valid)
    counts = {"input": len(raw_files), "output": len(valid), "failed": len(rejected)}
    record_run(run_id, counts, db_error)
    audit("validation_completed", run_id=run_id, **counts, overdeclarations=flagged)

    return {
        "run_id": run_id,
        "status": "success",
        "records_read": counts["input"],
        "records_valid": counts["output"],
        "records_rejected": counts["failed"],
        "overdeclarations_flagged": flagged,
        "postgres_upserted": upserted,
        "postgres_error": db_error,
        "processed_path": str(PROCESSED_DATA_PATH),
        "rejected": rejected,
        "validated_ids": [r.declaration_id for r in valid],
    }


@app.get("/status")
def status() -> dict:
    raw_count = len(list(RAW_DATA_PATH.glob("*.json"))) if RAW_DATA_PATH.exists() else 0
    processed_count = (
        len(list(PROCESSED_DATA_PATH.glob("*.json"))) if PROCESSED_DATA_PATH.exists() else 0
    )
    db_count: int | str
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=5) as conn:
            row = conn.execute("SELECT COUNT(*) FROM sep_records").fetchone()
            db_count = row[0] if row else 0
    except Exception as exc:  # noqa: BLE001
        db_count = f"unavailable: {exc}"
    return {"raw_records": raw_count, "processed_records": processed_count, "postgres_records": db_count}


if __name__ == "__main__":
    PROCESSED_DATA_PATH.mkdir(parents=True, exist_ok=True)
    print(f"[SEP Validation] raw={RAW_DATA_PATH} processed={PROCESSED_DATA_PATH}", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8002")))
