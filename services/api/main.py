"""SEP Pipeline - Public Query API.

Read-only REST API over the registry (FR-21, FR-22, FR-23). Reads directly
from PostgreSQL (sep_records) and Manticore Search -- it does not go through
ingestion/validation/indexing's own control-plane endpoints, and it never
writes to sep_records (NFR-08: read-only public API for search).

NFR-07: every data-returning route requires a valid X-API-Key header
(require_api_key). GET /health is deliberately exempt -- Docker's healthcheck
and monitoring shouldn't need a credential to check liveness, same principle
as every other service in this repo having an open /health.
"""

import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg
import psycopg.rows
import requests
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.security import APIKeyHeader

from ai_agents import AI_AGENTS_URL, agents_reachable, ai_enabled, call_agent

DATABASE_URL = os.getenv("DATABASE_URL", "")
MANTICORE_URL = os.getenv("MANTICORE_URL", "http://manticoresearch:9308").rstrip("/")
INDEX_NAME = os.getenv("INDEX_NAME", "sep_records")
PIPELINE_VERSION = os.getenv("PIPELINE_VERSION", "0.1.0")
MAX_PAGE_SIZE = int(os.getenv("MAX_PAGE_SIZE", "100"))
API_KEY = os.getenv("API_KEY", "")

app = FastAPI(title="SEP Registry API", version=PIPELINE_VERSION)

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(provided: str | None = Depends(_api_key_header)) -> None:
    """NFR-07 auth gate. Fails closed: an unconfigured API_KEY rejects every
    request (503) rather than silently allowing unauthenticated access --
    this is a second layer on top of docker-compose.yml's own required
    (no-fallback) API_KEY, not a substitute for it. A present-but-wrong key
    is 401, not 503 -- those are different failure modes and callers need to
    be able to tell "you're not configured right" from "the server is broken."
    Uses secrets.compare_digest() instead of == to avoid a timing side-channel.
    """
    if not API_KEY:
        raise HTTPException(status_code=503, detail="API_KEY not configured")
    if not provided or not secrets.compare_digest(provided, API_KEY):
        raise HTTPException(status_code=401, detail="missing or invalid X-API-Key header")

# FR-16: filterable fields, mapped to the sep_records column each targets.
# Company uses partial match (declared names are long and inconsistently
# formatted); the rest are exact match against short enum-like columns.
FILTERABLE_FIELDS: dict[str, tuple[str, str]] = {
    "company": ("declarant_company", "ilike"),
    "standard": ("standard_project", "eq"),
    "release": ("release_version", "eq"),
    "technology": ("technology_generation", "eq"),
    "status": ("status", "eq"),
}

# FR-17 / FR-23: sort whitelist. A column name can't be parameterized like a
# value can, so only these exact, hardcoded SQL expressions are ever allowed
# onto the query -- the raw query-string value is never interpolated.
SORT_COLUMNS: dict[str, str] = {
    "declaration_date": "declaration_date",
    "family_size": "COALESCE(array_length(family_members, 1), 0)",
    "patent_number": "patent_number",
    "declarant_company": "declarant_company",
}
DEFAULT_SORT = "declaration_date"


def build_records_query(
    filters: dict[str, str | None],
    limit: int,
    offset: int,
    sort_by: str,
    sort_dir: str,
) -> tuple[str, dict[str, Any]]:
    """Build the parameterized SELECT for GET /records.

    Pure function -- no I/O -- so it's unit-testable without a database
    connection. `filters` may contain unknown keys or None/empty values;
    both are silently dropped rather than erroring, so callers can pass
    straight through from FastAPI query params.
    """
    where_clauses: list[str] = []
    params: dict[str, Any] = {}
    for i, (field, value) in enumerate(filters.items()):
        if field not in FILTERABLE_FIELDS or not value:
            continue
        column, mode = FILTERABLE_FIELDS[field]
        key = f"f{i}"
        if mode == "ilike":
            where_clauses.append(f"{column} ILIKE %({key})s")
            params[key] = f"%{value}%"
        else:
            where_clauses.append(f"{column} = %({key})s")
            params[key] = value

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    sort_column = SORT_COLUMNS.get(sort_by, SORT_COLUMNS[DEFAULT_SORT])
    sort_dir_sql = "DESC" if sort_dir.lower() == "desc" else "ASC"

    params["limit"] = limit
    params["offset"] = offset

    sql = (
        f"SELECT *, COUNT(*) OVER() AS total_count FROM sep_records "
        f"{where_sql} "
        f"ORDER BY {sort_column} {sort_dir_sql} NULLS LAST "
        f"LIMIT %(limit)s OFFSET %(offset)s"
    )
    return sql, params


def get_db_connection() -> psycopg.Connection:
    if not DATABASE_URL:
        raise HTTPException(status_code=503, detail="DATABASE_URL not configured")
    try:
        return psycopg.connect(DATABASE_URL, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - surfaced as a clean 503, not a 500
        raise HTTPException(status_code=503, detail=f"database unreachable: {exc}") from exc


def manticore_sql(sql: str, timeout: int = 10) -> requests.Response:
    return requests.post(
        f"{MANTICORE_URL}/sql?mode=raw",
        data=sql.encode("utf-8"),
        headers={"Content-Type": "text/plain"},
        timeout=timeout,
    )


@app.get("/health")
def health() -> dict:
    """Always 200 -- reachability of the two backends is reported inside the
    payload rather than gating liveness, matching `indexing`'s /health. A
    query service depends on both, but going 'unhealthy' (and getting
    restarted by Docker) every time Postgres or Manticore hiccups would make
    the outage worse, not better.
    """
    if not DATABASE_URL:
        db_state = "not configured"
    else:
        try:
            with psycopg.connect(DATABASE_URL, connect_timeout=3) as conn:
                conn.execute("SELECT 1")
            db_state = "reachable"
        except Exception as exc:  # noqa: BLE001
            db_state = f"unreachable: {exc.__class__.__name__}"

    try:
        response = manticore_sql("SHOW TABLES", timeout=3)
        manticore_state = "reachable" if response.status_code < 400 else f"http {response.status_code}"
    except requests.RequestException as exc:
        manticore_state = f"unreachable: {exc.__class__.__name__}"

    return {
        "status": "healthy",
        "service": "api",
        "database": db_state,
        "manticore": manticore_state,
        "manticore_url": MANTICORE_URL,
        "api_key_configured": bool(API_KEY),
        # Reported, never gated on -- /search/semantic degrades to plain
        # Manticore ordering when the agent layer is absent.
        "ai_enabled": ai_enabled(),
        "ai_agents_url": AI_AGENTS_URL or None,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/records", dependencies=[Depends(require_api_key)])
def list_records(
    company: str | None = None,
    standard: str | None = None,
    release: str | None = None,
    technology: str | None = None,
    status: str | None = None,
    limit: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0),
    sort_by: str = Query(DEFAULT_SORT),
    sort_dir: str = Query("desc", pattern="^(asc|desc)$"),
) -> dict:
    """FR-16 / FR-23: filter, paginate, and sort the registry."""
    filters = {
        "company": company,
        "standard": standard,
        "release": release,
        "technology": technology,
        "status": status,
    }
    sql, params = build_records_query(filters, limit, offset, sort_by, sort_dir)

    try:
        with get_db_connection() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(sql, params)
                rows = cur.fetchall()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"query failed: {exc}") from exc

    total = rows[0]["total_count"] if rows else 0
    for row in rows:
        row.pop("total_count", None)

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "sort_by": sort_by if sort_by in SORT_COLUMNS else DEFAULT_SORT,
        "sort_dir": sort_dir,
        "filters_applied": {k: v for k, v in filters.items() if v},
        "results": rows,
    }


@app.get("/records/{declaration_id}", dependencies=[Depends(require_api_key)])
def get_record(declaration_id: str) -> dict:
    """FR-21: single-record lookup."""
    try:
        with get_db_connection() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("SELECT * FROM sep_records WHERE declaration_id = %s", (declaration_id,))
                row = cur.fetchone()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"query failed: {exc}") from exc

    if not row:
        raise HTTPException(status_code=404, detail=f"{declaration_id} not found")
    return row


@app.get("/search", dependencies=[Depends(require_api_key)])
def search(
    q: str,
    limit: int = Query(10, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(0, ge=0),
) -> dict:
    """FR-22: full-text search over the registry, backed by Manticore."""
    escaped = q.replace("\\", "\\\\").replace("'", "\\'")
    sql = (
        f"SELECT id, declaration_id, patent_number, declarant_company, "
        f"specification_number, technology_generation, patent_title, weight() AS score "
        f"FROM {INDEX_NAME} WHERE MATCH('{escaped}') "
        f"ORDER BY weight() DESC LIMIT {int(offset)}, {int(limit)}"
    )
    try:
        response = manticore_sql(sql)
    except requests.RequestException as exc:
        raise HTTPException(status_code=503, detail=f"Manticore unreachable: {exc}") from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=response.text)

    payload = response.json()
    hits = payload[0] if isinstance(payload, list) and payload else payload
    rows = (hits or {}).get("data", [])

    return {"query": q, "limit": limit, "offset": offset, "count": len(rows), "results": rows}


def _record_details(declaration_ids: list[str]) -> dict[str, dict]:
    """Pull the ranking signals Manticore's index does not carry.

    smart-ranking needs declaration_date and an essentiality signal, neither of
    which is in the search index -- they live in Postgres. One query for the
    whole shortlist, not one per hit.
    """
    if not declaration_ids or not DATABASE_URL:
        return {}
    try:
        with get_db_connection() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """
                    SELECT declaration_id, declaration_date, licensing_terms,
                           is_overdeclaration, patent_abstract
                    FROM sep_records WHERE declaration_id = ANY(%s)
                    """,
                    (declaration_ids,),
                )
                return {row["declaration_id"]: row for row in cur.fetchall()}
    except (HTTPException, psycopg.Error):
        # Ranking signals are an enhancement; losing them must not lose the search.
        return {}


@app.get("/search/semantic", dependencies=[Depends(require_api_key)])
def semantic_search(
    q: str,
    top_k: int = Query(5, ge=1, le=20),
    rank: bool = Query(
        False,
        description=(
            "Additionally apply the smart-ranking agent. Adds a second LLM call "
            "(30-150s on CPU) on top of re-ranking -- off by default."
        ),
    ),
) -> dict:
    """FR-22 (AI): retrieve with Manticore, re-rank with the search agents.

    docs/ai_agent_integration.md Layer 3, as implemented. The retrieval set is
    always Manticore's -- the LLM only reorders a shortlist it was handed, and
    never sees or scores the full index. If the agent layer is off, unreachable,
    or falls back, this returns the same rows GET /search would, in Manticore's
    own order, and says so in `ai`.

    Slow by construction: local CPU inference is 30-150s per agent call. The
    plain GET /search route stays the fast path.
    """
    base = search(q=q, limit=top_k * 2, offset=0)
    rows = base["results"]

    result: dict[str, Any] = {
        "query": q,
        "top_k": top_k,
        "count": len(rows),
        "results": rows,
        "ai": {"enabled": ai_enabled(), "reranked": False, "ranked": False},
    }
    if not rows or not ai_enabled() or not agents_reachable():
        return result

    details = _record_details([row.get("declaration_id", "") for row in rows])
    reranked = call_agent("/search/semantic-search", {
        "query": q,
        "candidate_records": [
            {
                "id": row.get("declaration_id", ""),
                "patent_number": row.get("patent_number", ""),
                "title": row.get("patent_title", "") or "",
                "abstract": (
                    details.get(row.get("declaration_id", ""), {}).get("patent_abstract")
                    or row.get("patent_title", "")
                    or ""
                ),
                "score": row.get("score", 0),
            }
            for row in rows
        ],
        "top_k": top_k,
    })

    if not reranked or reranked.get("fallback_used"):
        result["ai"]["fallback_used"] = bool(reranked and reranked.get("fallback_used"))
        result["results"] = rows[:top_k]
        result["count"] = len(result["results"])
        return result

    by_id = {row.get("declaration_id"): row for row in rows}
    ordered = []
    for item in reranked.get("reranked_results", []):
        row = by_id.get(item.get("id"))
        if row is None:
            continue
        ordered.append({
            **row,
            "relevance_score": item.get("relevance_score"),
            "relevance_rationale": item.get("rationale"),
        })

    result["results"] = ordered[:top_k]
    result["count"] = len(result["results"])
    result["ai"]["reranked"] = True
    result["ai"]["fallback_used"] = False

    if not rank or not ordered:
        return result

    ranked = call_agent("/search/smart-ranking", {
        "candidates": [
            {
                "id": row.get("declaration_id", ""),
                "patent_number": row.get("patent_number", ""),
                "vector_similarity": row.get("relevance_score") or 0.0,
                "declaration_date": str(
                    details.get(row.get("declaration_id", ""), {}).get("declaration_date") or ""
                ),
                # No essentiality model exists in this pipeline; the rule-based
                # over-declaration flag is the only essentiality signal there
                # is, so it is passed as one rather than inventing a score.
                "essentiality_confidence": (
                    0.3
                    if details.get(row.get("declaration_id", ""), {}).get("is_overdeclaration")
                    else 0.7
                ),
                "licensing_terms": (
                    details.get(row.get("declaration_id", ""), {}).get("licensing_terms") or "Unknown"
                ),
            }
            for row in result["results"]
        ]
    })

    if ranked and not ranked.get("fallback_used"):
        scored = {c.get("id"): c for c in ranked.get("ranked_candidates", [])}
        result["results"] = sorted(
            [
                {
                    **row,
                    "composite_score": scored.get(row.get("declaration_id"), {}).get("composite_score"),
                    "ranking_explanation": scored.get(row.get("declaration_id"), {}).get(
                        "ranking_explanation"
                    ),
                }
                for row in result["results"]
            ],
            key=lambda row: row.get("composite_score") or 0,
            reverse=True,
        )
        result["ai"]["ranked"] = True

    return result


def _index_document_count() -> int | None:
    """Manticore doc count, or None if the index is unreachable/absent."""
    try:
        response = manticore_sql(f"SELECT COUNT(*) AS total FROM {INDEX_NAME}", timeout=5)
        payload = response.json()
        payload = payload[0] if isinstance(payload, list) and payload else payload
        return int(payload.get("data", [{}])[0].get("total", 0))
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
        return None


@app.get("/stats", dependencies=[Depends(require_api_key)])
def stats(top: int = Query(10, ge=1, le=50)) -> dict:
    """Aggregate registry statistics, for the dashboard at GET /ui.

    Exists because a dashboard that had to page through GET /records to count
    anything would be both slow and wrong under pagination. Every figure here
    is computed by PostgreSQL in one round trip.

    Read-only like every other route on this service (NFR-08), and API-key
    protected like every other data route (NFR-07).
    """
    breakdowns = {
        "by_generation": "COALESCE(technology_generation, 'Unclassified')",
        "by_licensing": "COALESCE(licensing_terms, 'Unknown')",
        "by_status": "COALESCE(status, 'unknown')",
        "by_company": "declarant_company",
        "by_standard": "COALESCE(standard_project, 'Unknown')",
    }

    result: dict[str, Any] = {}
    try:
        with get_db_connection() as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(
                    """
                    SELECT COUNT(*)                                        AS records,
                           COUNT(*) FILTER (WHERE is_overdeclaration)      AS overdeclarations,
                           COUNT(DISTINCT declarant_company)               AS companies,
                           COUNT(DISTINCT specification_number)            AS specifications,
                           COUNT(*) FILTER (WHERE normalization_status = 'ai-enriched')
                                                                           AS ai_enriched,
                           MAX(updated_at)                                 AS last_updated
                    FROM sep_records
                    """
                )
                result["totals"] = cur.fetchone() or {}

                for key, expression in breakdowns.items():
                    # `expression` is a hardcoded string from the dict above --
                    # never a caller-supplied value. Same rule as SORT_COLUMNS:
                    # a column expression cannot be parameterized, so only
                    # literals we wrote ourselves are ever interpolated.
                    cur.execute(
                        f"SELECT {expression} AS key, COUNT(*) AS count "
                        f"FROM sep_records GROUP BY 1 ORDER BY 2 DESC, 1 ASC LIMIT %s",
                        (top,),
                    )
                    result[key] = cur.fetchall()

                cur.execute(
                    """
                    SELECT run_id, stage, status, records_input, records_output,
                           records_failed, started_at, completed_at, error_message
                    FROM pipeline_runs ORDER BY started_at DESC LIMIT 15
                    """
                )
                result["recent_runs"] = cur.fetchall()

                cur.execute("SELECT COUNT(*) AS total FROM audit_log")
                row = cur.fetchone()
                result["audit_entries"] = (row or {}).get("total", 0)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"stats query failed: {exc}") from exc

    result["index"] = {"name": INDEX_NAME, "documents": _index_document_count()}
    # Reported so the dashboard can show the agent layer as live or dormant
    # without the browser needing to reach ai-agents directly (it is ClusterIP
    # only in Kubernetes, and unpublished in a hardened Compose run).
    result["ai"] = {
        "enabled": ai_enabled(),
        "reachable": agents_reachable(),
        "url": AI_AGENTS_URL or None,
    }
    result["pipeline_version"] = PIPELINE_VERSION
    result["generated_at"] = datetime.now(timezone.utc).isoformat()
    return result


# The dashboard shell. Deliberately NOT behind require_api_key: this route
# returns no registry data at all, only the HTML/CSS/JS of the page itself. The
# page then asks the operator for the key and calls the protected routes with
# it, so the auth boundary is exactly where it was -- on the data, not on the
# markup. Gating the shell would only mean a browser could never load it.
_DASHBOARD = Path(__file__).parent / "static" / "dashboard.html"


@app.get("/ui", response_class=HTMLResponse)
@app.get("/ui/", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    """FR-16/17/21/22/23 rendered as a browser UI over this service's own API."""
    if not _DASHBOARD.exists():
        raise HTTPException(status_code=404, detail="dashboard asset not found in image")
    return HTMLResponse(_DASHBOARD.read_text(encoding="utf-8"))


if __name__ == "__main__":
    print(
        f"[SEP API] database={'configured' if DATABASE_URL else 'not configured'} "
        f"manticore={MANTICORE_URL}",
        flush=True,
    )
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
