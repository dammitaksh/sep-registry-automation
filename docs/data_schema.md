# SEP Data Schema Definition

## Overview

This document defines the canonical data schema for SEP (Standard Essential Patent) records as they flow through the pipeline. The schema is designed to accommodate data from all identified sources (ETSI IPR, EPO, USPTO, 3GPP) and support the full lifecycle from ingestion to search.

---

## 1. Canonical SEP Record Schema

### Python Dataclass

```python
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional


@dataclass
class SEPRecord:
    """Canonical schema for a Standard Essential Patent record."""

    # --- Core Identifiers ---
    declaration_id: str              # ETSI IPRD_ID (primary key from source)
    patent_number: str               # Patent/application number (normalized if possible)
    patent_family_id: Optional[str] = None  # EPO INPADOC family ID

    # --- Declarant Information ---
    declarant_company: str = ""      # Legal name (COMP_LEGAL_NAME)
    declarant_company_id: Optional[str] = None  # IPR_COMP_ID

    # --- Standard Reference ---
    standard_project: str = ""       # e.g., "3GPP", "DECT", "oneM2M", "CYBER"
    specification_number: Optional[str] = None  # e.g., "TS 38.211"
    specification_series: Optional[int] = None  # e.g., 38 (derived from spec number)
    technology_generation: Optional[str] = None  # "2G" / "3G" / "4G" / "5G" (derived)

    # --- Release & Version ---
    release_version: Optional[str] = None  # e.g., "Release 17" (derived from spec version)

    # --- Licensing ---
    licensing_terms: str = "FRAND"   # "FRAND" / "FRAND-RF" / "Other" / "Unknown"

    # --- Dates ---
    declaration_date: Optional[date] = None    # IPRD_SIGNATURE_DATE
    publication_date: Optional[date] = None    # Reflected Date (when made public)
    patent_filing_date: Optional[date] = None  # From EPO/USPTO (enrichment)
    patent_grant_date: Optional[date] = None   # From EPO/USPTO (enrichment)

    # --- Status & Quality ---
    status: str = "active"           # active / withdrawn / superseded
    normalization_status: str = "un-normalized"  # normalized / un-normalized
    is_overdeclaration: bool = False  # Flag: declared against multiple unrelated specs
    patent_legal_status: Optional[str] = None   # granted / pending / lapsed / expired

    # --- Enrichment Data ---
    patent_title: Optional[str] = None        # From EPO/USPTO
    patent_abstract: Optional[str] = None     # From EPO/USPTO
    inventors: list[str] = field(default_factory=list)  # From EPO/USPTO
    cpc_codes: list[str] = field(default_factory=list)  # CPC classification codes
    family_members: list[str] = field(default_factory=list)  # Patent family member numbers

    # --- Provenance ---
    source_url: Optional[str] = None  # Link back to ETSI/EPO record
    source_file: Optional[str] = None  # Which CSV file this came from
    pipeline_version: Optional[str] = None  # DVC commit hash of the pipeline run
    created_at: datetime = field(default_factory=datetime.utcnow)
    updated_at: datetime = field(default_factory=datetime.utcnow)
```

---

## 2. PostgreSQL Table Definition

```sql
-- SEP Registry: Core records table
CREATE TABLE IF NOT EXISTS sep_records (
    -- Primary key
    id                    SERIAL PRIMARY KEY,

    -- Core Identifiers
    declaration_id        VARCHAR(50) NOT NULL UNIQUE,
    patent_number         VARCHAR(50) NOT NULL,
    patent_family_id      VARCHAR(50),

    -- Declarant Information
    declarant_company     VARCHAR(255) NOT NULL,
    declarant_company_id  VARCHAR(50),

    -- Standard Reference
    standard_project      VARCHAR(50) NOT NULL DEFAULT '3GPP',
    specification_number  VARCHAR(50),
    specification_series  INTEGER,
    technology_generation VARCHAR(10),

    -- Release & Version
    release_version       VARCHAR(50),

    -- Licensing
    licensing_terms       VARCHAR(20) NOT NULL DEFAULT 'FRAND',

    -- Dates
    declaration_date      DATE,
    publication_date      DATE,
    patent_filing_date    DATE,
    patent_grant_date     DATE,

    -- Status & Quality
    status                VARCHAR(20) NOT NULL DEFAULT 'active',
    normalization_status  VARCHAR(20) NOT NULL DEFAULT 'un-normalized',
    is_overdeclaration    BOOLEAN NOT NULL DEFAULT FALSE,
    patent_legal_status   VARCHAR(20),

    -- Enrichment Data
    patent_title          TEXT,
    patent_abstract       TEXT,
    inventors             TEXT[],
    cpc_codes             TEXT[],
    family_members        TEXT[],

    -- Provenance
    source_url            TEXT,
    source_file           VARCHAR(255),
    pipeline_version      VARCHAR(50),
    created_at            TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMP NOT NULL DEFAULT NOW(),

    -- Deduplication constraint
    CONSTRAINT uq_patent_spec UNIQUE (patent_number, specification_number)
);

-- Indexes for common query patterns
CREATE INDEX idx_sep_declarant ON sep_records (declarant_company);
CREATE INDEX idx_sep_standard ON sep_records (standard_project, specification_number);
CREATE INDEX idx_sep_series ON sep_records (specification_series);
CREATE INDEX idx_sep_generation ON sep_records (technology_generation);
CREATE INDEX idx_sep_release ON sep_records (release_version);
CREATE INDEX idx_sep_status ON sep_records (status);
CREATE INDEX idx_sep_declaration_date ON sep_records (declaration_date DESC);
CREATE INDEX idx_sep_patent_number ON sep_records (patent_number);

-- Full-text search index on patent title and abstract
CREATE INDEX idx_sep_fulltext ON sep_records
    USING GIN (to_tsvector('english', COALESCE(patent_title, '') || ' ' || COALESCE(patent_abstract, '')));

-- Audit trigger: auto-update updated_at
CREATE OR REPLACE FUNCTION update_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_sep_updated_at
    BEFORE UPDATE ON sep_records
    FOR EACH ROW
    EXECUTE FUNCTION update_updated_at();
```

---

## 3. Elasticsearch Index Mapping

```json
{
  "mappings": {
    "properties": {
      "declaration_id":        { "type": "keyword" },
      "patent_number":         { "type": "keyword" },
      "patent_family_id":      { "type": "keyword" },
      "declarant_company":     { "type": "text", "fields": { "raw": { "type": "keyword" } } },
      "declarant_company_id":  { "type": "keyword" },
      "standard_project":      { "type": "keyword" },
      "specification_number":  { "type": "keyword" },
      "specification_series":  { "type": "integer" },
      "technology_generation": { "type": "keyword" },
      "release_version":       { "type": "keyword" },
      "licensing_terms":       { "type": "keyword" },
      "declaration_date":      { "type": "date" },
      "publication_date":      { "type": "date" },
      "patent_filing_date":    { "type": "date" },
      "patent_grant_date":     { "type": "date" },
      "status":                { "type": "keyword" },
      "normalization_status":  { "type": "keyword" },
      "is_overdeclaration":    { "type": "boolean" },
      "patent_legal_status":   { "type": "keyword" },
      "patent_title":          { "type": "text", "analyzer": "english" },
      "patent_abstract":       { "type": "text", "analyzer": "english" },
      "inventors":             { "type": "text" },
      "cpc_codes":             { "type": "keyword" },
      "family_members":        { "type": "keyword" },
      "source_url":            { "type": "keyword", "index": false },
      "pipeline_version":      { "type": "keyword" },
      "created_at":            { "type": "date" },
      "updated_at":            { "type": "date" }
    }
  },
  "settings": {
    "number_of_shards": 1,
    "number_of_replicas": 0
  }
}
```

---

## 4. Field Derivation Rules

| Derived Field | Source | Logic |
|---|---|---|
| `specification_series` | `specification_number` | Extract first 2 digits: `TS 38.211` → `38` |
| `technology_generation` | `specification_series` | `25.xxx` → 3G, `36.xxx` → 4G, `38.xxx` → 5G |
| `release_version` | Spec version string | First digit of `V17.6.0` → Release 17 |
| `is_overdeclaration` | Analysis | Same `patent_number` declared against specs in different series |
| `normalization_status` | ETSI data | `normalized` if patent matched in EPO Espacenet |

---

## 5. Data Volume Estimates

| Metric | Estimate |
|---|---|
| Total ETSI declarations | ~300,000+ records |
| Unique patent families | ~60,000-80,000 |
| Unique declaring companies | ~150-200 |
| New declarations per month | ~1,000-3,000 |
| Average record size (JSON) | ~2-4 KB |
| Full dataset (uncompressed) | ~500 MB - 1 GB |
