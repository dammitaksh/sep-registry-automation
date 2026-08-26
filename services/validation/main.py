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
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, ValidationError, field_validator

from ai_agents import AI_AGENTS_URL, agents_reachable, ai_enabled, call_agent

RAW_DATA_PATH = Path(os.getenv("RAW_DATA_PATH", "/app/data/raw"))
PROCESSED_DATA_PATH = Path(os.getenv("PROCESSED_DATA_PATH", "/app/data/processed"))
SCHEMA_PATH = Path(os.getenv("SCHEMA_PATH", "/app/docs/data_schema.md"))
AUDIT_LOG_PATH = Path(os.getenv("AUDIT_LOG_PATH", "/app/data/logs/validation_audit.log"))
DATABASE_URL = os.getenv("DATABASE_URL", "")
PIPELINE_VERSION = os.getenv("PIPELINE_VERSION", "0.1.0")

# AI enrichment bounds (docs/ai_agent_integration.md Layer 1). CPU inference is
# 30-150s per generation call, so both the number of records enriched and the
# near-duplicate comparison set are capped -- an unbounded pass over a real ETSI
# export would turn POST /validate into an hour-long request.
AI_ENRICHMENT_MAX_RECORDS = int(os.getenv("AI_ENRICHMENT_MAX_RECORDS", "25"))
AI_DEDUP_MAX_CANDIDATES = int(os.getenv("AI_DEDUP_MAX_CANDIDATES", "10"))
AI_DEDUP_THRESHOLD = float(os.getenv("AI_DEDUP_THRESHOLD", "0.90"))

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


def deduplicate(records: list[SEPRecord]) -> tuple[list[SEPRecord], list[dict[str, Any]]]:
    """FR-08: collapse records sharing the composite key (patent_number, specification_number).

    The database enforces this pair as UNIQUE, so without this pass a genuine
    duplicate raises a constraint violation and takes the whole batch with it.
    First occurrence wins; the rest are reported as skipped.
    """
    seen: dict[tuple[str, str | None], str] = {}
    unique: list[SEPRecord] = []
    skipped: list[dict[str, Any]] = []

    for record in records:
        key = (record.patent_number, record.specification_number)
        if key in seen:
            skipped.append({
                "declaration_id": record.declaration_id,
                "duplicate_of": seen[key],
                "patent_number": record.patent_number,
                "specification_number": record.specification_number,
            })
            audit("record_deduplicated", declaration_id=record.declaration_id, duplicate_of=seen[key])
            continue
        seen[key] = record.declaration_id
        unique.append(record)

    return unique, skipped


def ai_enrich(records: list[SEPRecord]) -> dict[str, Any]:
    """D7: fill schema gaps with the AI enrichment agents.

    Note this is *not* FR-13/FR-14. Those ask for enrichment from EPO OPS and
    USPTO PatentsView -- external registries this pipeline still does not call.
    These agents infer from the declaration text in front of them; they cannot
    look anything up. Rule 4 below is where that distinction bites.

    Implements docs/ai_agent_integration.md Layer 1, with four deliberate
    constraints that document did not originally state:

    1. **Gap-filling only.** An agent is called for a record only where the
       deterministic derivation in derive_fields() left a field empty. A value
       the rules already produced is never overwritten by a model -- the rules
       are auditable and reproducible, the model is neither.
    2. **Advisory findings stay advisory.** The over-declaration and
       near-duplicate agents report into the run summary and the audit log;
       they never set is_overdeclaration or drop a record. Those two effects
       stay owned by flag_overdeclarations() and deduplicate(), which a human
       can re-derive by hand from the data.
    3. **Bounded work.** At most AI_ENRICHMENT_MAX_RECORDS records are enriched
       per run. CPU inference is 30-150s per generation call, so an unbounded
       pass over a real ETSI export would turn /validate into an hour-long
       request.
    4. **Only fields the text can support.** Being empty is not sufficient
       grounds to let a model fill a field -- see the patent_family_id comment
       in the metadata-tagging block below for the case that made this rule
       explicit.

    Returns a summary dict; never raises.
    """
    summary: dict[str, Any] = {
        "enabled": ai_enabled(),
        "reachable": False,
        "records_enriched": 0,
        "fields_filled": 0,
        "agent_calls": 0,
        "fallback_responses": 0,
        "overdeclaration_suspected": [],
        "near_duplicates": [],
    }
    if not summary["enabled"]:
        return summary

    summary["reachable"] = agents_reachable()
    if not summary["reachable"]:
        audit("ai_enrichment_skipped", reason="ai-agents unreachable", url=AI_AGENTS_URL)
        return summary

    def track(result: dict | None) -> dict | None:
        summary["agent_calls"] += 1
        if result is None:
            return None
        if result.get("fallback_used") is True:
            summary["fallback_responses"] += 1
        return result

    for record in records[:AI_ENRICHMENT_MAX_RECORDS]:
        filled: list[str] = []

        # Classification: only when the series -> generation rule found nothing.
        if record.technology_generation is None:
            result = track(call_agent("/enrichment/classification", {
                "declaration_id": record.declaration_id,
                "patent_title": record.patent_title,
                "patent_abstract": record.patent_abstract,
                "specification_number": record.specification_number,
            }))
            if result and not result.get("fallback_used"):
                generation = result.get("technology_generation")
                if generation and generation != "Unknown":
                    record.technology_generation = generation
                    filled.append("technology_generation")

        # Metadata tagging: only when the declaration carries no release version.
        text = " ".join(filter(None, [record.patent_title, record.patent_abstract]))
        if record.release_version is None and text:
            result = track(call_agent("/enrichment/metadata-tagging", {
                "declaration_id": record.declaration_id,
                "raw_text": text,
            }))
            if result and not result.get("fallback_used"):
                if result.get("release_version"):
                    record.release_version = result["release_version"]
                    filled.append("release_version")
                # patent_family_id is deliberately NOT filled from this agent,
                # even though the agent returns one. It is an EPO INPADOC family
                # id (docs/data_schema.md) -- a foreign key into a database the
                # model has never seen, not a property of the declaration text.
                # Observed live: asked for one, qwen2.5:3b answered "TS 38.321",
                # the specification number. Writing that would silently corrupt
                # the registry's linkage to external patent databases, and a
                # wrong-but-plausible identifier is worse than a null one.
                # Filling it needs FR-13 (a real EPO OPS lookup), not an LLM.

        # Over-declaration: advisory second opinion, never a write.
        if record.patent_abstract and record.specification_number:
            result = track(call_agent("/enrichment/over-declaration", {
                "declaration_id": record.declaration_id,
                "patent_number": record.patent_number,
                "specification_number": record.specification_number,
                "claim_text": record.patent_abstract,
            }))
            if result and not result.get("fallback_used") and result.get("is_overdeclaration_suspected"):
                summary["overdeclaration_suspected"].append({
                    "declaration_id": record.declaration_id,
                    "confidence_score": result.get("confidence_score"),
                    "reasoning": result.get("reasoning"),
                    "already_flagged_by_rules": record.is_overdeclaration,
                })
                audit(
                    "ai_overdeclaration_suspected",
                    declaration_id=record.declaration_id,
                    confidence_score=result.get("confidence_score"),
                    already_flagged_by_rules=record.is_overdeclaration,
                )

        if filled:
            summary["records_enriched"] += 1
            summary["fields_filled"] += len(filled)
            record.normalization_status = "ai-enriched"
            audit("ai_fields_filled", declaration_id=record.declaration_id, fields=filled)

    summary["near_duplicates"] = ai_near_duplicates(records, track)
    audit(
        "ai_enrichment_completed",
        records_enriched=summary["records_enriched"],
        fields_filled=summary["fields_filled"],
        agent_calls=summary["agent_calls"],
        fallback_responses=summary["fallback_responses"],
    )
    return summary


def ai_near_duplicates(records: list[SEPRecord], track) -> list[dict[str, Any]]:
    """Semantic near-duplicate detection over records the exact pass kept.

    deduplicate() only collapses records sharing (patent_number,
    specification_number) exactly. Two declarations describing the same
    invention under different patent numbers survive it -- that is the gap this
    agent covers, and why its findings are advisory: merging them is a human
    call (FR-08 leaves ambiguous duplicates for review rather than dropping
    them silently).

    Only the first AI_DEDUP_MAX_CANDIDATES records are compared, in a single
    embedding call, because this is O(n) embeddings and the shortlist is what
    a reviewer can realistically read.
    """
    shortlist = records[:AI_DEDUP_MAX_CANDIDATES]
    if len(shortlist) < 2:
        return []

    def as_payload(record: SEPRecord) -> dict[str, Any]:
        return {
            "declaration_id": record.declaration_id,
            "patent_number": record.patent_number,
            "patent_title": record.patent_title,
            "patent_abstract": record.patent_abstract,
        }

    known_ids = {record.declaration_id for record in shortlist}
    findings: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for record in shortlist:
        others = [other for other in shortlist if other.declaration_id != record.declaration_id]
        result = track(call_agent("/enrichment/deduplication", {
            "targetRecord": as_payload(record),
            "candidateRecords": [as_payload(other) for other in others],
            "threshold": AI_DEDUP_THRESHOLD,
        }))
        if not result or result.get("fallback_used"):
            continue
        for match in result.get("matches", []):
            candidate_id = match.get("candidate_id", "")
            # An id the shortlist never contained -- or the record itself --
            # is a model artefact, not a finding. Same rule the search agents
            # apply to re-ranked ids.
            if candidate_id not in known_ids or candidate_id == record.declaration_id:
                continue
            # A near-duplicate pair is symmetric; a reviewer should see it once.
            pair = tuple(sorted([record.declaration_id, candidate_id]))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            findings.append({
                "declaration_id": record.declaration_id,
                "near_duplicate_of": candidate_id,
                "similarity_score": match.get("similarity_score"),
                "requires_human_review": True,
            })
            audit(
                "ai_near_duplicate_detected",
                declaration_id=record.declaration_id,
                near_duplicate_of=candidate_id,
                similarity_score=match.get("similarity_score"),
            )
    return findings


def upsert_records(records: list[SEPRecord]) -> tuple[int, list[dict[str, Any]], str | None]:
    """Upsert validated records into sep_records.

    Each row runs inside its own savepoint so that a row rejected by a database
    constraint is reported and skipped rather than rolling back the whole batch
    (NFR-13). Returns (upserted, conflicts, fatal_error).
    """
    if not DATABASE_URL:
        return 0, [], "DATABASE_URL not configured"

    upserted = 0
    conflicts: list[dict[str, Any]] = []
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                for record in records:
                    try:
                        with conn.transaction():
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
                        upserted += 1
                    except psycopg.errors.UniqueViolation as exc:
                        # Composite key already held by a different declaration_id,
                        # typically from an earlier run. Report, do not abort.
                        conflicts.append({
                            "declaration_id": record.declaration_id,
                            "patent_number": record.patent_number,
                            "specification_number": record.specification_number,
                            "constraint": getattr(exc.diag, "constraint_name", None),
                        })
                        audit(
                            "db_composite_conflict",
                            declaration_id=record.declaration_id,
                            constraint=getattr(exc.diag, "constraint_name", None),
                        )
        return upserted, conflicts, None
    except Exception as exc:  # noqa: BLE001 - DB failure must not lose validated files
        print(f"[sep_records] upsert failed: {exc}", flush=True)
        audit("db_upsert_failed", error=str(exc))
        return upserted, conflicts, str(exc)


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
        # Reported, never gated on: the AI layer being down is not this
        # service being unhealthy.
        "ai_enrichment_enabled": ai_enabled(),
        "ai_agents_url": AI_AGENTS_URL or None,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/validate")
def validate(
    ai: bool | None = Query(
        default=None,
        description=(
            "Override AI enrichment for this run. Defaults to the AI_AGENTS_ENABLED "
            "environment setting; pass ai=false for a fast, purely deterministic run."
        ),
    ),
) -> dict:
    """Validate every raw record, derive fields, flag over-declarations, persist.

    AI enrichment (docs/ai_agent_integration.md Layer 1) runs between derivation
    and persistence, so enriched fields land in both the processed zone and
    Postgres. It is best-effort throughout: if the agent layer is disabled,
    unreachable, or slow, this endpoint behaves exactly as it did before the AI
    layer existed and says so in `ai_enrichment` in the response.
    """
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

    # FR-08: collapse composite-key duplicates before anything is persisted.
    valid, skipped = deduplicate(valid)
    flagged = flag_overdeclarations(valid)

    # Layer 1 agents run after the deterministic rules, on the records that
    # survived them, and before anything is written -- so a filled field is
    # persisted, and a gap the rules could fill is never handed to a model.
    if ai is False:
        ai_summary = {"enabled": False, "reachable": False, "skipped_by_request": True}
    else:
        ai_summary = ai_enrich(valid)

    for record in valid:
        target = PROCESSED_DATA_PATH / f"{record.declaration_id}.json"
        target.write_text(record.model_dump_json(indent=2), encoding="utf-8")

    upserted, conflicts, db_error = upsert_records(valid)
    counts = {"input": len(raw_files), "output": len(valid), "failed": len(rejected)}
    record_run(run_id, counts, db_error)
    audit(
        "validation_completed",
        run_id=run_id,
        **counts,
        skipped=len(skipped),
        overdeclarations=flagged,
    )

    return {
        "run_id": run_id,
        "status": "success",
        # FR-09: pass / fail / skip summary for the run
        "records_read": counts["input"],
        "records_valid": counts["output"],
        "records_rejected": counts["failed"],
        "records_skipped_as_duplicate": len(skipped),
        "overdeclarations_flagged": flagged,
        "postgres_upserted": upserted,
        "postgres_conflicts": conflicts,
        "postgres_error": db_error,
        "ai_enrichment": ai_summary,
        "processed_path": str(PROCESSED_DATA_PATH),
        "rejected": rejected,
        "duplicates": skipped,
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
