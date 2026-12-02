-- v0.2.1: additive content_hash column on filing_events (Kata apzx wave 1).
-- Metadata-only under SQLite semantics; existing rows backfill lazily at next
-- touch via the dedup gate in CacheStore.insert_filing_event_version.
-- The runtime equivalent runs automatically in
-- CacheStore._migrate_filing_events_content_hash_column_if_needed_on_conn.
BEGIN IMMEDIATE;

ALTER TABLE filing_events ADD COLUMN content_hash TEXT NOT NULL DEFAULT '';

COMMIT;
