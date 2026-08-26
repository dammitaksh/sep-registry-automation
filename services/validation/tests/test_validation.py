"""Unit tests for services/validation/main.py

All tests are fully offline -- no Docker, no PostgreSQL, no network.
Filesystem isolation is provided by pytest's tmp_path (via conftest
fixtures). DB calls are either short-circuited by leaving DATABASE_URL empty
(upsert_records()/record_run() both guard on `if not DATABASE_URL`, so this
is fast, not a real connection attempt) or pointed at a closed local port
(127.0.0.1:1) for the "DB unreachable" paths -- same idiom
services/ingestion's and services/api's suites already use.

Test coverage map against requirements (docs/requirements.md):
  FR-05  Validate against SEP schema              -> TestValidateEndpoint
  FR-06  Null checks on required fields            -> TestValidateEndpoint
  FR-07  Patent number format                      -> TestPatentNumberValidator
  FR-08  Composite-key dedup                        -> TestDeduplicate
  FR-09  Pass/fail/skip report                      -> TestValidateEndpoint
  FR-10  3GPP release classification                -> TestSourceFormatParity
  FR-11  Technology generation by series             -> TestDeriveFields
  FR-12  Flag over-declarations                       -> TestFlagOverdeclarations
  NFR-13 Graceful partial-failure handling           -> TestValidateEndpoint

Two extra concerns get their own class because they're the easiest thing for
a shallow test suite to get wrong:
  - TestDeduplicate includes explicit false-positive checks: records that
    share only PART of the composite key must never collide.
  - TestSourceFormatParity proves dedup and over-declaration detection work
    identically whether records came from JSON fixtures, real ETSI CSV rows,
    or a mix of both in the same batch -- exactly what
    tests/integration/test_pipeline_e2e.py verifies against the live stack,
    reproduced here as fast, offline, isolated unit tests.
"""

import json
import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .conftest import CSV_SHAPED_RECORD, JSON_SHAPED_RECORD


# ---------------------------------------------------------------------------
# Helper -- reload main.py with custom env vars so path constants are isolated
# ---------------------------------------------------------------------------

def _build_client(
    raw_dir: Path,
    processed_dir: Path,
    log_file: Path,
    schema_path: Path,
    database_url: str = "",
) -> tuple[TestClient, types.ModuleType]:
    env = {
        "RAW_DATA_PATH": str(raw_dir),
        "PROCESSED_DATA_PATH": str(processed_dir),
        "AUDIT_LOG_PATH": str(log_file),
        "SCHEMA_PATH": str(schema_path),
        "DATABASE_URL": database_url,
        "PIPELINE_VERSION": "test-0.0.1",
    }
    with patch.dict(os.environ, env):
        sys.modules.pop("main", None)
        service_root = str(Path(__file__).parent.parent)
        if service_root not in sys.path:
            sys.path.insert(0, service_root)
        import main as m  # noqa: PLC0415  (local import intentional)

        return TestClient(m.app), m


@pytest.fixture()
def client_and_module(raw_dir: Path, processed_dir: Path, log_file: Path, schema_path: Path):
    return _build_client(raw_dir, processed_dir, log_file, schema_path)


@pytest.fixture()
def m(client_and_module):
    """The reloaded main module -- for tests that only need SEPRecord /
    derive_fields / deduplicate / flag_overdeclarations directly, no HTTP."""
    _client, module = client_and_module
    return module


def _rec(module, declaration_id: str, patent_number: str, specification_number: str | None = None, **kw):
    """Minimal valid SEPRecord for the pure-function test classes below."""
    kw.setdefault("declarant_company", "Acme Corp")
    return module.SEPRecord(
        declaration_id=declaration_id,
        patent_number=patent_number,
        specification_number=specification_number,
        **kw,
    )


def _write_raw(raw_dir: Path, record: dict) -> Path:
    path = raw_dir / f"{record['declaration_id']}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. SEPRecord.patent_number validator -- FR-07
# ---------------------------------------------------------------------------

class TestPatentNumberValidator:
    def test_accepts_valid_ep_patent(self, m) -> None:
        rec = _rec(m, "D1", "EP3991201B1")
        assert rec.patent_number == "EP3991201B1"

    def test_normalizes_lowercase_and_strips_spaces(self, m) -> None:
        rec = _rec(m, "D1", "ep 3991201 b1")
        assert rec.patent_number == "EP3991201B1"

    @pytest.mark.parametrize("prefix", ["EP", "US", "CN", "KR", "JP", "WO", "DE", "GB", "FR"])
    def test_accepts_every_documented_jurisdiction_prefix(self, m, prefix: str) -> None:
        rec = _rec(m, "D1", f"{prefix}1234567")
        assert rec.patent_number.startswith(prefix)

    def test_rejects_empty_patent_number(self, m) -> None:
        with pytest.raises(ValidationError):
            _rec(m, "D1", "")

    def test_rejects_unrecognized_jurisdiction_prefix(self, m) -> None:
        with pytest.raises(ValidationError):
            _rec(m, "D1", "XX1234567")

    def test_rejects_prefix_with_no_digits(self, m) -> None:
        with pytest.raises(ValidationError):
            _rec(m, "D1", "EP")


# ---------------------------------------------------------------------------
# 2. SEPRecord.licensing_terms / status validators
# ---------------------------------------------------------------------------

class TestLicensingTermsValidator:
    @pytest.mark.parametrize("value", ["FRAND", "FRAND-RF", "Other", "Unknown"])
    def test_accepts_allowed_values(self, m, value: str) -> None:
        rec = _rec(m, "D1", "EP1234567", licensing_terms=value)
        assert rec.licensing_terms == value

    def test_rejects_disallowed_value(self, m) -> None:
        with pytest.raises(ValidationError):
            _rec(m, "D1", "EP1234567", licensing_terms="Proprietary")

    def test_defaults_to_frand_when_omitted(self, m) -> None:
        assert _rec(m, "D1", "EP1234567").licensing_terms == "FRAND"


class TestStatusValidator:
    @pytest.mark.parametrize("value", ["active", "withdrawn", "superseded"])
    def test_accepts_allowed_values(self, m, value: str) -> None:
        rec = _rec(m, "D1", "EP1234567", status=value)
        assert rec.status == value

    def test_rejects_disallowed_value(self, m) -> None:
        with pytest.raises(ValidationError):
            _rec(m, "D1", "EP1234567", status="deleted")


# ---------------------------------------------------------------------------
# 3. derive_fields() -- FR-10, FR-11
# ---------------------------------------------------------------------------

class TestDeriveFields:
    @pytest.mark.parametrize(
        "spec,series,generation",
        [
            ("TS 38.331", 38, "5G"),
            ("TS 38.212", 38, "5G"),
            ("TS 36.213", 36, "4G"),
            ("TS 36.300", 36, "4G"),
            ("TS 37.320", 37, "4G"),
            ("TS 25.101", 25, "3G"),
            ("TS 34.108", 34, "3G"),
            ("TS 45.005", 45, "2G"),
            ("TS 51.010", 51, "2G"),
        ],
    )
    def test_derives_series_and_generation(self, m, spec: str, series: int, generation: str) -> None:
        derived = m.derive_fields(_rec(m, "D1", "EP1234567", spec))
        assert derived.specification_series == series
        assert derived.technology_generation == generation

    def test_unmapped_series_leaves_generation_none(self, m) -> None:
        derived = m.derive_fields(_rec(m, "D1", "EP1234567", "TS 99.001"))
        assert derived.specification_series == 99
        assert derived.technology_generation is None

    def test_missing_specification_number_derives_nothing(self, m) -> None:
        derived = m.derive_fields(_rec(m, "D1", "EP1234567", None))
        assert derived.specification_series is None
        assert derived.technology_generation is None

    def test_specification_number_without_series_pattern_derives_nothing(self, m) -> None:
        """The regex expects a two-digit series before a literal '.'
        (e.g. 'TS 38.331'). A string that doesn't match that shape (like a
        bare release label) is left alone, not errored."""
        derived = m.derive_fields(_rec(m, "D1", "EP1234567", "Release 17"))
        assert derived.specification_series is None

    def test_stamps_pipeline_version(self, m) -> None:
        assert m.derive_fields(_rec(m, "D1", "EP1234567")).pipeline_version == "test-0.0.1"


# ---------------------------------------------------------------------------
# 4. deduplicate() -- FR-08, with explicit false-positive coverage
# ---------------------------------------------------------------------------

class TestDeduplicate:
    def test_exact_composite_key_match_is_deduplicated(self, m) -> None:
        first = _rec(m, "D1", "EP1234567", "TS 38.331")
        second = _rec(m, "D2", "EP1234567", "TS 38.331")
        unique, skipped = m.deduplicate([first, second])
        assert [r.declaration_id for r in unique] == ["D1"]
        assert len(skipped) == 1
        assert skipped[0]["declaration_id"] == "D2"
        assert skipped[0]["duplicate_of"] == "D1"

    def test_first_occurrence_wins_across_three_duplicates(self, m) -> None:
        recs = [_rec(m, f"D{i}", "EP1234567", "TS 38.331") for i in range(1, 4)]
        unique, skipped = m.deduplicate(recs)
        assert [r.declaration_id for r in unique] == ["D1"]
        assert len(skipped) == 2
        # Both later duplicates point at the FIRST occurrence, not each other.
        assert all(s["duplicate_of"] == "D1" for s in skipped)

    def test_normalization_happens_before_dedup_comparison(self, m) -> None:
        """check_patent_number's validator (uppercase, strip spaces) runs at
        SEPRecord construction time, before deduplicate() ever sees the
        records -- two differently-formatted inputs for the same real
        patent number must still collide."""
        first = _rec(m, "D1", "ep 1234567", "TS 38.331")
        second = _rec(m, "D2", "EP1234567", "TS 38.331")
        unique, skipped = m.deduplicate([first, second])
        assert len(unique) == 1
        assert len(skipped) == 1

    # --- false-positive prevention: different combinations must NOT collide ---

    def test_same_patent_different_specification_number_is_not_deduplicated(self, m) -> None:
        """This is the over-declaration scenario (flag_overdeclarations'
        job), not a duplicate -- deduplicate() must let both through so
        flag_overdeclarations() gets the chance to see them both."""
        first = _rec(m, "D1", "EP1234567", "TS 38.331")
        second = _rec(m, "D2", "EP1234567", "TS 36.213")
        unique, skipped = m.deduplicate([first, second])
        assert {r.declaration_id for r in unique} == {"D1", "D2"}
        assert skipped == []

    def test_different_patent_same_specification_number_is_not_deduplicated(self, m) -> None:
        """Two different companies' patents declared against the same spec
        is completely normal, not a duplicate."""
        first = _rec(m, "D1", "EP1234567", "TS 38.331")
        second = _rec(m, "D2", "EP7654321", "TS 38.331")
        unique, skipped = m.deduplicate([first, second])
        assert {r.declaration_id for r in unique} == {"D1", "D2"}
        assert skipped == []

    def test_completely_unrelated_records_are_not_deduplicated(self, m) -> None:
        first = _rec(m, "D1", "EP1234567", "TS 38.331")
        second = _rec(m, "D2", "US7654321", "TS 36.213")
        unique, skipped = m.deduplicate([first, second])
        assert len(unique) == 2
        assert skipped == []

    def test_same_patent_with_and_without_specification_number_is_not_deduplicated(self, m) -> None:
        """(patent_number, None) is a different composite key from
        (patent_number, 'TS 38.331') -- a declaration with no spec cited yet
        must not be silently collapsed into one that has one."""
        first = _rec(m, "D1", "EP1234567", None)
        second = _rec(m, "D2", "EP1234567", "TS 38.331")
        unique, skipped = m.deduplicate([first, second])
        assert {r.declaration_id for r in unique} == {"D1", "D2"}
        assert skipped == []

    def test_two_records_both_missing_specification_number_share_the_same_key(self, m) -> None:
        """Documents actual behavior rather than assuming it: (patent_number,
        None) == (patent_number, None), so two declarations of the same
        patent that BOTH omit a spec number collide under the current
        composite-key logic, even though they might be legitimately distinct
        declarations awaiting spec assignment. Real edge case, not
        necessarily a bug -- noted in decisions.md rather than silently
        "fixed" here."""
        first = _rec(m, "D1", "EP1234567", None)
        second = _rec(m, "D2", "EP1234567", None)
        unique, skipped = m.deduplicate([first, second])
        assert len(unique) == 1
        assert len(skipped) == 1


# ---------------------------------------------------------------------------
# 5. flag_overdeclarations() -- FR-12, with explicit false-positive coverage
# ---------------------------------------------------------------------------

class TestFlagOverdeclarations:
    def test_same_patent_across_two_different_series_is_flagged(self, m) -> None:
        first = m.derive_fields(_rec(m, "D1", "EP1234567", "TS 38.331"))
        second = m.derive_fields(_rec(m, "D2", "EP1234567", "TS 36.213"))
        count = m.flag_overdeclarations([first, second])
        assert count == 2
        assert first.is_overdeclaration is True
        assert second.is_overdeclaration is True

    def test_same_patent_same_series_via_different_exact_specs_is_not_flagged(self, m) -> None:
        """Flagging is keyed on the DERIVED specification_series (the
        generation-level number), not the exact specification_number
        string -- TS 38.331 and TS 38.212 are both series 38, so citing two
        different specs within the same generation is not an
        over-declaration."""
        first = m.derive_fields(_rec(m, "D1", "EP1234567", "TS 38.331"))
        second = m.derive_fields(_rec(m, "D2", "EP1234567", "TS 38.212"))
        count = m.flag_overdeclarations([first, second])
        assert count == 0
        assert first.is_overdeclaration is False
        assert second.is_overdeclaration is False

    def test_different_patents_are_never_cross_flagged(self, m) -> None:
        first = m.derive_fields(_rec(m, "D1", "EP1234567", "TS 38.331"))
        second = m.derive_fields(_rec(m, "D2", "US7654321", "TS 36.213"))
        assert m.flag_overdeclarations([first, second]) == 0

    def test_a_patent_declared_only_once_is_never_flagged(self, m) -> None:
        only = m.derive_fields(_rec(m, "D1", "EP1234567", "TS 38.331"))
        assert m.flag_overdeclarations([only]) == 0
        assert only.is_overdeclaration is False

    def test_records_with_no_derivable_series_are_ignored_not_crashed(self, m) -> None:
        """A record with no specification_number (so specification_series
        stays None after derive_fields) must not participate in the
        correlation, and must not raise."""
        no_spec = m.derive_fields(_rec(m, "D1", "EP1234567", None))
        with_spec = m.derive_fields(_rec(m, "D2", "EP1234567", "TS 38.331"))
        count = m.flag_overdeclarations([no_spec, with_spec])
        assert count == 0
        assert no_spec.is_overdeclaration is False
        assert with_spec.is_overdeclaration is False

    def test_three_way_overdeclaration_flags_all_three(self, m) -> None:
        recs = [
            m.derive_fields(_rec(m, "D1", "EP1234567", "TS 38.331")),  # series 38
            m.derive_fields(_rec(m, "D2", "EP1234567", "TS 36.213")),  # series 36
            m.derive_fields(_rec(m, "D3", "EP1234567", "TS 25.101")),  # series 25
        ]
        assert m.flag_overdeclarations(recs) == 3
        assert all(r.is_overdeclaration for r in recs)

    def test_multiple_independently_overdeclared_patents_are_all_flagged(self, m) -> None:
        recs = [
            m.derive_fields(_rec(m, "D1", "EP1111111", "TS 38.331")),
            m.derive_fields(_rec(m, "D2", "EP1111111", "TS 36.213")),
            m.derive_fields(_rec(m, "D3", "US2222222", "TS 38.212")),
            m.derive_fields(_rec(m, "D4", "US2222222", "TS 25.101")),
        ]
        assert m.flag_overdeclarations(recs) == 4


# ---------------------------------------------------------------------------
# 6. Cross-source-format parity -- both real formats, independently and
#    together (mirrors tests/integration/test_pipeline_e2e.py, offline)
# ---------------------------------------------------------------------------

class TestSourceFormatParity:
    def test_json_shaped_records_alone_validate_correctly(self, client_and_module, raw_dir: Path) -> None:
        client, _m = client_and_module
        _write_raw(raw_dir, {**JSON_SHAPED_RECORD, "declaration_id": "DEC-A", "patent_number": "EP1111111"})
        _write_raw(raw_dir, {
            **JSON_SHAPED_RECORD, "declaration_id": "DEC-B",
            "patent_number": "EP1111111", "specification_number": "TS 36.213",
        })

        body = client.post("/validate").json()
        assert body["records_valid"] == 2
        assert body["overdeclarations_flagged"] == 2

    def test_csv_shaped_records_alone_validate_correctly(self, client_and_module, raw_dir: Path) -> None:
        client, _m = client_and_module
        _write_raw(raw_dir, {**CSV_SHAPED_RECORD, "declaration_id": "ETSI-A", "patent_number": "EP2222222"})
        _write_raw(raw_dir, {
            **CSV_SHAPED_RECORD, "declaration_id": "ETSI-B",
            "patent_number": "EP2222222", "specification_number": "TS 36.213",
        })

        body = client.post("/validate").json()
        assert body["records_valid"] == 2
        assert body["overdeclarations_flagged"] == 2

    def test_dedup_correlates_across_both_source_formats(self, client_and_module, raw_dir: Path) -> None:
        """A JSON-shaped record and a CSV-shaped record sharing the same
        composite key must be deduplicated against each other, not just
        within their own format -- exactly what happens live when the same
        patent is both hand-entered in a fixture and present in a real
        CSV export."""
        client, _m = client_and_module
        _write_raw(raw_dir, {
            **JSON_SHAPED_RECORD, "declaration_id": "DEC-DUP",
            "patent_number": "EP3333333", "specification_number": "TS 38.331",
        })
        _write_raw(raw_dir, {
            **CSV_SHAPED_RECORD, "declaration_id": "ETSI-DUP",
            "patent_number": "EP3333333", "specification_number": "TS 38.331",
        })

        body = client.post("/validate").json()
        assert body["records_skipped_as_duplicate"] == 1
        assert body["records_valid"] == 1

    def test_overdeclaration_correlates_across_both_source_formats(self, client_and_module, raw_dir: Path) -> None:
        """Same patent, one declared via a JSON-shaped record at series 38
        and the other via a CSV-shaped record at series 36 -- must be
        flagged even though the two records have almost entirely different
        field sets (CSV-shaped records carry none of JSON's optional
        provenance/enrichment fields)."""
        client, _m = client_and_module
        _write_raw(raw_dir, {
            **JSON_SHAPED_RECORD, "declaration_id": "DEC-OD",
            "patent_number": "EP4444444", "specification_number": "TS 38.331",
        })
        _write_raw(raw_dir, {
            **CSV_SHAPED_RECORD, "declaration_id": "ETSI-OD",
            "patent_number": "EP4444444", "specification_number": "TS 36.213",
        })

        body = client.post("/validate").json()
        assert body["overdeclarations_flagged"] == 2
        assert body["records_valid"] == 2

    def test_csv_shaped_record_missing_optional_fields_still_validates(self, client_and_module, raw_dir: Path) -> None:
        """CSV-shaped records never carry patent_title/inventors/cpc_codes/
        family_members/release_version -- confirms nothing downstream
        assumes those fields are present."""
        client, _m = client_and_module
        _write_raw(raw_dir, {**CSV_SHAPED_RECORD, "declaration_id": "ETSI-SPARSE"})

        body = client.post("/validate").json()
        assert body["records_valid"] == 1
        assert "ETSI-SPARSE" in body["validated_ids"]


# ---------------------------------------------------------------------------
# 7. GET /health
# ---------------------------------------------------------------------------

class TestHealthEndpoint:
    def test_returns_200_and_reports_schema_readable(self, client_and_module) -> None:
        client, _m = client_and_module
        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "healthy"
        assert body["service"] == "validation"
        assert body["schema_readable"] is True

    def test_reports_schema_unreadable_when_path_missing(
        self, raw_dir: Path, processed_dir: Path, log_file: Path, tmp_path: Path
    ) -> None:
        missing_schema = tmp_path / "does_not_exist.md"
        client, _m = _build_client(raw_dir, processed_dir, log_file, missing_schema)
        assert client.get("/health").json()["schema_readable"] is False


# ---------------------------------------------------------------------------
# 8. POST /validate -- orchestration, FR-05/06/09, NFR-13
# ---------------------------------------------------------------------------

class TestValidateEndpoint:
    def test_empty_raw_zone_returns_400(self, client_and_module) -> None:
        client, _m = client_and_module
        response = client.post("/validate")
        assert response.status_code == 400
        assert "run ingestion first" in response.json()["detail"]

    def test_missing_raw_zone_returns_400(
        self, tmp_path: Path, processed_dir: Path, log_file: Path, schema_path: Path
    ) -> None:
        missing_raw = tmp_path / "no_raw_zone"
        client, _m = _build_client(missing_raw, processed_dir, log_file, schema_path)
        assert client.post("/validate").status_code == 400

    def test_malformed_json_file_is_rejected_not_crashed(self, client_and_module, raw_dir: Path) -> None:
        (raw_dir / "bad.json").write_text("{not valid json!!!", encoding="utf-8")
        client, _m = client_and_module
        body = client.post("/validate").json()
        assert body["records_rejected"] == 1
        assert "malformed JSON" in body["rejected"][0]["errors"][0]

    def test_missing_required_field_is_rejected_with_field_errors(self, client_and_module, raw_dir: Path) -> None:
        client, _m = client_and_module
        _write_raw(raw_dir, {**JSON_SHAPED_RECORD, "declaration_id": "DEC-BAD", "patent_number": ""})

        body = client.post("/validate").json()
        assert body["records_rejected"] == 1
        assert body["rejected"][0]["declaration_id"] == "DEC-BAD"

    def test_ingestion_metadata_fields_are_stripped_before_validation(self, client_and_module, raw_dir: Path) -> None:
        """Ingestion stamps _ingested_at/_run_id/_pipeline_version (and
        parse_etsi_csv() adds _etsi_reference) onto every raw record --
        validation must strip these, not choke on unrecognized fields."""
        client, _m = client_and_module
        _write_raw(raw_dir, {
            **JSON_SHAPED_RECORD, "declaration_id": "DEC-META",
            "_ingested_at": "2026-01-01T00:00:00Z", "_run_id": "ingest-xyz",
            "_pipeline_version": "0.1.0", "_etsi_reference": "D00001",
        })

        assert client.post("/validate").json()["records_valid"] == 1

    def test_writes_a_processed_file_for_each_valid_record(
        self, client_and_module, raw_dir: Path, processed_dir: Path
    ) -> None:
        client, _m = client_and_module
        _write_raw(raw_dir, {**JSON_SHAPED_RECORD, "declaration_id": "DEC-OK"})

        client.post("/validate")
        assert (processed_dir / "DEC-OK.json").exists()

    def test_response_reports_pass_fail_skip_counts(self, client_and_module, raw_dir: Path) -> None:
        """FR-09: JSON summary with pass/fail/skip counts per run."""
        client, _m = client_and_module
        _write_raw(raw_dir, {**JSON_SHAPED_RECORD, "declaration_id": "DEC-GOOD"})
        _write_raw(raw_dir, {**JSON_SHAPED_RECORD, "declaration_id": "DEC-BAD", "patent_number": ""})
        _write_raw(raw_dir, {
            **JSON_SHAPED_RECORD, "declaration_id": "DEC-DUP1",
            "patent_number": "EP9999999", "specification_number": "TS 38.331",
        })
        _write_raw(raw_dir, {
            **JSON_SHAPED_RECORD, "declaration_id": "DEC-DUP2",
            "patent_number": "EP9999999", "specification_number": "TS 38.331",
        })

        body = client.post("/validate").json()
        assert body["records_read"] == 4
        assert body["records_valid"] == 2
        assert body["records_rejected"] == 1
        assert body["records_skipped_as_duplicate"] == 1


# ---------------------------------------------------------------------------
# 9. Audit logging
# ---------------------------------------------------------------------------

class TestAuditLogging:
    def test_deduplication_writes_an_audit_entry(self, client_and_module, raw_dir: Path, log_file: Path) -> None:
        client, _m = client_and_module
        _write_raw(raw_dir, {
            **JSON_SHAPED_RECORD, "declaration_id": "DEC-A",
            "patent_number": "EP5555555", "specification_number": "TS 38.331",
        })
        _write_raw(raw_dir, {
            **JSON_SHAPED_RECORD, "declaration_id": "DEC-B",
            "patent_number": "EP5555555", "specification_number": "TS 38.331",
        })

        client.post("/validate")

        entries = [json.loads(ln) for ln in log_file.read_text().splitlines() if ln.strip()]
        events = [e["event"] for e in entries]
        assert "record_deduplicated" in events
        assert "validation_completed" in events


# ---------------------------------------------------------------------------
# 10. GET /status -- DB dependent, best-effort
# ---------------------------------------------------------------------------

class TestStatusEndpoint:
    def test_reports_local_counts_before_any_run(
        self, raw_dir: Path, processed_dir: Path, log_file: Path, schema_path: Path
    ) -> None:
        client, _m = _build_client(
            raw_dir, processed_dir, log_file, schema_path,
            database_url="postgresql://bad:bad@127.0.0.1:1/nodb",
        )
        body = client.get("/status").json()
        assert body["raw_records"] == 0
        assert body["processed_records"] == 0

    def test_reports_unavailable_message_when_db_unreachable(
        self, raw_dir: Path, processed_dir: Path, log_file: Path, schema_path: Path
    ) -> None:
        client, _m = _build_client(
            raw_dir, processed_dir, log_file, schema_path,
            database_url="postgresql://bad:bad@127.0.0.1:1/nodb",
        )
        body = client.get("/status").json()
        assert "unavailable" in str(body["postgres_records"])
