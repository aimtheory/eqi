# EQI Storage and Retention Policy

## Overview

This document defines the storage lifecycle for SEC filing documents cached by EQI.

## Tiers

| Tier | Age | Storage | Compression | Access Pattern |
|------|-----|---------|-------------|----------------|
| **Hot** | 0-30 days | Local PVC/SSD | None | Immediate |
| **Warm** | 30-365 days | Local PVC | gzip | Within minutes |
| **Cold** | > 365 days | S3/Object storage | gzip | On-demand restore |

## Cleanup Rules

1. **Documents older than 365 days** are candidates for deletion
2. **Grace period**: 30-day soft-delete before permanent removal
3. **Compressed documents** in warm tier are kept unless storage budget exceeded
4. **Audit trail**: all deletions logged with reason and timestamp

## Storage Budget

- Default: no limit
- When budget is set, cleanup prioritizes oldest documents first
- Alert at 80% of budget

## Deduplication

- Identical exhibits across filings are stored once
- SHA-256 hash used for deduplication key

## Audit Trail

```json
{
  "deleted_at": "2026-04-26T17:45:00Z",
  "accession": "000-26-000001",
  "reason": "retention_policy",
  "age_days": 400,
  "size_bytes": 1024000
}
```

## Recovery

- Soft-deleted documents recoverable for 30 days
- Cold tier documents restorable from S3
