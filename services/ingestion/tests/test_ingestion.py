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

import json
import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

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
    etsi_csv_path: Path | None = None,
) -> tuple[TestClient, types.ModuleType]:
    """Import (or re-import) main with the given env overrides.

    Returns a (TestClient, module) tuple so tests can call module functions
    directly (e.g. m.audit(), m.load_source_records()) with the same env
    that the app was initialised with.
    """
    # Default to a deterministic, guaranteed-nonexistent path rather than
    # leaving ETSI_CSV_PATH unset -- unset would fall through to whatever's
    # ambient on the host, which is fine in CI but not reproducible locally.
    if etsi_csv_path is None:
        etsi_csv_path = fixtures_path.parent / "etsi_csv_not_configured"

    env = {
        "FIXTURES_PATH": str(fixtures_path),
        "ETSI_CSV_PATH": str(etsi_csv_path),
        "RAW_DATA_PATH": str(raw_data_path),
        "AUDIT_LOG_PATH": str(audit_log_path),
        "DATABASE_URL": database_url,
        "PIPELINE_VERSION": "test-0.0.1",
    }
    with patch.dict(os.environ, env):
        # Force a fresh import so module-level constants pick up the new env.
        # sys.modules manipulation is intentional here — we need isolated state
        # per test without restarting the interpreter.
        sys.modules.pop("main", None)

        # Add the service root to sys.path so 'import main' resolves correctly
        # regardless of where pytest is invoked from.
        service_root = str(Path(__file__).parent.parent)
        if service_root not in sys.path:
            sys.path.insert(0, service_root)

        import main as m  # noqa: PLC0415  (local import intentional)

        return TestClient(m.app), m


# ---------------------------------------------------------------------------
# 1. audit() — FR-04: log every run
# ---------------------------------------------------------------------------

class TestAudit:
    def test_audit_writes_json_line(self, fixture_dir: Path, raw_dir: Path, log_file: Path) -> None:
        """audit() appends a valid JSON line to the audit log file."""
        _client, m = _build_client(fixture_dir, raw_dir, log_file)
        m.audit("test_event", foo="bar", count=3)

        assert log_file.exists(), "audit log file was not created"
        lines = [ln for ln in log_file.read_text().splitlines() if ln.strip()]
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["event"] == "test_event"
        assert entry["foo"] == "bar"
        assert entry["count"] == 3
        assert entry["service"] == "ingestion"
        assert "timestamp" in entry

    def test_audit_does_not_raise_on_bad_path(
        self, fixture_dir: Path, raw_dir: Path, tmp_path: Path
    ) -> None:
        """audit() must never raise — even when the log path is deeply nested."""
        bad_log = tmp_path / "nonexistent_dir" / "deeply" / "nested" / "audit.log"
        _client, m = _build_client(fixture_dir, raw_dir, bad_log)
        # audit() creates parent dirs automatically; should not raise
        m.audit("silent_test")

    def test_audit_multiple_entries(self, fixture_dir: Path, raw_dir: Path, log_file: Path) -> None:
        """Multiple audit() calls produce multiple newline-delimited JSON lines."""
        _client, m = _build_client(fixture_dir, raw_dir, log_file)
        m.audit("event_one", x=1)
        m.audit("event_two", x=2)
        m.audit("event_three", x=3)

        lines = [ln for ln in log_file.read_text().splitlines() if ln.strip()]
        assert len(lines) == 3
        events = [json.loads(ln)["event"] for ln in lines]
        assert events == ["event_one", "event_two", "event_three"]


# ---------------------------------------------------------------------------
# 2. record_run() — FR-04: persist run metadata
# ---------------------------------------------------------------------------

class TestRecordRun:
    def test_record_run_returns_false_when_no_db_url(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """record_run() returns False immediately when DATABASE_URL is empty (FR-04 best-effort)."""
        _client, m = _build_client(fixture_dir, raw_dir, log_file, database_url="")
        result = m.record_run("run-abc", "success", {"input": 5, "output": 5, "failed": 0})
        assert result is False

    def test_record_run_returns_false_on_db_error(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """record_run() returns False and does not raise when the DB connection fails."""
        _client, m = _build_client(
            fixture_dir, raw_dir, log_file,
            database_url="postgresql://bad:bad@localhost:9999/nodb",
        )
        result = m.record_run("run-xyz", "failed", {"input": 0, "output": 0, "failed": 0})
        assert result is False


# ---------------------------------------------------------------------------
# 3. load_source_records() — FR-01: ingest from fixture files
# ---------------------------------------------------------------------------

class TestLoadSourceRecords:
    def test_loads_all_records_from_fixture_dir(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """load_source_records() reads all JSON files and returns all records. (FR-01)"""
        _client, m = _build_client(fixture_dir, raw_dir, log_file)
        records = m.load_source_records()
        # conftest fixture_dir: 2 valid records + 1 record missing declaration_id = 3 total
        assert len(records) == 3

    def test_loads_single_object_not_wrapped_in_list(
        self, single_record_fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """A JSON file containing a plain object (not a list) is also accepted."""
        _client, m = _build_client(single_record_fixture_dir, raw_dir, log_file)
        records = m.load_source_records()
        assert len(records) == 1
        assert records[0]["declaration_id"] == "DEC-2026-0001"

    def test_empty_fixture_dir_returns_empty_list(
        self, empty_fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """An existing but empty fixture directory returns [] without error."""
        _client, m = _build_client(empty_fixture_dir, raw_dir, log_file)
        records = m.load_source_records()
        assert records == []

    def test_missing_fixture_dir_raises(
        self, tmp_path: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """load_source_records() raises FileNotFoundError when source path is absent."""
        missing = tmp_path / "does_not_exist"
        _client, m = _build_client(missing, raw_dir, log_file)
        with pytest.raises(FileNotFoundError):
            m.load_source_records()

    def test_malformed_json_raises(self, tmp_path: Path, raw_dir: Path, log_file: Path) -> None:
        """load_source_records() raises json.JSONDecodeError on malformed fixture files."""
        bad_dir = tmp_path / "bad_fixtures"
        bad_dir.mkdir()
        (bad_dir / "corrupt.json").write_text("{not valid json!!!", encoding="utf-8")
        _client, m = _build_client(bad_dir, raw_dir, log_file)
        with pytest.raises(json.JSONDecodeError):
            m.load_source_records()


# ---------------------------------------------------------------------------
# 3b. parse_etsi_csv() / ETSI_CSV_PATH — FR-01: real ETSI ISLD-export.csv
# ---------------------------------------------------------------------------

ETSI_CSV_HEADER = (
    "IPRD_ID,IPRD_REFERENCE,COMP_LEGAL_NAME,IPR_COMP_ID,IPRD_SIGNATURE_DATE,"
    "Reflected Date,LICD_REC_CONDI_FLAG,ETPR_ACRONYM,Standard,Patent Number\n"
)


def _write_csv(path: Path, rows: str) -> Path:
    path.write_text(ETSI_CSV_HEADER + rows, encoding="utf-8")
    return path


class TestParseEtsiCsv:
    def test_maps_core_fields_with_etsi_prefix(self, tmp_path: Path) -> None:
        """declaration_id is prefixed ETSI-<IPRD_ID> to avoid colliding with JSON fixture IDs."""
        _client, m = _build_client(tmp_path / "fx", tmp_path / "raw", tmp_path / "log.log")
        csv_path = _write_csv(
            tmp_path / "ISLD-export.csv",
            "90001,D90001,Huawei Technologies Co. Ltd.,HUA-014,2024-06-11,2024-06-14T09:12:00,Y,3GPP,TS 38.212,EP3789012B1\n",
        )
        records = m.parse_etsi_csv(csv_path)
        assert len(records) == 1
        rec = records[0]
        assert rec["declaration_id"] == "ETSI-90001"
        assert rec["patent_number"] == "EP3789012B1"
        assert rec["declarant_company"] == "Huawei Technologies Co. Ltd."
        assert rec["declarant_company_id"] == "HUA-014"
        assert rec["standard_project"] == "3GPP"
        assert rec["specification_number"] == "TS 38.212"
        assert rec["source_file"] == "ISLD-export.csv"
        assert rec["source_url"] == "https://ipr.etsi.org/declaration/90001"

    def test_licensing_flag_y_maps_to_frand(self, tmp_path: Path) -> None:
        _client, m = _build_client(tmp_path / "fx", tmp_path / "raw", tmp_path / "log.log")
        csv_path = _write_csv(
            tmp_path / "ISLD-export.csv",
            "90002,D90002,Acme Corp,ACM-001,2024-01-01,2024-01-02T00:00:00,Y,3GPP,TS 38.211,EP1111111A1\n",
        )
        assert m.parse_etsi_csv(csv_path)[0]["licensing_terms"] == "FRAND"

    def test_licensing_flag_n_maps_to_unknown(self, tmp_path: Path) -> None:
        _client, m = _build_client(tmp_path / "fx", tmp_path / "raw", tmp_path / "log.log")
        csv_path = _write_csv(
            tmp_path / "ISLD-export.csv",
            "90003,D90003,Acme Corp,ACM-001,2024-01-01,2024-01-02T00:00:00,N,3GPP,TS 38.211,EP2222222A1\n",
        )
        assert m.parse_etsi_csv(csv_path)[0]["licensing_terms"] == "Unknown"

    def test_reflected_date_datetime_is_truncated_to_bare_date(self, tmp_path: Path) -> None:
        _client, m = _build_client(tmp_path / "fx", tmp_path / "raw", tmp_path / "log.log")
        csv_path = _write_csv(
            tmp_path / "ISLD-export.csv",
            "90004,D90004,Acme Corp,ACM-001,2024-01-01,2024-03-01T10:30:00,Y,3GPP,TS 38.211,EP3333333A1\n",
        )
        assert m.parse_etsi_csv(csv_path)[0]["publication_date"] == "2024-03-01"

    def test_row_missing_iprd_id_is_skipped(self, tmp_path: Path) -> None:
        """No IPRD_ID means no declaration_id, and this service's only rejection
        rule (matching the JSON fixture path) is a missing declaration_id."""
        _client, m = _build_client(tmp_path / "fx", tmp_path / "raw", tmp_path / "log.log")
        csv_path = _write_csv(
            tmp_path / "ISLD-export.csv",
            ",D90005,Acme Corp,ACM-001,2024-01-01,2024-01-02T00:00:00,Y,3GPP,TS 38.211,EP4444444A1\n",
        )
        assert m.parse_etsi_csv(csv_path) == []

    def test_row_missing_patent_number_is_still_emitted(self, tmp_path: Path) -> None:
        """Field-level rejection (e.g. an empty patent number) is validation's
        job, not ingestion's -- same rule as the malformed JSON fixture."""
        _client, m = _build_client(tmp_path / "fx", tmp_path / "raw", tmp_path / "log.log")
        csv_path = _write_csv(
            tmp_path / "ISLD-export.csv",
            "90005,D90005,Unknown Declarant Ltd.,,2024-02-28,2024-03-01T00:00:00,N,3GPP,TS 38.401,\n",
        )
        records = m.parse_etsi_csv(csv_path)
        assert len(records) == 1
        assert records[0]["patent_number"] == ""
        assert records[0]["declarant_company_id"] is None


class TestLoadSourceRecordsWithEtsiCsv:
    def test_missing_etsi_csv_path_contributes_nothing(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """ETSI_CSV_PATH defaulting to a nonexistent directory doesn't affect
        the existing JSON-fixture-only behavior."""
        _client, m = _build_client(fixture_dir, raw_dir, log_file)
        assert len(m.load_source_records()) == 3  # unchanged from the JSON-only suite

    def test_csv_records_are_merged_with_json_fixtures(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path, tmp_path: Path
    ) -> None:
        csv_dir = tmp_path / "etsi_csv"
        csv_dir.mkdir()
        _write_csv(
            csv_dir / "ISLD-export.csv",
            "91001,D91001,Acme Corp,ACM-001,2024-01-01,2024-01-02T00:00:00,Y,3GPP,TS 38.211,EP5555555A1\n"
            "91002,D91002,Acme Corp,ACM-001,2024-01-01,2024-01-02T00:00:00,N,3GPP,TS 36.211,EP6666666A1\n",
        )
        _client, m = _build_client(fixture_dir, raw_dir, log_file, etsi_csv_path=csv_dir)
        records = m.load_source_records()
        # 3 from the JSON fixture dir (2 valid + 1 missing-id) + 2 from the CSV
        assert len(records) == 5
        etsi_ids = {r.get("declaration_id", "") for r in records if r.get("declaration_id", "").startswith("ETSI-")}
        assert etsi_ids == {"ETSI-91001", "ETSI-91002"}


class TestIngestEndpointWithEtsiCsv:
    def test_ingest_reports_source_breakdown(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path, tmp_path: Path
    ) -> None:
        csv_dir = tmp_path / "etsi_csv"
        csv_dir.mkdir()
        _write_csv(
            csv_dir / "ISLD-export.csv",
            "91003,D91003,Acme Corp,ACM-001,2024-01-01,2024-01-02T00:00:00,Y,3GPP,TS 38.211,EP7777777A1\n",
        )
        client, _m = _build_client(fixture_dir, raw_dir, log_file, etsi_csv_path=csv_dir)
        body = client.post("/ingest").json()
        # json_fixtures counts records *read*, not written: fixture_dir has 2
        # valid + 1 missing-declaration_id (still read, rejected at write time).
        assert body["sources"] == {"json_fixtures": 3, "etsi_csv": 1}
        assert body["records_written"] == 3

    def test_health_reports_etsi_csv_files_found(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path, tmp_path: Path
    ) -> None:
        csv_dir = tmp_path / "etsi_csv"
        csv_dir.mkdir()
        _write_csv(csv_dir / "ISLD-export.csv", "")
        client, _m = _build_client(fixture_dir, raw_dir, log_file, etsi_csv_path=csv_dir)
        assert client.get("/health").json()["etsi_csv_files_found"] == 1


# ---------------------------------------------------------------------------
# 4. GET /health
# ---------------------------------------------------------------------------

class TestHealthEndpoint:
    def test_health_returns_200(self, fixture_dir: Path, raw_dir: Path, log_file: Path) -> None:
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
    def test_ingest_happy_path_counts(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """POST /ingest: 2 valid + 1 no-id record → records_written=2, records_failed=1. (FR-01, FR-03)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        response = client.post("/ingest")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "success"
        assert body["records_read"] == 3
        assert body["records_written"] == 2
        assert body["records_failed"] == 1

    def test_ingest_writes_json_files_to_raw_zone(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """POST /ingest writes one JSON file per valid declaration_id into the raw zone. (FR-03)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")

        written_ids = {p.stem for p in raw_dir.glob("*.json")}
        assert "DEC-2026-0001" in written_ids
        assert "DEC-2026-0002" in written_ids
        assert len(written_ids) == 2

    def test_ingest_stamps_metadata_fields(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """Each written record contains _ingested_at, _run_id, and _pipeline_version. (FR-04)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")

        rec = json.loads((raw_dir / "DEC-2026-0001.json").read_text(encoding="utf-8"))
        assert "_ingested_at" in rec
        assert "_run_id" in rec
        assert rec["_pipeline_version"] == "test-0.0.1"

    def test_ingest_run_id_in_response(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """POST /ingest response includes a non-empty run_id."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        body = client.post("/ingest").json()
        assert "run_id" in body
        assert body["run_id"].startswith("ingest-")

    def test_ingest_writes_audit_log_entry(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """POST /ingest appends an audit log entry for the completed run. (FR-04)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")

        assert log_file.exists()
        entries = [json.loads(ln) for ln in log_file.read_text().splitlines() if ln.strip()]
        events = [e["event"] for e in entries]
        assert "ingest_completed" in events

    def test_ingest_missing_fixtures_returns_500(
        self, tmp_path: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """POST /ingest returns HTTP 500 when the fixtures path does not exist."""
        missing = tmp_path / "no_fixtures_here"
        client, _ = _build_client(missing, raw_dir, log_file)
        response = client.post("/ingest")
        assert response.status_code == 500
        assert "source read failed" in response.json()["detail"]

    def test_ingest_idempotent(self, fixture_dir: Path, raw_dir: Path, log_file: Path) -> None:
        """Running POST /ingest twice overwrites existing files — does not duplicate. (FR-03)"""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")
        client.post("/ingest")

        written = list(raw_dir.glob("*.json"))
        assert len(written) == 2  # still exactly 2, not 4


# ---------------------------------------------------------------------------
# 6. S3 archival — FR-03: off by default, best-effort when configured
# ---------------------------------------------------------------------------

class TestS3Archival:
    def test_ingest_without_s3_bucket_configured_skips_s3(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """POST /ingest with RAW_DATA_S3_BUCKET unset: no upload attempted, local write unaffected. (FR-03)"""
        with patch.dict(os.environ, {"RAW_DATA_S3_BUCKET": ""}):
            client, _ = _build_client(fixture_dir, raw_dir, log_file)
            response = client.post("/ingest")

        body = response.json()
        assert body["records_written"] == 2  # local write still happens
        assert body["s3_bucket"] is None
        assert body["records_archived_to_s3"] == 0

    def test_health_reports_s3_not_configured_by_default(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """GET /health reports s3_configured=False when RAW_DATA_S3_BUCKET is unset."""
        with patch.dict(os.environ, {"RAW_DATA_S3_BUCKET": ""}):
            client, _ = _build_client(fixture_dir, raw_dir, log_file)
            body = client.get("/health").json()

        assert body["s3_configured"] is False
        assert body["s3_bucket"] is None


# ---------------------------------------------------------------------------
# 7. GET /records and GET /records/{id}
# ---------------------------------------------------------------------------

class TestRecordEndpoints:
    def test_list_records_empty_before_ingest(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """GET /records returns count=0 before any ingest run."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        body = client.get("/records").json()
        assert body["count"] == 0
        assert body["records"] == []

    def test_list_records_after_ingest(
        self, fixture_dir: Path, raw_dir: Path, log_file: Path
    ) -> None:
        """GET /records returns the correct IDs after a successful ingest."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")
        body = client.get("/records").json()
        assert body["count"] == 2
        assert "DEC-2026-0001" in body["records"]
        assert "DEC-2026-0002" in body["records"]

    def test_get_record_found(self, fixture_dir: Path, raw_dir: Path, log_file: Path) -> None:
        """GET /records/{id} returns the full stored record for a known declaration_id."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        client.post("/ingest")
        response = client.get("/records/DEC-2026-0001")
        assert response.status_code == 200
        body = response.json()
        assert body["declaration_id"] == "DEC-2026-0001"
        assert body["patent_number"] == "EP3991201B1"

    def test_get_record_not_found(self, fixture_dir: Path, raw_dir: Path, log_file: Path) -> None:
        """GET /records/{id} returns HTTP 404 for an unknown declaration_id."""
        client, _ = _build_client(fixture_dir, raw_dir, log_file)
        response = client.get("/records/DEC-DOES-NOT-EXIST")
        assert response.status_code == 404
