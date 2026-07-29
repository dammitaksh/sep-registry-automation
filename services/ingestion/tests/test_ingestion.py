"""Unit tests for services/ingestion/main.py

All tests are fully offline — no Docker, no PostgreSQL, no network.
Filesystem isolation is provided by pytest's tmp_path (via conftest fixtures).
DB calls are either short-circuited by leaving DATABASE_URL empty or patched
with pytest-mock.

Test coverage map against requirements (Untitled.java):
  FR-01  Ingest fixture JSON files          → test_load_source_records_*
  FR-03  Store raw data in staging area     → test_ingest_writes_json_files,
                                               test_ingest_idempotent
  FR-04  Log every run with timestamp etc.  → test_audit_*, test_record_run_*
  FR-26  Stage is independently testable    → entire suite (offline, no deps)
"""

import importlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient


# ---------------------------------------------------------------------------
# Helpers — reload main.py with custom env vars so path constants are isolated
# ---------------------------------------------------------------------------

def _build_client(
    fixtures_path: Path,
    raw_data_path: Path,
    audit_log_path: Path,
    database_url: str = "",
) -> TestClient:
    """Import (or re-import) main with the given env overrides and return a TestClient."""
    env = {
        "FIXTURES_PATH": str(fixtures_path),
        "RAW_DATA_PATH": str(raw_data_path),
        "AUDIT_LOG_PATH": str(audit_log_path),
        "DATABASE_URL": database_url,
        "PIPELINE_VERSION": "test-0.0.1",
    }
    with patch.dict(os.environ, env):
        # Force a fresh import so module-level constants pick up the new env
        if "main" in sys.modules:
            del sys.modules["main"]
        import main as m  # noqa: PLC0415

        return TestClient(m.app), m


# ---------------------------------------------------------------------------
# 1. audit() — FR-04: log every run
# ---------------------------------------------------------------------------

class TestAudit:
    def test_audit_writes_json_line(self, fixture_dir, raw_dir, log_file):
        """audit() appends a valid JSON line to the audit log file."""
        client, m = _build_client(fixture_dir, raw_dir, log_file)
        m.audit("test_event", foo="bar", count=3)

        assert log_file.exists(), "audit log file was not created"
        lines = [l for l in log_file.read_text().splitlines() if l.strip()]
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["event"] == "test_event"
        assert entry["foo"] == "bar"
        assert entry["count"] == 3
        assert entry["service"] == "ingestion"
        assert "timestamp" in entry

    def test_audit_does_not_raise_on_bad_path(self, fixture_dir, raw_dir, tmp_path):
        """audit() must never raise — even when the log path is unwritable."""
        bad_log = tmp_path / "nonexistent_dir" / "deeply" / "nested" / "audit.log"
        client, m = _build_client(fixture_dir, raw_dir, bad_log)
        # Should create parent dirs and succeed
        m.audit("silent_test")
        # If we reach here without exception, the test passes

    def test_audit_multiple_entries(self, fixture_dir, raw_dir, log_file):
        """Multiple audit() calls produce multiple newline-delimited JSON lines."""
        client, m = _build_client(fixture_dir, raw_dir, log_file)
        m.audit("event_one", x=1)
        m.audit("event_two", x=2)
        m.audit("event_three", x=3)

        lines = [l for l in log_file.read_text().splitlines() if l.strip()]
        assert len(lines) == 3
        events = [json.loads(l)["event"] for l in lines]
        assert events == ["event_one", "event_two", "event_three"]


# ---------------------------------------------------------------------------
# 2. record_run() — FR-04: persist run metadata
# ---------------------------------------------------------------------------

class TestRecordRun:
    def test_record_run_returns_false_when_no_db_url(self, fixture_dir, raw_dir, log_file):
        """record_run() returns False immediately when DATABASE_URL is empty (FR-04 best-effort)."""
        client, m = _build_client(fixture_dir, raw_dir, log_file, database_url="")
        result = m.record_run("run-abc", "success", {"input": 5, "output": 5, "failed": 0})
        assert result is False

    def test_record_run_returns_false_on_db_error(self, fixture_dir, raw_dir, log_file):
        """record_run() returns False and does not raise when the DB connection fails."""
        client, m = _build_client(fixture_dir, raw_dir, log_file, database_url="postgresql://bad:bad@localhost:9999/nodb")
        # DB connection will fail; function must swallow the error
        result = m.record_run("run-xyz", "failed", {"input": 0, "output": 0, "failed": 0})
        assert result is False


# ---------------------------------------------------------------------------
# 3. load_source_records() — FR-01: ingest from fixture files
# ---------------------------------------------------------------------------

class TestLoadSourceRecords:
    def test_loads_all_records_from_fixture_dir(self, fixture_dir, raw_dir, log_file):
        """load_source_records() reads all JSON files and returns all records. (FR-01)"""
        client, m = _build_client(fixture_dir, raw_dir, log_file)
        records = m.load_source_records()
        # conftest fixture_dir has 2 valid + 1 invalid = 3 total raw records
        assert len(records) == 3

    def test_loads_single_object_not_wrapped_in_list(self, single_record_fixture_dir, raw_dir, log_file):
        """A JSON file containing a plain object (not a list) is also accepted."""
        client, m = _build_client(single_record_fixture_dir, raw_dir, log_file)
        records = m.load_source_records()
        assert len(records) == 1
        assert records[0]["declaration_id"] == "DEC-2026-0001"

    def test_empty_fixture_dir_returns_empty_list(self, empty_fixture_dir, raw_dir, log_file):
        """An existing but empty fixture directory returns [] without error."""
        client, m = _build_client(empty_fixture_dir, raw_dir, log_file)
        records = m.load_source_records()
        assert records == []

    def test_missing_fixture_dir_raises(self, tmp_path, raw_dir, log_file):
        """load_source_records() raises FileNotFoundError when source path is absent."""
        missing = tmp_path / "does_not_exist"
        client, m = _build_client(missing, raw_dir, log_file)
        with pytest.raises(FileNotFoundError):
            m.load_source_records()

    def test_malformed_json_raises(self, tmp_path, raw_dir, log_file):
        """load_source_records() raises json.JSONDecodeError on malformed fixture files."""
        bad_dir = tmp_path / "bad_fixtures"
        bad_dir.mkdir()
        (bad_dir / "corrupt.json").write_text("{not valid json!!!", encoding="utf-8")
        client, m = _build_client(bad_dir, raw_dir, log_file)
        with pytest.raises(json.JSONDecodeError):
            m.load_source_records()


# ---------------------------------------------------------------------------
# 4. GET /health
# ---------------------------------------------------------------------------

class TestHealthEndpoint:
    def test_health_returns_200(self, fixture_dir, raw_dir, log_file):
        """GET /health returns HTTP 200 with status=healthy."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "healthy"
        assert body["service"] == "ingestion"
        assert "timestamp" in body


# ---------------------------------------------------------------------------
# 5. POST /ingest — FR-01, FR-03, FR-04
# ---------------------------------------------------------------------------

class TestIngestEndpoint:
    def test_ingest_happy_path_counts(self, fixture_dir, raw_dir, log_file):
        """POST /ingest: 2 valid + 1 no-id record → records_written=2, records_failed=1. (FR-01, FR-03)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        response = client.post("/ingest")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "success"
        assert body["records_read"] == 3
        assert body["records_written"] == 2
        assert body["records_failed"] == 1

    def test_ingest_writes_json_files_to_raw_zone(self, fixture_dir, raw_dir, log_file):
        """POST /ingest writes one JSON file per valid declaration_id into the raw zone. (FR-03)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")

        written_ids = {p.stem for p in raw_dir.glob("*.json")}
        assert "DEC-2026-0001" in written_ids
        assert "DEC-2026-0002" in written_ids
        assert len(written_ids) == 2

    def test_ingest_stamps_metadata_fields(self, fixture_dir, raw_dir, log_file):
        """Each written record contains _ingested_at, _run_id, and _pipeline_version. (FR-04)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")

        rec = json.loads((raw_dir / "DEC-2026-0001.json").read_text(encoding="utf-8"))
        assert "_ingested_at" in rec
        assert "_run_id" in rec
        assert rec["_pipeline_version"] == "test-0.0.1"

    def test_ingest_run_id_in_response(self, fixture_dir, raw_dir, log_file):
        """POST /ingest response includes a non-empty run_id."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        body = client.post("/ingest").json()
        assert "run_id" in body
        assert body["run_id"].startswith("ingest-")

    def test_ingest_writes_audit_log_entry(self, fixture_dir, raw_dir, log_file):
        """POST /ingest appends an audit log entry for the completed run. (FR-04)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")

        assert log_file.exists()
        entries = [json.loads(l) for l in log_file.read_text().splitlines() if l.strip()]
        events = [e["event"] for e in entries]
        assert "ingest_completed" in events

    def test_ingest_missing_fixtures_returns_500(self, tmp_path, raw_dir, log_file):
        """POST /ingest returns HTTP 500 when the fixtures path does not exist. (FR-04)"""
        missing = tmp_path / "no_fixtures_here"
        client, _ = _build_client(missing, raw_dir, log_file)
        response = client.post("/ingest")
        assert response.status_code == 500
        assert "source read failed" in response.json()["detail"]

    def test_ingest_idempotent(self, fixture_dir, raw_dir, log_file):
        """Running POST /ingest twice overwrites existing files — does not duplicate. (FR-03)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")
        client.post("/ingest")

        written = list(raw_dir.glob("*.json"))
        assert len(written) == 2  # still exactly 2, not 4


# ---------------------------------------------------------------------------
# 6. GET /records and GET /records/{id}
# ---------------------------------------------------------------------------

class TestRecordEndpoints:
    def test_list_records_empty_before_ingest(self, fixture_dir, raw_dir, log_file):
        """GET /records returns count=0 before any ingest run."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        body = client.get("/records").json()
        assert body["count"] == 0
        assert body["records"] == []

    def test_list_records_after_ingest(self, fixture_dir, raw_dir, log_file):
        """GET /records returns the correct IDs after a successful ingest."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")
        body = client.get("/records").json()
        assert body["count"] == 2
        assert "DEC-2026-0001" in body["records"]
        assert "DEC-2026-0002" in body["records"]

    def test_get_record_found(self, fixture_dir, raw_dir, log_file):
        """GET /records/{id} returns the full stored record for a known declaration_id."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")
        response = client.get("/records/DEC-2026-0001")
        assert response.status_code == 200
        body = response.json()
        assert body["declaration_id"] == "DEC-2026-0001"
        assert body["patent_number"] == "EP3991201B1"

    def test_get_record_not_found(self, fixture_dir, raw_dir, log_file):
        """GET /records/{id} returns HTTP 404 for an unknown declaration_id."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        response = client.get("/records/DEC-DOES-NOT-EXIST")
        assert response.status_code == 404
