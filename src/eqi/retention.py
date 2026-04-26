from __future__ import annotations

import gzip
import json
import logging
import time
from pathlib import Path
from typing import Any

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.dilution_schema import DilutionSchema

LOGGER = logging.getLogger(__name__)


class RetentionPolicy:
    def __init__(self, cache: CacheStore, schema: DilutionSchema, settings: Settings) -> None:
        self._cache = cache
        self._schema = schema
        self._settings = settings

    def run_cleanup(self) -> dict[str, Any]:
        """Run full retention cleanup cycle."""
        now = int(time.time())
        max_age = self._settings.retention_warm_days * 86400
        grace = self._settings.retention_grace_days * 86400
        threshold = now - max_age
        grace_threshold = now - grace

        # Find old documents
        old_docs = self._cache.list_filing_documents_older_than(threshold)

        deleted = 0
        compressed = 0
        space_saved = 0

        for doc in old_docs:
            accession = doc["accession"]
            text_path = doc.get("text_path")
            raw_path = doc.get("raw_path")
            fetched_at = doc.get("fetched_at", 0)
            size_bytes = doc.get("size_bytes", 0)

            # Check if in grace period (already soft-deleted)
            if fetched_at < threshold - grace:
                # Permanent deletion
                self._delete_document(accession, text_path, raw_path)
                deleted += 1
                space_saved += size_bytes
            elif fetched_at < threshold:
                # Soft-delete: mark for deletion
                self._soft_delete_document(accession)

            # Compress warm documents
            if self._settings.compression_enabled and text_path and fetched_at < threshold + grace:
                if self._compress_document(text_path):
                    compressed += 1

        self._audit_cleanup(deleted, compressed, space_saved)

        return {
            "deleted": deleted,
            "compressed": compressed,
            "space_saved_bytes": space_saved,
            "threshold_date": threshold,
        }

    def _delete_document(self, accession: str, text_path: str | None, raw_path: str | None) -> None:
        """Permanently delete document files."""
        for path in [text_path, raw_path]:
            if path:
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError:
                    pass
        LOGGER.info("Deleted document: %s", accession)

    def _soft_delete_document(self, accession: str) -> None:
        """Mark document for deletion (grace period)."""
        self._cache.update_filing_document_status(accession, "pending_deletion")
        LOGGER.info("Soft-deleted document: %s", accession)

    def _compress_document(self, text_path: str) -> bool:
        """Compress a document file. Returns True if compressed."""
        path = Path(text_path)
        if not path.exists() or path.suffix == ".gz":
            return False
        try:
            data = path.read_bytes()
            compressed = gzip.compress(data)
            path.with_suffix(path.suffix + ".gz").write_bytes(compressed)
            path.unlink()
            return True
        except OSError:
            return False

    def _audit_cleanup(self, deleted: int, compressed: int, space_saved: int) -> None:
        """Log cleanup audit entry."""
        entry = {
            "deleted": deleted,
            "compressed": compressed,
            "space_saved_bytes": space_saved,
            "timestamp": int(time.time()),
        }
        LOGGER.info("Retention cleanup: %s", json.dumps(entry))
