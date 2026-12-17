from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import socket
import sqlite3

import httpx
import pytest

from eqi.cache import CacheStore
from eqi.sec_accession_inventory import AccessionInventory, InventoryReceipt, TransportVerdict
from eqi.sec_fact_history import FactHistory
from eqi.sec_facts import FactCoordinates, Observation, StructuredFact
from eqi.sec_recon_inputs import Delivery

FIXTURES = Path(__file__).with_name("fixtures")
X = "0000000000-26-000002"
Y = "0000000000-25-000009"
Z = "0000000000-25-000010"
CIK = "0001234567"
Q_SCOPE = "quarterly:2026:Q1"
Q_LOCATOR = "https://www.sec.gov/Archives/edgar/full-index/2026/QTR1/master.idx"
AS_OF = date(2026, 4, 2)
NOW = datetime(2026, 4, 2, 12, tzinfo=timezone.utc)
DAY = "daily:2026-01-30"
DAILY_LOCATOR = "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR1/master.20260130.idx"
PAGE = f"CIK{CIK}-submissions-001.json"
PAGE_TWO = f"CIK{CIK}-submissions-002.json"


@dataclass(slots=True)
class Clock:
    """Test processing clock, mutable to distinguish retries from deliveries."""

    now: datetime = NOW

    def __call__(self) -> datetime:
        return self.now


@contextmanager
def connection(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path)) as db:
        yield db


def atom_fixture(observation: str, received: datetime = NOW) -> Delivery:
    raw = (FIXTURES / "latest_filings_atom_sample.xml").read_bytes()
    locator = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&output=atom&count=4"
    return Delivery(observation, locator, received, raw, len(raw))


def quarter_fixture(rows: tuple[bytes, ...], observation: str, received: datetime = NOW) -> Delivery:
    raw = (
        b"Description:     Master Index of EDGAR Dissemination Feed\n"
        b"Last Data Received:    Mar 31, 2026\n\n"
        b"CIK|Company Name|Form Type|Date Filed|File Name\n"
        b"---------------------------------------------\n"
        + b"".join(rows)
    )
    return Delivery(observation, Q_LOCATOR, received, raw, len(raw))


def daily_fixture(owner: AccessionInventory, limit: int) -> InventoryReceipt:
    raw = (FIXTURES / "master_idx_sample.txt").read_bytes()
    return owner.ingest_master_index(
        raw, scope=DAY, locator=DAILY_LOCATOR, received_at=NOW,
        transport=TransportVerdict.VERIFIED, declared_size=len(raw), max_rows=limit,
    )


def overlap_atom() -> Delivery:
    issuer = (
        f'<entry><title>4 - Example ({CIK}) (Issuer)</title><category term="4"/>'
        f'<id>urn:tag:sec.gov,2008:accession-number={X}</id>'
        f'<summary>&lt;b&gt;Filed:&lt;/b&gt; 2026-01-30 &lt;b&gt;AccNo:&lt;/b&gt; {X}</summary>'
        '<updated>2026-01-30T01:02:03Z</updated></entry>'
    )
    filed = issuer.replace(f"({CIK}) (Issuer)", "(0007654321) (Filed by)")
    raw = ('<feed xmlns="http://www.w3.org/2005/Atom">' + issuer + filed + issuer + "</feed>").encode()
    locator = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&output=atom&count=3"
    return Delivery("overlap-atom", locator, NOW, raw, len(raw))


def seed_legacy(path: Path, db: sqlite3.Connection) -> None:
    cache = CacheStore(str(path), ticker_mapping={})
    try:
        cache.insert_filing_event_version({
            "accession": "0000000000-26-000001", "cik": CIK, "ticker": "ACME", "form_type": "S-1",
            "filed_date": "2026-01-30", "updated_at": NOW.isoformat(),
            "index_url": "https://example.invalid/filing",
        })
    finally:
        cache.close()
    FactHistory(db, generation="offline-reconciliation").observe(
        StructuredFact(FactCoordinates(
            cik=CIK, accession="0000000000-26-000001", namespace="us-gaap",
            concept="CommonStockSharesOutstanding", unit="shares", period_end=date(2026, 1, 30),
        ), Decimal("100")),
        Observation(scope=f"companyfacts:{CIK}", observed_at=NOW, response_digest="fixture", complete=True),
    )


def legacy_rows(db: sqlite3.Connection) -> tuple[tuple[tuple[object, ...], ...], ...]:
    return tuple(tuple(tuple(row) for row in db.execute(f"SELECT * FROM main.{table} ORDER BY rowid"))
                 for table in ("filing_events", "sec_fact_meta", "sec_fact_contents", "sec_fact_events",
                               "sec_fact_heads", "sec_fact_refresh_heads"))


class FixtureTransport:
    """Test-only deliveries; request/response IDs are recorded without egress."""

    def __init__(self) -> None:
        self.trace: list[tuple[str, str | None]] = []
        envelope = json.loads((FIXTURES / "sec_submissions_old_page.json").read_text(encoding="utf-8"))
        self._values = {
            key: Delivery(
                row["observation_id"], row["locator"], datetime.fromisoformat(row["received_at"]),
                row["payload"].encode(), row["length"],
            )
            for key in ("root", "page", "reread")
            for row in (envelope[key],)
        }

    def take(self, request: str, key: str) -> Delivery:
        if key == "missing":
            value = Delivery(None, self._values["page"].locator, NOW, None, None,
                             status=404, complete=False, failure="missing")
        else:
            value = self._values[key]
        self.trace.append((request, value.observation_id))
        return value


# Deliberate, scoped on-disk corruption for closure's fail-closed readback tests.
CHILD_FAULTS = {
    "page": "DELETE FROM main.sec_recon_members WHERE family='page'",
    "recent": "DELETE FROM main.sec_recon_members WHERE family='recent'",
    "observation": "UPDATE main.sec_recon_observations SET accepted=0 WHERE observation_id='page-one'",
    "page-date": "UPDATE main.sec_recon_members SET metadata=json_set(metadata,'$[1]','2025-06-03') WHERE family='page'",
    "page-window": "UPDATE main.sec_recon_members SET metadata=json_set(metadata,'$[1]','2025-06-03') WHERE family='page'",
    "page-form": "UPDATE main.sec_recon_members SET metadata=json_set(metadata,'$[0]','N-PX/A') WHERE family='page'",
    "page-identity": f"UPDATE main.sec_recon_members SET accession='{Z}' WHERE family='page'",
    "recent-date": "UPDATE main.sec_recon_members SET metadata=json_set(metadata,'$[1]','2026-01-31') WHERE family='recent'",
    "recent-reread": "UPDATE main.sec_recon_members SET metadata=json_set(metadata,'$[1]','2026-01-31') WHERE family='recent'",
    "typed-clock": "SELECT 1",
    "backdated-clock": """UPDATE main.sec_recon_receipts
        SET payload=json_set(payload,'$.received_at','2026-04-02T12:00:00+00:00')
        WHERE final=1 AND family='recent'""",
    "page-attestation-clock": """UPDATE main.sec_recon_observations
        SET attestation=json_set(attestation,'$.received_at','2026-04-02T12:00:00+00:00')
        WHERE observation_id='page-one'""",
}


def other_subject(root: Delivery) -> tuple[str, Delivery]:
    cik = "0002222222"
    assert root.raw is not None
    raw = root.raw.replace(CIK.encode(), cik.encode()).replace(X.encode(), Z.encode())
    return cik, replace(root, observation_id="different-cik", locator=root.locator.replace(CIK, cik),
                        raw=raw, declared_size=len(raw))


def forge_membership_copy(db: sqlite3.Connection, family: str) -> None:
    """Make the digest agree with drift, to test the independent window/reread checks."""
    rows = db.execute(
        "SELECT ordinal,cik,accession,role,metadata FROM main.sec_recon_members WHERE family=? ORDER BY ordinal",
        (family,),
    )
    lines = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows)
    digest = hashlib.sha256(b"sec-recon-ordered-members-v1\n" + lines.encode()).hexdigest()
    db.execute(
        "UPDATE main.sec_recon_receipts SET payload=json_set(payload,'$.membership_sha',?) WHERE final=1 AND family=?",
        (digest, family),
    )


def forbid_egress(patch: pytest.MonkeyPatch) -> None:
    def deny(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network egress attempted from offline integration")

    for target, name in (
        (socket, "getaddrinfo"), (socket, "gethostbyname"), (socket, "create_connection"),
        (socket.socket, "connect"), (socket.socket, "connect_ex"),
        (httpx.Client, "request"), (httpx.AsyncClient, "request"),
    ):
        patch.setattr(target, name, deny)
