from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
import socket
import sqlite3

import httpx
import pytest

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


def forbid_egress(patch: pytest.MonkeyPatch) -> None:
    def deny(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network egress attempted from offline integration")

    for target, name in (
        (socket, "getaddrinfo"), (socket, "gethostbyname"), (socket, "create_connection"),
        (socket.socket, "connect"), (socket.socket, "connect_ex"),
        (httpx.Client, "request"), (httpx.AsyncClient, "request"),
    ):
        patch.setattr(target, name, deny)
