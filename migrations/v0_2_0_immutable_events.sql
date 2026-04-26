BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS filing_events_v0_2_0 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    accession TEXT NOT NULL,
    cik TEXT NOT NULL,
    ticker TEXT,
    form_type TEXT NOT NULL,
    filed_date TEXT,
    updated_at TEXT,
    index_url TEXT,
    company_name TEXT,
    title TEXT,
    discovered_at INTEGER NOT NULL,
    shares_outstanding REAL,
    shares_authorized REAL,
    as_of_date TEXT,
    tag_used_outstanding TEXT,
    tag_used_authorized TEXT,
    extracted_facts_json TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    effective_from INTEGER NOT NULL,
    effective_until INTEGER,
    superseded_by INTEGER,
    UNIQUE(accession, version)
);

INSERT INTO filing_events_v0_2_0 (
    id,
    accession,
    cik,
    ticker,
    form_type,
    filed_date,
    updated_at,
    index_url,
    company_name,
    title,
    discovered_at,
    shares_outstanding,
    shares_authorized,
    as_of_date,
    tag_used_outstanding,
    tag_used_authorized,
    extracted_facts_json,
    version,
    effective_from,
    effective_until,
    superseded_by
)
SELECT
    id,
    accession,
    cik,
    ticker,
    form_type,
    filed_date,
    updated_at,
    index_url,
    company_name,
    title,
    discovered_at,
    shares_outstanding,
    shares_authorized,
    as_of_date,
    tag_used_outstanding,
    tag_used_authorized,
    NULL,
    COALESCE(version, 1),
    COALESCE(effective_from, discovered_at),
    effective_until,
    superseded_by
FROM filing_events
WHERE NOT EXISTS (
    SELECT 1
    FROM filing_events_v0_2_0 v
    WHERE v.id = filing_events.id
);

DROP TABLE IF EXISTS filing_events;
ALTER TABLE filing_events_v0_2_0 RENAME TO filing_events;

CREATE INDEX IF NOT EXISTS idx_filing_events_discovered_at ON filing_events(discovered_at DESC);
CREATE INDEX IF NOT EXISTS idx_filing_events_ticker ON filing_events(ticker);
CREATE INDEX IF NOT EXISTS idx_filing_events_pit ON filing_events(cik, effective_from, effective_until);

COMMIT;
