"""Typed fixture input, evidence identities, and shared admission rules."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Final, Literal, TypeAlias

POLICY: Final = "sec-source-reconciliation-v1"
MAX_BATCH: Final = 5_000
Role = Literal[
    "index_filer", "submissions_subject", "atom_issuer", "atom_filed_by", "atom_reporting",
    "atom_unspecified",
]
Failure = Literal["missing", "timeout", "transport_error"]
Value: TypeAlias = "str | int | bool | None | tuple[Value, ...] | list[Value] | dict[str, Value]"
Fields: TypeAlias = dict[str, Value]


class Rejected(ValueError):
    """A reason-coded rejected supplied input, not a SQLite fault."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Delivery:
    observation_id: str | None
    locator: str
    received_at: datetime
    raw: bytes | None
    declared_size: int | None
    status: int | None = 200
    complete: bool = True
    ranged: bool = False
    redirected: bool = False
    ambiguous: bool = False
    failure: Failure | None = None


@dataclass(frozen=True, slots=True)
class Admission:
    observation_id: str
    locator: str
    received_at: str
    raw: bytes
    sha: str

    @property
    def size(self) -> int:
        return len(self.raw)


@dataclass(frozen=True, slots=True)
class Member:
    cik: str
    accession: str
    role: Role
    form: str
    filed: str
    name: str | None = None
    document: str | None = None
    path: str | None = None
    updated: str | None = None

    @property
    def key(self) -> tuple[str, str, Role]:
        return self.cik, self.accession, self.role


@dataclass(frozen=True, slots=True)
class Decoded:
    pin: Admission
    version: str
    parsed: int
    members: tuple[Member, ...]
    requested: int | None = None

    @property
    def sha(self) -> str:
        return self.pin.sha

    @property
    def size(self) -> int:
        return self.pin.size

    @property
    def saturated(self) -> bool:
        return self.requested is not None and self.parsed >= self.requested


def utc(value: datetime, reason: str = "observation_time") -> str:
    if value.utcoffset() is None:
        raise Rejected(reason)
    return value.astimezone(timezone.utc).isoformat()


def delivery_evidence(delivery: Delivery, cap: int) -> Fields:
    raw = delivery.raw
    return {
        "observation": delivery.observation_id, "locator": delivery.locator,
        "received_at": delivery.received_at.isoformat() if delivery.received_at.utcoffset() is None
        else utc(delivery.received_at),
        "status": delivery.status, "complete": delivery.complete, "ranged": delivery.ranged,
        "redirected": delivery.redirected, "ambiguous": delivery.ambiguous, "failure": delivery.failure,
        "declared": delivery.declared_size, "actual": len(raw) if raw is not None else None,
        "sha": hashlib.sha256(raw).hexdigest() if raw is not None and len(raw) <= cap else None,
    }


def admit(delivery: Delivery, locator: str, cap: int) -> Admission:
    """Check the supplier's whole-delivery assertion before hashing bytes."""
    if delivery.locator != locator:
        raise Rejected("locator_mismatch")
    received = utc(delivery.received_at)
    raw = delivery.raw
    if raw is not None and len(raw) > cap:
        raise Rejected("byte_limit")
    if delivery.failure is not None:
        raise Rejected(delivery.failure)
    if delivery.status != 200:
        raise Rejected(f"http_{delivery.status}" if delivery.status is not None else "missing")
    if raw is None:
        raise Rejected("missing")
    if not delivery.observation_id:
        raise Rejected("observation_id")
    if not delivery.complete or delivery.ranged or delivery.redirected or delivery.ambiguous:
        raise Rejected("transport_unverified")
    if type(delivery.declared_size) is not int or delivery.declared_size != len(raw):
        raise Rejected("size_mismatch")
    return Admission(delivery.observation_id, locator, received, raw, hashlib.sha256(raw).hexdigest())


def cik10(value: str, reason: str) -> str:
    if not re.fullmatch(r"[0-9]{1,10}", value) or int(value) == 0:
        raise Rejected(reason)
    return value.zfill(10)


def accession_number(value: str, reason: str) -> str:
    if not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", value):
        raise Rejected(reason)
    return value


def iso_day(value: str, reason: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise Rejected(reason)
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise Rejected(reason) from exc


def form_code(value: str, reason: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9]+(?:[-/ ][A-Za-z0-9]+)*", value):
        raise Rejected(reason)
    return value


def add_member(unique: dict[tuple[str, str, Role], Member], member: Member) -> None:
    if unique.setdefault(member.key, member) != member:
        raise Rejected("conflicting_member")


def comparable_metadata(member: Member) -> str:
    return json.dumps((member.form, member.filed, member.name, member.document, member.path, member.updated),
                      separators=(",", ":"), ensure_ascii=True)


MemberRow = tuple[int, str, str, str, str]
StoredRow = tuple[int, str, str, str, str | None, str | None]


class MemberSeal:
    """Versioned digest over ordered keys and exact comparable metadata."""

    def __init__(self) -> None:
        self._hash = hashlib.sha256(b"sec-recon-ordered-members-v1\n")

    def add(self, row: MemberRow) -> None:
        self._hash.update(json.dumps(row, separators=(",", ":"), ensure_ascii=True).encode() + b"\n")

    def digest(self) -> str:
        return self._hash.hexdigest()


def readback_digest(
    rows: Iterable[StoredRow], *, count: int, role: Role,
    window: tuple[str, str] | None = None, reference: tuple[Member, ...] | None = None,
) -> str | None:
    """Verify exact ordinals, work, and optional independent source evidence while hashing."""
    seal = MemberSeal()
    if reference is not None and len(reference) != count:
        return None
    low = high = None
    seen = 0
    for seen, (ordinal, cik, accession, actual_role, metadata, status) in enumerate(rows, 1):
        if seen > count or ordinal != seen or actual_role != role or status != "pending" or metadata is None:
            return None
        if reference is not None:
            expected = reference[seen - 1]
            if (cik, accession, actual_role, metadata) != (*expected.key, comparable_metadata(expected)):
                return None
        if window is not None:
            try:
                filed = iso_day(json.loads(metadata)[1], "row_date")
            except (ValueError, TypeError, IndexError, KeyError):
                return None
            if not window[0] <= filed <= window[1]:
                return None
            low = min(low, filed) if low is not None else filed
            high = max(high, filed) if high is not None else filed
        seal.add((ordinal, cik, accession, actual_role, metadata))
    if seen != count or (window is not None and (low, high) != window):
        return None
    return seal.digest()
