from __future__ import annotations

import gzip
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.dilution_schema import DilutionSchema

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetentionPolicy:
    hot_days: int
    warm_days: int
    grace_days: int
    compression_enabled: bool
    storage_budget_gb: float | None

    @classmethod
    def from_settings(cls, settings: Settings) -> "RetentionPolicy":
        return cls(
            hot_days=int(settings.retention_hot_days),
            warm_days=int(settings.retention_warm_days),
            grace_days=int(settings.retention_grace_days),
            compression_enabled=bool(settings.compression_enabled),
            storage_budget_gb=settings.storage_budget_gb,
        )

    def cleanup_old_documents(self, cache: CacheStore, schema: DilutionSchema, settings: Settings) -> dict[str, Any]:
        now = int(time.time())
        hot_cutoff = now - int(self.hot_days * 86400)
        warm_cutoff = now - int(self.warm_days * 86400)
        grace_cutoff = now - int((self.hot_days + self.grace_days) * 86400)
        docs = cache.list_filing_documents_older_than(hot_cutoff)

        deleted = 0
        soft_deleted = 0
        compressed = 0
        space_saved_bytes = 0

        for doc in docs:
            accession = str(doc.get("accession") or "")
            fetched_at = int(doc.get("fetched_at") or 0)
            status = str(doc.get("status") or "")
            updated_at = int(doc.get("updated_at") or fetched_at or 0)
            raw_path = Path(str(doc.get("raw_path") or "")) if doc.get("raw_path") else None
            text_path = Path(str(doc.get("text_path") or "")) if doc.get("text_path") else None

            if status == "pending_deletion" and updated_at < grace_cutoff:
                for path in (raw_path, text_path):
                    if path and path.exists():
                        space_saved_bytes += path.stat().st_size
                        path.unlink(missing_ok=True)
                if accession:
                    cache.delete_filing_document(accession)
                    audit_deletion(accession, "permanent removal after grace period")
                    deleted += 1
                continue

            if fetched_at < warm_cutoff and status != "pending_deletion":
                cache.update_filing_document_status(accession, "pending_deletion")
                audit_deletion(accession, "soft delete during grace period")
                soft_deleted += 1

            if self.compression_enabled and fetched_at < hot_cutoff:
                for path in (raw_path, text_path):
                    if path and path.exists() and path.suffix != ".gz":
                        saved = _compress_document(path)
                        if saved > 0:
                            compressed += 1
                            space_saved_bytes += saved
                            new_path = path.with_name(path.name + ".gz")
                            if path == raw_path:
                                raw_path = new_path
                            else:
                                text_path = new_path
                cache.update_filing_document_files(
                    accession,
                    raw_path=str(raw_path) if raw_path else None,
                    text_path=str(text_path) if text_path else None,
                )

        _apply_storage_budget(cache, settings)
        return {
            "deleted": deleted,
            "soft_deleted": soft_deleted,
            "compressed": compressed,
            "space_saved_bytes": space_saved_bytes,
        }

    def compress_documents(self, cache: CacheStore, schema: DilutionSchema, settings: Settings) -> dict[str, Any]:
        return self.cleanup_old_documents(cache, schema, settings)


def audit_deletion(accession: str, reason: str) -> None:
    entry = {"accession": accession, "reason": reason, "deleted_at": int(time.time())}
    LOGGER.info("retention deletion: %s", json.dumps(entry, sort_keys=True))


def _compress_document(path: Path) -> int:
    data = path.read_bytes()
    compressed = gzip.compress(data)
    target = path.with_name(path.name + ".gz")
    target.write_bytes(compressed)
    path.unlink(missing_ok=True)
    return max(0, len(data) - len(compressed))


def _apply_storage_budget(cache: CacheStore, settings: Settings) -> None:
    if settings.storage_budget_gb is None:
        return
    budget_bytes = int(settings.storage_budget_gb * (1024**3))
    docs = cache.list_filing_documents()
    total = 0
    for doc in docs:
        for key in ("raw_path", "text_path"):
            value = doc.get(key)
            if not value:
                continue
            path = Path(str(value))
            if path.exists():
                total += path.stat().st_size
    if total <= budget_bytes:
        return
    for doc in sorted(docs, key=lambda row: int(row.get("fetched_at") or 0)):
        accession = str(doc.get("accession") or "")
        if not accession:
            continue
        if total <= budget_bytes:
            break
        for key in ("raw_path", "text_path"):
            value = doc.get(key)
            if not value:
                continue
            path = Path(str(value))
            if path.exists():
                total -= path.stat().st_size
                path.unlink(missing_ok=True)
        cache.delete_filing_document(accession)
        audit_deletion(accession, "storage budget enforcement")


def cleanup_old_documents(cache: CacheStore, schema: DilutionSchema, settings: Settings) -> dict[str, Any]:
    return RetentionPolicy.from_settings(settings).cleanup_old_documents(cache, schema, settings)


def compress_documents(cache: CacheStore, schema: DilutionSchema, settings: Settings) -> dict[str, Any]:
    return RetentionPolicy.from_settings(settings).compress_documents(cache, schema, settings)
