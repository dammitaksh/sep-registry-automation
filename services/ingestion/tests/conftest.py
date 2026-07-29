"""Shared pytest fixtures for the ingestion unit test suite.

All fixtures are offline — no Docker, no PostgreSQL, no network required.
Filesystem ops use pytest's tmp_path so every test runs in isolation.
"""

import json
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Fixture data matching the real etsi_isld_sample.json records
# ---------------------------------------------------------------------------

VALID_RECORD_1 = {
    "declaration_id": "DEC-2026-0001",
    "patent_number": "EP3991201B1",
    "patent_family_id": "INPADOC-74829301",
    "declarant_company": "Nokia Technologies Oy",
    "declarant_company_id": "IPR-COMP-0042",
    "standard_project": "3GPP",
    "specification_number": "TS 38.331",
    "release_version": "Release 17",
    "licensing_terms": "FRAND",
    "declaration_date": "2024-03-14",
    "publication_date": "2024-04-02",
    "patent_filing_date": "2019-08-21",
    "patent_grant_date": "2023-11-08",
    "status": "active",
    "normalization_status": "normalized",
    "patent_legal_status": "granted",
    "patent_title": "Radio Resource Control Connection Re-establishment for 5G NR Handover",
    "inventors": ["Mikko Virtanen", "Anna Koskinen"],
    "cpc_codes": ["H04W36/00", "H04W76/19"],
    "family_members": ["EP3991201B1", "US11470532B2", "CN114554546A"],
    "source_url": "https://ipr.etsi.org/declaration/DEC-2026-0001",
    "source_file": "etsi_isld_sample.json",
}

VALID_RECORD_2 = {
    "declaration_id": "DEC-2026-0002",
    "patent_number": "EP3512345A1",
    "declarant_company": "Telefonaktiebolaget LM Ericsson",
    "standard_project": "3GPP",
    "specification_number": "TS 36.213",
    "licensing_terms": "FRAND",
    "declaration_date": "2023-09-30",
    "status": "active",
    "source_file": "etsi_isld_sample.json",
}

# Intentionally missing declaration_id — tests the failed-record path
INVALID_RECORD_NO_ID = {
    "patent_number": "EP9999999X1",
    "declarant_company": "Unknown Holdings Ltd",
    "standard_project": "3GPP",
}


@pytest.fixture()
def fixture_dir(tmp_path: Path) -> Path:
    """Temp fixture directory with 2 valid records + 1 record without declaration_id."""
    fdir = tmp_path / "fixtures"
    fdir.mkdir()
    # Two valid records in one file
    (fdir / "sample.json").write_text(
        json.dumps([VALID_RECORD_1, VALID_RECORD_2]), encoding="utf-8"
    )
    # One invalid record (missing declaration_id) in a second file
    (fdir / "bad.json").write_text(
        json.dumps([INVALID_RECORD_NO_ID]), encoding="utf-8"
    )
    return fdir


@pytest.fixture()
def single_record_fixture_dir(tmp_path: Path) -> Path:
    """Temp fixture directory with exactly one valid record."""
    fdir = tmp_path / "fixtures_single"
    fdir.mkdir()
    (fdir / "one.json").write_text(json.dumps(VALID_RECORD_1), encoding="utf-8")
    return fdir


@pytest.fixture()
def empty_fixture_dir(tmp_path: Path) -> Path:
    """Temp fixture directory that exists but contains no JSON files."""
    fdir = tmp_path / "fixtures_empty"
    fdir.mkdir()
    return fdir


@pytest.fixture()
def raw_dir(tmp_path: Path) -> Path:
    """Temp raw output directory (starts empty)."""
    rdir = tmp_path / "raw"
    rdir.mkdir()
    return rdir


@pytest.fixture()
def log_file(tmp_path: Path) -> Path:
    """Temp path for the audit log file."""
    return tmp_path / "logs" / "ingestion_audit.log"
