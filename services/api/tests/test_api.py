"""Unit tests for services/api/main.py

Fully offline -- no Docker, no live Postgres, no live Manticore.
- build_records_query() is a pure function and is tested directly.
- "Unreachable backend" paths point at a closed local port (127.0.0.1:1),
  the same idiom services/ingestion's tests use for a dead DATABASE_URL --
  no mocking needed, a closed port fails fast and for real.
- "Backend returned data" paths mock psycopg.connect / requests.post via
  pytest-mock, since exercising a real Postgres/Manticore response shape
  needs a real one of those, which this suite deliberately does not stand up.

Test coverage map against requirements (docs/requirements.md):
  FR-16  Filter by company/standard/release/technology/status → TestBuildRecordsQuery
  FR-17  Rank by declaration date, patent family size          → TestBuildRecordsQuery (sort)
  FR-21  REST API for querying the registry                    → TestRecordsEndpoint*, TestGetRecordEndpoint
  FR-22  Search endpoint backed by the search engine            → TestSearchEndpoint
  FR-23  Pagination, filtering, sorting                          → TestRecordsEndpoint*
  NFR-07 Auth on the query API                                   → TestApiKeyAuth
  NFR-08 Read-only public API                                    → only GET routes exist at all
"""

import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


# ---------------------------------------------------------------------------
# Fakes for psycopg / requests -- just enough surface for main.py's usage
# ---------------------------------------------------------------------------

class FakeCursor:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def execute(self, *args, **kwargs) -> None:
        pass

    def fetchall(self) -> list[dict]:
        return list(self._rows)

    def fetchone(self) -> dict | None:
        return self._rows[0] if self._rows else None

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *args) -> bool:
        return False


class FakeConnection:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def cursor(self, row_factory=None) -> FakeCursor:
        return FakeCursor(self._rows)

    def execute(self, *args, **kwargs) -> None:
        pass

    def __enter__(self) -> "FakeConnection":
        return self

    def __exit__(self, *args) -> bool:
        return False


class FakeResponse:
    def __init__(self, status_code: int, json_data=None, text: str = "") -> None:
        self.status_code = status_code
        self._json = json_data
        self.text = text

    def json(self):
        return self._json


# ---------------------------------------------------------------------------
# Helper -- reload main.py with custom env vars so module-level constants
# (DATABASE_URL, MANTICORE_URL, ...) pick up the values each test needs.
# ---------------------------------------------------------------------------

TEST_API_KEY = "test-api-key-do-not-use-in-real-env"


def _build_client(
    database_url: str = "",
    manticore_url: str = "http://127.0.0.1:1",
    api_key: str | None = TEST_API_KEY,
    attach_auth_header: bool = True,
) -> tuple[TestClient, types.ModuleType]:
    """`api_key` sets the server-side API_KEY env var (None = unconfigured,
    exercising the fail-closed 503 path). `attach_auth_header` controls
    whether the returned TestClient sends X-API-Key automatically -- true by
    default so every pre-existing test in this file didn't need to be
    touched when auth was added; TestApiKeyAuth builds its own clients with
    this off to exercise the missing/wrong-key paths.
    """
    env = {
        "DATABASE_URL": database_url,
        "MANTICORE_URL": manticore_url,
        "INDEX_NAME": "sep_records",
        "PIPELINE_VERSION": "test-0.0.1",
        "API_KEY": api_key or "",
    }
    with patch.dict(os.environ, env):
        sys.modules.pop("main", None)
        service_root = str(Path(__file__).parent.parent)
        if service_root not in sys.path:
            sys.path.insert(0, service_root)
        import main as m  # noqa: PLC0415  (local import intentional)

        headers = {"X-API-Key": api_key} if (attach_auth_header and api_key) else {}
        return TestClient(m.app, headers=headers), m


# ---------------------------------------------------------------------------
# 0. NFR-07 -- API key auth
# ---------------------------------------------------------------------------

class TestApiKeyAuth:
    def test_records_without_key_returns_401(self) -> None:
        client, _m = _build_client(attach_auth_header=False)
        response = client.get("/records")
        assert response.status_code == 401

    def test_records_with_wrong_key_returns_401(self) -> None:
        client, _m = _build_client(attach_auth_header=False)
        response = client.get("/records", headers={"X-API-Key": "not-the-right-key"})
        assert response.status_code == 401

    def test_records_with_correct_key_succeeds(self, mocker) -> None:
        client, m = _build_client(database_url="postgresql://x:x@127.0.0.1:1/x")
        mocker.patch.object(m.psycopg, "connect", return_value=FakeConnection([]))
        response = client.get("/records")
        assert response.status_code == 200

    def test_get_record_without_key_returns_401(self) -> None:
        client, _m = _build_client(attach_auth_header=False)
        assert client.get("/records/DEC-1").status_code == 401

    def test_search_without_key_returns_401(self) -> None:
        client, _m = _build_client(attach_auth_header=False)
        assert client.get("/search?q=5G").status_code == 401

    def test_health_requires_no_key_even_though_api_key_is_configured(self) -> None:
        """/health is deliberately exempt so Docker's healthcheck (and anyone
        monitoring liveness) never needs a credential."""
        client, _m = _build_client(attach_auth_header=False)
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["api_key_configured"] is True

    def test_health_works_even_when_api_key_is_unconfigured(self) -> None:
        client, _m = _build_client(api_key=None, attach_auth_header=False)
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["api_key_configured"] is False

    def test_records_returns_503_when_api_key_unconfigured_even_with_a_key_supplied(self) -> None:
        """Fails closed: an unconfigured server-side API_KEY rejects every
        request, even one that supplies a (necessarily meaningless) key."""
        client, _m = _build_client(api_key=None, attach_auth_header=False)
        response = client.get("/records", headers={"X-API-Key": "anything"})
        assert response.status_code == 503


# ---------------------------------------------------------------------------
# 1. build_records_query() -- pure function, no I/O (FR-16, FR-17, FR-23)
# ---------------------------------------------------------------------------

class TestBuildRecordsQuery:
    def test_no_filters_produces_no_where_clause(self) -> None:
        _client, m = _build_client()
        sql, params = m.build_records_query({}, limit=20, offset=0, sort_by="declaration_date", sort_dir="desc")
        assert "WHERE" not in sql
        assert params == {"limit": 20, "offset": 0}

    def test_company_filter_uses_ilike_partial_match(self) -> None:
        _client, m = _build_client()
        sql, params = m.build_records_query(
            {"company": "Nokia"}, limit=20, offset=0, sort_by="declaration_date", sort_dir="desc"
        )
        assert "declarant_company ILIKE %(f0)s" in sql
        assert params["f0"] == "%Nokia%"

    def test_standard_filter_uses_exact_match(self) -> None:
        _client, m = _build_client()
        sql, params = m.build_records_query(
            {"standard": "3GPP"}, limit=20, offset=0, sort_by="declaration_date", sort_dir="desc"
        )
        assert "standard_project = %(f0)s" in sql
        assert params["f0"] == "3GPP"

    def test_unknown_filter_key_is_ignored(self) -> None:
        _client, m = _build_client()
        sql, params = m.build_records_query(
            {"not_a_real_field": "x"}, limit=20, offset=0, sort_by="declaration_date", sort_dir="desc"
        )
        assert "WHERE" not in sql
        assert params == {"limit": 20, "offset": 0}

    def test_empty_and_none_values_are_ignored(self) -> None:
        _client, m = _build_client()
        sql, _params = m.build_records_query(
            {"company": "", "status": None}, limit=20, offset=0, sort_by="declaration_date", sort_dir="desc"
        )
        assert "WHERE" not in sql

    def test_multiple_filters_combined_with_and(self) -> None:
        _client, m = _build_client()
        sql, params = m.build_records_query(
            {"company": "Nokia", "status": "active", "technology": "5G"},
            limit=20,
            offset=0,
            sort_by="declaration_date",
            sort_dir="desc",
        )
        assert sql.count(" AND ") == 2
        assert len(params) == 5  # f0, f1, f2, limit, offset

    def test_invalid_sort_by_falls_back_to_default(self) -> None:
        _client, m = _build_client()
        sql, _params = m.build_records_query(
            {}, limit=20, offset=0, sort_by="not_a_real_column", sort_dir="desc"
        )
        assert "ORDER BY declaration_date" in sql

    def test_family_size_sort_uses_array_length_expression(self) -> None:
        _client, m = _build_client()
        sql, _params = m.build_records_query(
            {}, limit=20, offset=0, sort_by="family_size", sort_dir="asc"
        )
        assert "array_length(family_members, 1)" in sql
        assert "ASC" in sql

    def test_sort_dir_desc_is_uppercased_in_sql(self) -> None:
        _client, m = _build_client()
        sql, _params = m.build_records_query(
            {}, limit=20, offset=0, sort_by="declaration_date", sort_dir="desc"
        )
        assert "DESC" in sql

    def test_limit_and_offset_pass_through_to_params(self) -> None:
        _client, m = _build_client()
        _sql, params = m.build_records_query(
            {}, limit=7, offset=42, sort_by="declaration_date", sort_dir="desc"
        )
        assert params["limit"] == 7
        assert params["offset"] == 42


# ---------------------------------------------------------------------------
# 2. GET /health
# ---------------------------------------------------------------------------

class TestHealthEndpoint:
    def test_reports_db_not_configured_when_empty(self) -> None:
        client, _m = _build_client(database_url="")
        body = client.get("/health").json()
        assert body["database"] == "not configured"

    def test_reports_db_unreachable_on_closed_port(self) -> None:
        client, _m = _build_client(database_url="postgresql://bad:bad@127.0.0.1:1/nodb")
        body = client.get("/health").json()
        assert body["database"].startswith("unreachable:")

    def test_reports_manticore_unreachable_on_closed_port(self) -> None:
        client, _m = _build_client(manticore_url="http://127.0.0.1:1")
        body = client.get("/health").json()
        assert body["manticore"].startswith("unreachable:")

    def test_always_returns_200_even_when_everything_is_down(self) -> None:
        client, _m = _build_client(
            database_url="postgresql://bad:bad@127.0.0.1:1/nodb", manticore_url="http://127.0.0.1:1"
        )
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "healthy"


# ---------------------------------------------------------------------------
# 3. GET /records -- unreachable-DB paths (real closed port, no mocking)
# ---------------------------------------------------------------------------

class TestRecordsEndpointDbUnavailable:
    def test_returns_503_when_db_not_configured(self) -> None:
        client, _m = _build_client(database_url="")
        response = client.get("/records")
        assert response.status_code == 503

    def test_returns_503_when_db_unreachable(self) -> None:
        client, _m = _build_client(database_url="postgresql://bad:bad@127.0.0.1:1/nodb")
        response = client.get("/records")
        assert response.status_code == 503


# ---------------------------------------------------------------------------
# 4. GET /records -- mocked DB returning real rows (FR-21, FR-23)
# ---------------------------------------------------------------------------

class TestRecordsEndpointWithData:
    def test_returns_rows_and_total_strips_total_count_column(self, mocker) -> None:
        client, m = _build_client(database_url="postgresql://x:x@127.0.0.1:1/x")
        rows = [
            {"declaration_id": "DEC-1", "patent_number": "EP1", "total_count": 2},
            {"declaration_id": "DEC-2", "patent_number": "EP2", "total_count": 2},
        ]
        mocker.patch.object(m.psycopg, "connect", return_value=FakeConnection(rows))

        body = client.get("/records").json()
        assert body["total"] == 2
        assert len(body["results"]) == 2
        assert "total_count" not in body["results"][0]

    def test_pagination_and_sort_params_are_echoed(self, mocker) -> None:
        client, m = _build_client(database_url="postgresql://x:x@127.0.0.1:1/x")
        mocker.patch.object(m.psycopg, "connect", return_value=FakeConnection([]))

        body = client.get("/records?limit=5&offset=10&sort_by=family_size&sort_dir=asc").json()
        assert body["limit"] == 5
        assert body["offset"] == 10
        assert body["sort_by"] == "family_size"
        assert body["sort_dir"] == "asc"

    def test_filters_applied_are_echoed(self, mocker) -> None:
        client, m = _build_client(database_url="postgresql://x:x@127.0.0.1:1/x")
        mocker.patch.object(m.psycopg, "connect", return_value=FakeConnection([]))

        body = client.get("/records?company=Nokia&status=active").json()
        assert body["filters_applied"] == {"company": "Nokia", "status": "active"}

    def test_empty_result_reports_total_zero(self, mocker) -> None:
        client, m = _build_client(database_url="postgresql://x:x@127.0.0.1:1/x")
        mocker.patch.object(m.psycopg, "connect", return_value=FakeConnection([]))

        body = client.get("/records").json()
        assert body["total"] == 0
        assert body["results"] == []

    def test_limit_over_max_is_rejected_422(self) -> None:
        client, _m = _build_client(database_url="postgresql://x:x@127.0.0.1:1/x")
        response = client.get("/records?limit=99999")
        assert response.status_code == 422


# ---------------------------------------------------------------------------
# 5. GET /records/{declaration_id}
# ---------------------------------------------------------------------------

class TestGetRecordEndpoint:
    def test_found_returns_the_row(self, mocker) -> None:
        client, m = _build_client(database_url="postgresql://x:x@127.0.0.1:1/x")
        mocker.patch.object(
            m.psycopg, "connect",
            return_value=FakeConnection([{"declaration_id": "DEC-1", "patent_number": "EP1"}]),
        )

        body = client.get("/records/DEC-1").json()
        assert body["declaration_id"] == "DEC-1"

    def test_not_found_returns_404(self, mocker) -> None:
        client, m = _build_client(database_url="postgresql://x:x@127.0.0.1:1/x")
        mocker.patch.object(m.psycopg, "connect", return_value=FakeConnection([]))

        response = client.get("/records/DEC-DOES-NOT-EXIST")
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# 6. GET /search (FR-22)
# ---------------------------------------------------------------------------

class TestSearchEndpoint:
    def test_returns_results_from_manticore(self, mocker) -> None:
        client, m = _build_client()
        fake_payload = [{"data": [{"declaration_id": "DEC-1", "patent_title": "5G handover"}]}]
        mocker.patch.object(m.requests, "post", return_value=FakeResponse(200, json_data=fake_payload))

        body = client.get("/search?q=5G handover").json()
        assert body["count"] == 1
        assert body["results"][0]["declaration_id"] == "DEC-1"

    def test_unreachable_manticore_returns_503(self) -> None:
        client, _m = _build_client(manticore_url="http://127.0.0.1:1")
        response = client.get("/search?q=5G")
        assert response.status_code == 503

    def test_manticore_error_status_returns_502(self, mocker) -> None:
        client, m = _build_client()
        mocker.patch.object(m.requests, "post", return_value=FakeResponse(500, text="index missing"))

        response = client.get("/search?q=5G")
        assert response.status_code == 502
