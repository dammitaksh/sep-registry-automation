"""Shared pytest fixtures for the validation unit test suite.

All fixtures are offline -- no Docker, no PostgreSQL, no network required.
Filesystem ops use pytest's tmp_path so every test runs in isolation.

Two record shapes are provided because validation has to treat both
identically -- see test_validation.py's TestSourceFormatParity:

- JSON_SHAPED_RECORD: the full field set a bundled JSON fixture carries
  (services/ingestion/fixtures/*.json) -- patent_title, inventors, cpc_codes,
  family_members, etc. all present.
- CSV_SHAPED_RECORD: exactly the sparse field set parse_etsi_csv() actually
  produces (services/ingestion/main.py) -- no patent_title/abstract/
  inventors/cpc_codes/family_members/release_version/*_date fields beyond
  declaration_date+publication_date. Everything else falls back to
  SEPRecord's Pydantic defaults.

Both are valid, complete inputs to the raw zone -- ingestion writes both
shapes as plain {declaration_id}.json files, and validation reads
RAW_DATA_PATH/*.json without knowing or caring which shape it's looking at.
"""

from pathlib import Path

import pytest

JSON_SHAPED_RECORD = {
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

CSV_SHAPED_RECORD = {
    "declaration_id": "ETSI-90001",
    "patent_number": "EP3789012B1",
    "declarant_company": "Huawei Technologies Co. Ltd.",
    "declarant_company_id": "HUA-014",
    "standard_project": "3GPP",
    "specification_number": "TS 38.212",
    "licensing_terms": "FRAND",
    "declaration_date": "2024-06-11",
    "publication_date": "2024-06-14",
    "source_url": "https://ipr.etsi.org/declaration/90001",
    "source_file": "ISLD-export.csv",
}


@pytest.fixture()
def raw_dir(tmp_path: Path) -> Path:
    d = tmp_path / "raw"
    d.mkdir()
    return d


@pytest.fixture()
def processed_dir(tmp_path: Path) -> Path:
    d = tmp_path / "processed"
    d.mkdir()
    return d


@pytest.fixture()
def log_file(tmp_path: Path) -> Path:
    return tmp_path / "logs" / "validation_audit.log"


@pytest.fixture()
def schema_path(tmp_path: Path) -> Path:
    """A real, readable file for /health's schema_readable check."""
    p = tmp_path / "data_schema.md"
    p.write_text("# schema", encoding="utf-8")
    return p
