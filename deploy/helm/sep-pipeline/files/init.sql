-- ============================================================
-- SEP Registry — Database Initialization Script
-- Runs automatically on first PostgreSQL container startup
-- ============================================================

-- ============================================================
-- 1. Main SEP Records Table
-- ============================================================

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


-- ============================================================
-- 2. Performance Indexes
-- ============================================================

CREATE INDEX IF NOT EXISTS idx_sep_declarant ON sep_records (declarant_company);
CREATE INDEX IF NOT EXISTS idx_sep_standard ON sep_records (standard_project, specification_number);
CREATE INDEX IF NOT EXISTS idx_sep_series ON sep_records (specification_series);
CREATE INDEX IF NOT EXISTS idx_sep_generation ON sep_records (technology_generation);
CREATE INDEX IF NOT EXISTS idx_sep_release ON sep_records (release_version);
CREATE INDEX IF NOT EXISTS idx_sep_status ON sep_records (status);
CREATE INDEX IF NOT EXISTS idx_sep_declaration_date ON sep_records (declaration_date DESC);
CREATE INDEX IF NOT EXISTS idx_sep_patent_number ON sep_records (patent_number);

-- Full-text search index on patent title and abstract
CREATE INDEX IF NOT EXISTS idx_sep_fulltext ON sep_records
    USING GIN (to_tsvector('english', COALESCE(patent_title, '') || ' ' || COALESCE(patent_abstract, '')));


-- ============================================================
-- 3. Audit Log Table
-- ============================================================

CREATE TABLE IF NOT EXISTS audit_log (
    id              SERIAL PRIMARY KEY,
    table_name      VARCHAR(50) NOT NULL,
    record_id       INTEGER NOT NULL,
    action          VARCHAR(10) NOT NULL,  -- INSERT, UPDATE, DELETE
    old_values      JSONB,
    new_values      JSONB,
    changed_by      VARCHAR(100) DEFAULT 'pipeline',
    changed_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_table ON audit_log (table_name, record_id);
CREATE INDEX IF NOT EXISTS idx_audit_date ON audit_log (changed_at DESC);


-- ============================================================
-- 4. Pipeline Run Tracking Table
-- ============================================================

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id              SERIAL PRIMARY KEY,
    run_id          VARCHAR(100) NOT NULL UNIQUE,
    started_at      TIMESTAMP NOT NULL DEFAULT NOW(),
    completed_at    TIMESTAMP,
    status          VARCHAR(20) NOT NULL DEFAULT 'running',  -- running, success, failed
    stage           VARCHAR(50),  -- ingestion, validation, enrichment, indexing
    records_input   INTEGER DEFAULT 0,
    records_output  INTEGER DEFAULT 0,
    records_failed  INTEGER DEFAULT 0,
    error_message   TEXT,
    dvc_version     VARCHAR(50),
    metadata        JSONB
);


-- ============================================================
-- 5. Triggers
-- ============================================================

-- Auto-update updated_at on record changes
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

-- Audit log trigger for sep_records
CREATE OR REPLACE FUNCTION log_sep_changes()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO audit_log (table_name, record_id, action, new_values)
        VALUES ('sep_records', NEW.id, 'INSERT', to_jsonb(NEW));
    ELSIF TG_OP = 'UPDATE' THEN
        INSERT INTO audit_log (table_name, record_id, action, old_values, new_values)
        VALUES ('sep_records', NEW.id, 'UPDATE', to_jsonb(OLD), to_jsonb(NEW));
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO audit_log (table_name, record_id, action, old_values)
        VALUES ('sep_records', OLD.id, 'DELETE', to_jsonb(OLD));
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_sep_audit
    AFTER INSERT OR UPDATE OR DELETE ON sep_records
    FOR EACH ROW
    EXECUTE FUNCTION log_sep_changes();


-- ============================================================
-- 6. Confirmation
-- ============================================================

DO $$
BEGIN
    RAISE NOTICE 'SEP Registry database initialized successfully.';
    RAISE NOTICE 'Tables created: sep_records, audit_log, pipeline_runs';
END $$;
