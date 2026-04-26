# Storage and Retention Policy for Cached Filing Documents

## Tiers

- **Hot (SSD):** filings from the last 30 days.
- **Warm (PVC):** filings from 30 to 365 days.
- **Cold (S3/object storage):** filings older than 365 days.

## Rules

- Warm and cold tiers are compressed with gzip.
- Identical exhibits should be deduplicated across filings when possible.
- Deletions must be audited with accession, reason, and timestamp.
- Soft-delete before permanent removal uses a 30-day grace period.

## Operational behavior

- The cleanup job removes expired cached documents.
- Soft-deleted documents remain available during the grace window.
- Permanent deletion removes document files and the cache record.
- Storage budget enforcement may remove the oldest cached documents first.
