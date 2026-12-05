"""Recorded companyconcept responses for the read-only share-structure coverage measurement."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable, Protocol

import httpx

from eqi.config import load_settings
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.share_facts import Fact, decode

CONCEPT_URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/{taxonomy}/{tag}.json"
INDEX_FILE = "index.json"
CAPTURE_RATE_PER_SEC = 8
Respond = Callable[[str], "tuple[int, bytes]"]


class Limiter(Protocol):
    """The acquire method Captor waits on between requests."""

    def acquire(self, tokens: float = 1.0) -> None: ...


class CoverageFetchError(ValueError):
    """A companyconcept request failed for a reason other than absence."""

    def __init__(self, url: str, status: int | None, reason: str) -> None:
        super().__init__(f"{reason} (HTTP {status}) for {url}")
        self.url = url
        self.status = status
        self.reason = reason


def concept_url(cik: str, concept: str) -> str:
    taxonomy, tag = concept.split(":", 1)
    return CONCEPT_URL.format(cik=cik, taxonomy=taxonomy, tag=tag)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def headers(user_agent: str) -> dict[str, str]:
    """The headers SecClient.fetch_json sends."""
    return {"User-Agent": user_agent, "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate"}


def recording_fetcher(cik: str, concept: str, respond: Respond) -> tuple[Fact, ...]:
    """Decode one companyconcept response: only an HTTP 200 is decoded and a 404 is absence."""
    url = concept_url(cik, concept)
    status, body = respond(url)
    if status == 404:
        return ()
    if status != 200:
        raise CoverageFetchError(url, status, "unexpected status")
    try:
        payload = json.loads(body, parse_float=Decimal)
        if not isinstance(payload, dict):
            raise ValueError("not an object")
        return decode(cik, concept, payload)
    except ValueError as exc:
        raise CoverageFetchError(url, status, "malformed companyconcept body") from exc


class Recordings:
    """On-disk index {url: {status, body_file, sha256}} beside the raw body files."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._index_path = directory / INDEX_FILE
        self._index: dict[str, tuple[int, str, str]] = {}
        if self._index_path.exists():
            for url, entry in json.loads(self._index_path.read_text()).items():
                self._index[url] = (int(entry["status"]), str(entry["body_file"]),
                                    str(entry["sha256"]))

    def __len__(self) -> int:
        return len(self._index)

    def lookup(self, url: str) -> tuple[int, bytes] | None:
        entry = self._index.get(url)
        if entry is None:
            return None
        status, body_file, digest = entry
        body = (self._directory / body_file).read_bytes()
        if sha256(body) != digest:
            raise CoverageFetchError(url, status, "body differs from its recorded hash")
        return status, body

    def record(self, url: str, status: int, body: bytes) -> None:
        """Store the raw body, its status and its hash before anything is decoded."""
        self._directory.mkdir(parents=True, exist_ok=True)
        digest = sha256(body)
        (self._directory / f"{digest}.body").write_bytes(body)
        self._index[url] = (status, f"{digest}.body", digest)
        index = {url: {"status": status, "body_file": body_file, "sha256": digest}
                 for url, (status, body_file, digest) in self._index.items()}
        self._index_path.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")


class Replayer:
    """Answers every URL from an existing recording directory and never touches the network."""

    def __init__(self, directory: Path) -> None:
        self._recordings = Recordings(directory)

    def response(self, url: str) -> tuple[int, bytes]:
        recorded = self._recordings.lookup(url)
        if recorded is None:
            raise CoverageFetchError(url, None, "not recorded")
        return recorded


class Captor:
    """Fetches each URL once with SecClient's headers and timeout, recording the raw response."""

    def __init__(self, directory: Path, *, user_agent: str, timeout: float,
                 transport: Callable[..., httpx.Response] | None = None,
                 limiter: Limiter | None = None) -> None:
        self._recordings = Recordings(directory)
        self._user_agent = user_agent
        self._timeout = timeout
        self._transport = transport or httpx.get
        self._limiter = limiter

    def response(self, url: str) -> tuple[int, bytes]:
        recorded = self._recordings.lookup(url)
        if recorded is not None:
            return recorded
        if self._limiter is not None:
            self._limiter.acquire()
        try:
            reply = self._transport(url, headers=headers(self._user_agent), timeout=self._timeout)
        except httpx.HTTPError as exc:
            raise CoverageFetchError(url, None, f"transport {type(exc).__name__}") from exc
        self._recordings.record(url, reply.status_code, reply.content)
        return reply.status_code, reply.content


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class MeteredResponder:
    """Records the acquisition interval and the request count of one run."""

    def __init__(self, responder: "Respond") -> None:
        self._responder = responder
        self.requests = 0
        self.started: datetime | None = None
        self.finished: datetime | None = None

    def response(self, url: str) -> tuple[int, bytes]:
        self.started = self.started or datetime.now(timezone.utc)
        try:
            self.requests += 1
            return self._responder(url)
        finally:
            self.finished = datetime.now(timezone.utc)


def build_responder(recordings: Path | None, capture: Path | None) -> MeteredResponder:
    """Replay an existing recording directory, or capture into one at 8 requests per second."""
    if recordings is not None:
        return MeteredResponder(Replayer(recordings).response)
    if capture is None:
        raise ValueError("one of --recordings or --capture is required")
    capture.mkdir(parents=True, exist_ok=True)
    settings = load_settings()
    captor = Captor(capture, user_agent=settings.sec_user_agent,
                    timeout=settings.sec_timeout_seconds,
                    limiter=TokenBucketRateLimiter(CAPTURE_RATE_PER_SEC))
    return MeteredResponder(captor.response)
