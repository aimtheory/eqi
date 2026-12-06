"""Recorded companyconcept responses for the read-only share-structure coverage measurement."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import tempfile
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Protocol

import httpx

from eqi.config import DEFAULT_USER_AGENT
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.share_facts import Fact, FactDecodeError, decode

CONCEPT_URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/{taxonomy}/{tag}.json"
INDEX_FILE = "index.json"
LOCK_FILE = "capture.lock"
CAPTURE_RATE_PER_SEC = 8
# eqi.config.load_settings reads the same default for EQI_SEC_TIMEOUT_SECONDS, as a literal on
# its float(os.getenv(...)) line; config.py exports a constant only for the user agent.
DEFAULT_TIMEOUT_SECONDS = 20.0
FINAL_STATUSES = (200, 404)
MAX_BODY_BYTES = 64 * 1024 * 1024
MAX_INDEX_BYTES = 256 * 1024 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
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


class RecordingIndexError(ValueError):
    """A recording directory cannot be trusted: its index is malformed, or a body the index
    names is missing, unreadable, a symlink, too large, or different from its recorded hash."""


class CaptureLockedError(ValueError):
    """Another capture holds the directory's lock."""

    def __init__(self, lock: Path, reason: str | None) -> None:
        super().__init__(f"another capture holds {lock} ({reason}); "
                         "one capture at a time writes a directory")
        self.lock = lock


class CaptureSettingsError(ValueError):
    """A capture setting read from the environment cannot be used."""

    def __init__(self, name: str, value: str) -> None:
        super().__init__(f"{name}={value!r} is not a finite number greater than 0")
        self.name = name
        self.value = value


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
        if not isinstance(payload, dict) or not isinstance(units := payload.get("units"), dict):
            raise FactDecodeError("companyconcept and its units must be objects")
        for entries in units.values():
            if not isinstance(entries, list):
                raise FactDecodeError("unit entries must be an array")
            for entry in entries:
                if (not isinstance(entry, dict)
                        or not isinstance(entry.get("accn"), str)
                        or not isinstance(entry.get("form"), str)
                        or (entry.get("fy") is not None and type(entry["fy"]) is not int)
                        or (entry.get("fp") is not None and not isinstance(entry["fp"], str))):
                    raise FactDecodeError("malformed companyconcept entry metadata")
        return decode(cik, concept, payload)
    except (ValueError, RecursionError, InvalidOperation) as exc:
        raise CoverageFetchError(url, status, "malformed companyconcept body") from exc


def _read_file(path: Path, limit: int) -> bytes:
    """Read only regular files, rejecting symlinks and enforcing the byte limit."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        if not nofollow and path.is_symlink():
            raise RecordingIndexError(f"{path} is a symlink, which is never read through")
        fd = os.open(path, os.O_RDONLY | nofollow | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise RecordingIndexError(f"{path} is not a regular file")
            if info.st_size > limit:
                raise RecordingIndexError(f"{path} has more than the {limit} bytes allowed")
            with os.fdopen(fd, "rb", buffering=0, closefd=False) as handle:
                data = handle.read(limit + 1)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RecordingIndexError(f"{path} is a symlink, which is never read through") from exc
        raise RecordingIndexError(f"{path} cannot be read ({exc.strerror})") from exc
    if len(data) > limit:
        raise RecordingIndexError(f"{path} has more than the {limit} bytes allowed")
    return data


def _replace_file(path: Path, data: bytes) -> None:
    """Land `data` at `path` whole: a temporary file beside it is written and flushed to disk,
    then renamed over it, so a reader sees the old file or the new one and nothing partial. The
    file takes the read and write bits of its directory."""
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o666 & stat.S_IMODE(os.stat(path.parent).st_mode))
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError:
        Path(temporary).unlink(missing_ok=True)
        raise


def _entry(index_path: Path, url: str, entry: object) -> tuple[int, str]:
    """(status, digest) of one index entry. The body file is derived from the digest and is
    never taken from the entry, which must name exactly that file."""
    where = f"{index_path}, entry for {url}"
    if not isinstance(entry, dict) or set(entry) != {"status", "body_file", "sha256"}:
        raise RecordingIndexError(f"{where}: must be an object with exactly status, body_file "
                                  "and sha256")
    status, body_file, digest = entry["status"], entry["body_file"], entry["sha256"]
    if type(status) is not int:
        raise RecordingIndexError(f"{where}: status is not an integer")
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise RecordingIndexError(f"{where}: sha256 is not 64 lowercase hex characters")
    if body_file != f"{digest}.body":
        raise RecordingIndexError(f"{where}: body_file is not the file its sha256 names")
    return status, digest


class Recordings:
    """On-disk index {url: {status, body_file, sha256}} beside the raw body files. An entry is
    trusted only when its body reads back to the hash the entry names."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._index_path = directory / INDEX_FILE
        self._index: dict[str, tuple[int, str]] = {}
        try:
            self._index = self._load()
        except RecordingIndexError as exc:
            if not isinstance(exc.__cause__, FileNotFoundError):
                raise

    def __len__(self) -> int:
        return len(self._index)

    def _load(self) -> dict[str, tuple[int, str]]:
        """Every entry of a well-formed index; any other index is refused and named."""
        path = self._index_path
        raw = _read_file(path, MAX_INDEX_BYTES)
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise RecordingIndexError(f"{path} is not valid JSON ({exc})") from exc
        if not isinstance(document, dict):
            raise RecordingIndexError(
                f"{path} must hold a JSON object, not {type(document).__name__}")
        return {url: _entry(path, url, entry) for url, entry in document.items()}

    def entry(self, url: str) -> tuple[int, str] | None:
        """The (status, digest) recorded for `url`, or None."""
        return self._index.get(url)

    def body(self, digest: str) -> bytes:
        """The body filed under `digest`; it must read back to that hash."""
        path = self._directory / f"{digest}.body"
        data = _read_file(path, MAX_BODY_BYTES)
        if sha256(data) != digest:
            raise RecordingIndexError(f"{path} differs from its recorded hash")
        return data

    def answer(self, url: str) -> tuple[int, bytes] | None:
        """The recorded answer for `url` once its body reads back to its hash. A body that is
        missing, unreadable or altered counts as not recorded, so a capture asks again."""
        entry = self._index.get(url)
        if entry is None:
            return None
        try:
            return entry[0], self.body(entry[1])
        except RecordingIndexError:
            return None

    def record(self, url: str, status: int, body: bytes) -> None:
        """Store the raw body, then the index entry; each lands whole or not at all."""
        self._directory.mkdir(parents=True, exist_ok=True)
        digest = sha256(body)
        updated = {**self._index, url: (status, digest)}
        document = {url: {"status": status, "body_file": f"{digest}.body", "sha256": digest}
                    for url, (status, digest) in updated.items()}
        encoded = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
        if len(encoded) > MAX_INDEX_BYTES:
            raise RecordingIndexError(f"{self._index_path} would exceed {MAX_INDEX_BYTES} bytes")
        _replace_file(self._directory / f"{digest}.body", body)
        _replace_file(self._index_path, encoded)
        self._index = updated


class Replayer:
    """Answers every URL from an existing recording directory and never touches the network."""

    def __init__(self, directory: Path) -> None:
        self._recordings = Recordings(directory)

    def response(self, url: str) -> tuple[int, bytes]:
        entry = self._recordings.entry(url)
        if entry is None:
            raise CoverageFetchError(url, None, "not recorded")
        try:
            return entry[0], self._recordings.body(entry[1])
        except RecordingIndexError as exc:
            raise CoverageFetchError(url, entry[0], f"recorded body is unusable: {exc}") from exc


class _CaptureLock:
    """The exclusive advisory lock a capture holds on its directory. The kernel drops it with
    the process, so a crash leaves no stale lock."""

    def __init__(self, path: Path) -> None:
        self._fd: int | None = None
        self._fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o644)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.release()
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise
            raise CaptureLockedError(path, exc.strerror) from exc

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        """Drop the lock; closing the process drops it too."""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __del__(self) -> None:
        self.release()


class Captor:
    """Fetches each URL once with SecClient's headers and timeout, keeps only its final
    answer, and holds the directory's capture lock while it lives."""

    def __init__(self, directory: Path, *, user_agent: str, timeout: float,
                 transport: Callable[..., httpx.Response] | None = None,
                 limiter: Limiter | None = None) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._lock = _CaptureLock(directory / LOCK_FILE)
        try:
            self._recordings = Recordings(directory)
        except RecordingIndexError:
            self._lock.release()
            raise
        self._user_agent = user_agent
        self._timeout = timeout
        self._transport = transport or httpx.get
        self._limiter = limiter

    def response(self, url: str) -> tuple[int, bytes]:
        if not self._lock.held:
            raise CoverageFetchError(url, None, "capture is closed")
        answer = self._recordings.answer(url)
        if answer is not None and answer[0] in FINAL_STATUSES:
            return answer
        if self._limiter is not None:
            self._limiter.acquire()
        try:
            reply = self._transport(url, headers=headers(self._user_agent), timeout=self._timeout)
        except httpx.HTTPError as exc:
            raise CoverageFetchError(url, None, f"transport {type(exc).__name__}") from exc
        if reply.status_code not in FINAL_STATUSES:
            raise CoverageFetchError(url, reply.status_code, "unexpected status")
        if len(reply.content) > MAX_BODY_BYTES:
            raise CoverageFetchError(url, reply.status_code,
                                     f"body over the {MAX_BODY_BYTES} byte cap")
        self._recordings.record(url, reply.status_code, reply.content)
        return reply.status_code, reply.content

    def close(self) -> None:
        """Release the capture lock."""
        self._lock.release()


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


def capture_settings() -> tuple[str, float]:
    """The user agent and timeout a capture sends, read from EQI_SEC_USER_AGENT and
    EQI_SEC_TIMEOUT_SECONDS alone, with the defaults eqi.config documents. Nothing else is read
    and no directory is created."""
    user_agent = os.environ.get("EQI_SEC_USER_AGENT", DEFAULT_USER_AGENT)
    raw = os.environ.get("EQI_SEC_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))
    try:
        timeout = float(raw)
    except ValueError as exc:
        raise CaptureSettingsError("EQI_SEC_TIMEOUT_SECONDS", raw) from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise CaptureSettingsError("EQI_SEC_TIMEOUT_SECONDS", raw)
    return user_agent, timeout


def build_responder(recordings: Path | None, capture: Path | None) -> MeteredResponder:
    """Replay an existing recording directory, or capture into one at 8 requests per second."""
    if recordings is not None:
        return MeteredResponder(Replayer(recordings).response)
    if capture is None:
        raise ValueError("one of --recordings or --capture is required")
    user_agent, timeout = capture_settings()
    captor = Captor(capture, user_agent=user_agent, timeout=timeout,
                    limiter=TokenBucketRateLimiter(CAPTURE_RATE_PER_SEC))
    return MeteredResponder(captor.response)
