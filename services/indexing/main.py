"""SEP Pipeline - Indexing Service.

Pushes validated records from the processed zone into Manticore Search and
exposes full-text query endpoints over the resulting index.
"""

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import requests
import uvicorn
from fastapi import FastAPI, HTTPException

PROCESSED_DATA_PATH = Path(os.getenv("PROCESSED_DATA_PATH", "/app/data/processed"))
AUDIT_LOG_PATH = Path(os.getenv("AUDIT_LOG_PATH", "/app/data/logs/indexing_audit.log"))
MANTICORE_URL = os.getenv("MANTICORE_URL", "http://manticoresearch:9308").rstrip("/")
DATABASE_URL = os.getenv("DATABASE_URL", "")
INDEX_NAME = os.getenv("INDEX_NAME", "sep_records")
PIPELINE_VERSION = os.getenv("PIPELINE_VERSION", "0.1.0")

app = FastAPI(title="SEP Indexing Service", version=PIPELINE_VERSION)


def audit(event: str, **fields) -> None:
    try:
        AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": "indexing",
            "event": event,
            **fields,
        }
        with AUDIT_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError as exc:
        print(f"[audit] failed to write {AUDIT_LOG_PATH}: {exc}", flush=True)


def manticore_sql(sql: str, timeout: int = 10) -> requests.Response:
    """Execute raw SQL against the Manticore HTTP interface."""
    return requests.post(
        f"{MANTICORE_URL}/sql?mode=raw",
        data=sql.encode("utf-8"),
        headers={"Content-Type": "text/plain"},
        timeout=timeout,
    )


def doc_id(declaration_id: str) -> int:
    """Stable positive 48-bit document id derived from the declaration id."""
    return int(hashlib.sha1(declaration_id.encode("utf-8")).hexdigest()[:12], 16)


def ensure_index() -> None:
    """Create the real-time index if it does not already exist."""
    sql = f"""
    CREATE TABLE IF NOT EXISTS {INDEX_NAME} (
        declaration_id string,
        patent_number string,
        patent_family_id string,
        declarant_company text,
        standard_project string,
        specification_number string,
        specification_series int,
        technology_generation string,
        release_version string,
        licensing_terms string,
        status string,
        normalization_status string,
        is_overdeclaration int,
        patent_legal_status string,
        patent_title text,
        patent_abstract text,
        inventors text,
        cpc_codes string,
        source_url string
    )
    """
    response = manticore_sql(sql)
    if response.status_code >= 400:
        raise RuntimeError(f"index creation failed: HTTP {response.status_code} {response.text}")


def to_document(record: dict) -> dict:
    """Flatten a validated record into the Manticore document shape."""
    return {
        "declaration_id": record.get("declaration_id") or "",
        "patent_number": record.get("patent_number") or "",
        "patent_family_id": record.get("patent_family_id") or "",
        "declarant_company": record.get("declarant_company") or "",
        "standard_project": record.get("standard_project") or "",
        "specification_number": record.get("specification_number") or "",
        "specification_series": record.get("specification_series") or 0,
        "technology_generation": record.get("technology_generation") or "",
        "release_version": record.get("release_version") or "",
        "licensing_terms": record.get("licensing_terms") or "",
        "status": record.get("status") or "",
        "normalization_status": record.get("normalization_status") or "",
        "is_overdeclaration": 1 if record.get("is_overdeclaration") else 0,
        "patent_legal_status": record.get("patent_legal_status") or "",
        "patent_title": record.get("patent_title") or "",
        "patent_abstract": record.get("patent_abstract") or "",
        "inventors": ", ".join(record.get("inventors") or []),
        "cpc_codes": ", ".join(record.get("cpc_codes") or []),
        "source_url": record.get("source_url") or "",
    }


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
                VALUES (%s, %s, 'indexing', %s, %s, %s, NOW(), %s, %s)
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
    """Healthy when the process is up; reports Manticore reachability separately."""
    try:
        response = manticore_sql("SHOW TABLES", timeout=3)
        manticore_state = "reachable" if response.status_code < 400 else f"http {response.status_code}"
    except requests.RequestException as exc:
        manticore_state = f"unreachable: {exc.__class__.__name__}"
    return {
        "status": "healthy",
        "service": "indexing",
        "manticore": manticore_state,
        "manticore_url": MANTICORE_URL,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/index")
def index_records() -> dict:
    """Index every validated record from the processed zone into Manticore."""
    run_id = f"index-{uuid.uuid4().hex[:12]}"
    if not PROCESSED_DATA_PATH.exists():
        raise HTTPException(status_code=400, detail=f"{PROCESSED_DATA_PATH} does not exist")

    files = sorted(PROCESSED_DATA_PATH.glob("*.json"))
    if not files:
        raise HTTPException(status_code=400, detail="processed zone is empty - run validation first")

    try:
        ensure_index()
    except (RuntimeError, requests.RequestException) as exc:
        record_run(run_id, {"input": len(files)}, str(exc))
        audit("index_failed", run_id=run_id, error=str(exc))
        raise HTTPException(status_code=503, detail=f"Manticore unavailable: {exc}") from exc

    indexed, failed = [], []
    for path in files:
        record = json.loads(path.read_text(encoding="utf-8"))
        declaration_id = record.get("declaration_id", path.stem)
        payload = {
            "index": INDEX_NAME,
            "id": doc_id(declaration_id),
            "doc": to_document(record),
        }
        try:
            response = requests.post(f"{MANTICORE_URL}/replace", json=payload, timeout=10)
            if response.status_code >= 400:
                failed.append({"declaration_id": declaration_id, "error": response.text})
            else:
                indexed.append(declaration_id)
        except requests.RequestException as exc:
            failed.append({"declaration_id": declaration_id, "error": str(exc)})

    # Force a flush so the documents are immediately searchable.
    manticore_sql(f"FLUSH RAMCHUNK {INDEX_NAME}")

    counts = {"input": len(files), "output": len(indexed), "failed": len(failed)}
    record_run(run_id, counts)
    audit("index_completed", run_id=run_id, **counts)

    return {
        "run_id": run_id,
        "status": "success",
        "records_read": counts["input"],
        "records_indexed": counts["output"],
        "records_failed": counts["failed"],
        "index": INDEX_NAME,
        "indexed_ids": indexed,
        "failures": failed,
    }


@app.get("/search")
def search(q: str, limit: int = 10) -> dict:
    """Full-text search against the Manticore index."""
    escaped = q.replace("\\", "\\\\").replace("'", "\\'")
    sql = (
        f"SELECT id, declaration_id, patent_number, declarant_company, "
        f"specification_number, technology_generation, patent_title, weight() AS score "
        f"FROM {INDEX_NAME} WHERE MATCH('{escaped}') "
        f"ORDER BY weight() DESC LIMIT {int(limit)}"
    )
    try:
        response = manticore_sql(sql)
    except requests.RequestException as exc:
        raise HTTPException(status_code=503, detail=f"Manticore unreachable: {exc}") from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=response.text)
    return {"query": q, "sql": sql, "result": response.json()}


@app.get("/candidates")
def candidates(q: str, top_k: int = 5) -> dict:
    """Return search hits shaped for the semantic-search agent's input schema."""
    hits = search(q, limit=top_k)["result"]
    rows: list[dict] = []
    payload = hits[0] if isinstance(hits, list) and hits else hits
    for row in (payload or {}).get("data", []):
        rows.append({
            "id": row.get("declaration_id", ""),
            "patent_number": row.get("patent_number", ""),
            "title": row.get("patent_title", ""),
            "abstract": row.get("patent_abstract", "") or row.get("patent_title", ""),
            "score": row.get("score", 0),
        })
    return {"query": q, "candidate_records": rows, "top_k": top_k}


@app.get("/stats")
def stats() -> dict:
    try:
        response = manticore_sql(f"SELECT COUNT(*) AS total FROM {INDEX_NAME}")
        return {"index": INDEX_NAME, "result": response.json()}
    except requests.RequestException as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


if __name__ == "__main__":
    print(f"[SEP Indexing] processed={PROCESSED_DATA_PATH} manticore={MANTICORE_URL}", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8003")))
