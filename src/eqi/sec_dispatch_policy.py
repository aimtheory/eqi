"""In-memory SEC dispatch decisions for finite offline fixtures only."""

import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from enum import Enum
from typing import Final

_SECOND: Final = 1_000_000_000
_GAP: Final = 130_000_000
_MAX_NS: Final = (1 << 63) - 1


class Lane(str, Enum):
    LIVE = "live"
    DEMAND = "demand"
    RECOVERY = "recovery"


class Principal(str, Enum):
    ATOM = "atom"
    SUSPENSIONS = "suspensions"
    DEMAND = "demand"
    RECOVERY = "recovery"


class State(str, Enum):
    QUEUED = "queued"
    ACTIVE = "active"
    FINISHED = "finished"
    UNCERTAIN = "uncertain"
    EXPIRED = "expired"
    INVALID = "invalid"
    DENIED = "denied"
    FULL = "full"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"


_LANES: Final = {
    Lane.LIVE: (Principal.ATOM, Principal.SUSPENSIONS),
    Lane.DEMAND: (Principal.DEMAND,),
    Lane.RECOVERY: (Principal.RECOVERY,),
}
_CYCLE: Final = (Lane.LIVE,) * 4 + (Lane.DEMAND,) * 2 + (Lane.RECOVERY,)
_CAPACITY: Final = {
    Principal.ATOM: 4,
    Principal.SUSPENSIONS: 4,
    Principal.DEMAND: 16,
    Principal.RECOVERY: 32,
}


@dataclass(frozen=True, slots=True)
class Request:
    key: str
    principal: Principal
    lane: Lane
    ready_ns: int
    deadline_ns: int


@dataclass(frozen=True, slots=True)
class Outcome:
    status: int | None
    retry_after: str | None = None
    utc: datetime | None = None
    local_backoff_ns: int = 5 * _SECOND


class ClockFault(ValueError):
    """An elapsed reading or start history cannot safely establish pace."""


def _elapsed(value: int) -> bool:
    return type(value) is int and 0 <= value <= _MAX_NS


def window_open_ns(starts: Sequence[int], now: int) -> int:
    """Return the first permitted instant under the half-open rolling cap."""
    previous = -1
    if not _elapsed(now):
        raise ClockFault(now)
    for stamp in starts:
        if not _elapsed(stamp) or not previous < stamp <= now:
            raise ClockFault(stamp)
        previous = stamp
    live = [stamp for stamp in starts if stamp > now - _SECOND]
    return live[-8] + _SECOND if len(live) >= 8 else now


_LONG_DAY: Final = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


def _http_date(value: str, utc: datetime | None) -> datetime | None:
    # Canonicalize the two obsolete HTTP-date forms before checking the
    # parsed weekday and exact grammar. Resolve two-digit years against UTC.
    old = re.fullmatch(
        r"([A-Za-z]+), (\d{2})-([A-Za-z]{3})-([0-9]{2}) (\d\d:\d\d:\d\d) GMT",
        value,
        re.ASCII,
    )
    asc = re.fullmatch(
        r"([A-Za-z]{3}) ([A-Za-z]{3}) ( [1-9]|[0-9]{2}) (\d\d:\d\d:\d\d) ([0-9]{4})",
        value,
        re.ASCII,
    )
    if old:
        if utc is None:
            # A Gregorian 400-year cycle covers every possible weekday
            # for the two-digit year. Only recognize the date, never use it
            # as a deadline without a trusted UTC sample.
            for year in range(2050, 2450, 100):
                parsed = _http_date(value, datetime(year, 1, 1, tzinfo=timezone.utc))
                if parsed is not None:
                    return parsed
            return None
        weekday, day, month, short_year, clock = old.groups()
        bound = utc.year + 50
        year = bound - (bound - int(short_year)) % 100
        candidate = f"{weekday[:3]}, {day} {month} {year:04} {clock} GMT"
        if year == bound and year <= 9999:
            try:
                parsed = parsedate_to_datetime(candidate)
            except (ValueError, OverflowError):
                return None
            if (parsed.month, parsed.day, parsed.time()) > (
                utc.month,
                utc.day,
                utc.time(),
            ):
                year -= 100
        value = f"{weekday[:3]}, {day} {month} {year:04} {clock} GMT"
    if asc:
        weekday, month, day, clock, year_text = asc.groups()
        value = f"{weekday}, {int(day):02} {month} {year_text} {clock} GMT"
    try:
        parsed = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return None
    if (
        parsed.utcoffset() != timedelta(0)
        or format_datetime(parsed, usegmt=True) != value
    ):
        return None
    if old and old[1] != _LONG_DAY[parsed.weekday()]:
        return None
    if asc and asc[3] != f"{parsed.day:2}":
        return None
    return parsed


def _hold_ns(outcome: Outcome) -> int:
    local = max(5 * _SECOND, outcome.local_backoff_ns)
    value = (outcome.retry_after or "").strip(" \t")
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        return _MAX_NS + 1 if len(digits) > 10 else max(local, int(digits) * _SECOND)
    utc = outcome.utc
    if utc is None or utc.utcoffset() != timedelta(0):
        utc = None
    # RFC 9110 §5.6.7 allows 23:59:60, which datetime cannot represent.
    # Substitute only for syntax/calendar validation, never for scheduling.
    leap_second = " 23:59:60 " in value
    retry = _http_date(value.replace(" 23:59:60 ", " 23:59:59 "), utc)
    if retry is None:
        return local
    if utc is None or leap_second:
        return _MAX_NS + 1
    delta = retry - utc
    delay = (delta.days * 86_400 + delta.seconds) * _SECOND + delta.microseconds * 1000
    return max(local, delay)


class DispatchPolicy:
    """Serial fixture state: admissions, turn cursor, start history and hold."""

    def __init__(self) -> None:
        self._queues: dict[Principal, deque[Request]] = {p: deque() for p in Principal}
        self._receipts: dict[str, tuple[Request, State]] = {}
        self._active: Request | None = None
        self._starts: deque[int] = deque()
        self._now = self._pace = self._hold = self._turn = 0
        self._live_next = 0

    def _advance(self, now: int) -> None:
        if not _elapsed(now) or now < self._now:
            raise ClockFault(now)
        self._now = now
        for queue in self._queues.values():
            kept: deque[Request] = deque()
            for item in queue:
                if now < item.deadline_ns:
                    kept.append(item)
                else:
                    self._receipts[item.key] = item, State.EXPIRED
            if len(kept) != len(queue):
                queue.clear()
                queue.extend(kept)

    def admit(self, item: Request, now: int) -> State:
        self._advance(now)
        if (
            not isinstance(item.key, str)
            or not 1 <= len(item.key) <= 128
            or not _elapsed(item.ready_ns)
            or not _elapsed(item.deadline_ns)
            or item.ready_ns >= item.deadline_ns
        ):
            return State.INVALID
        if not isinstance(item.principal, Principal) or not isinstance(item.lane, Lane):
            return State.DENIED
        receipt = self._receipts.get(item.key)
        if receipt is not None:
            return receipt[1] if receipt[0] == item else State.CONFLICT
        if item.principal not in _LANES[item.lane]:
            return State.DENIED
        if now >= item.deadline_ns:
            return State.EXPIRED
        queue = self._queues[item.principal]
        active = self._active is not None and self._active.principal is item.principal
        if len(queue) + int(active) >= _CAPACITY[item.principal]:
            return State.FULL
        queue.append(item)
        self._receipts[item.key] = item, State.QUEUED
        return State.QUEUED

    def start(self, now: int, _utc: datetime | None = None) -> Request | None:
        """Select one modeled start; the paired wall sample never gates it."""
        self._advance(now)
        if self._active is not None or now < max(self._pace, self._hold):
            return None
        if now < window_open_ns(tuple(self._starts), now):
            return None
        for offset in range(len(_CYCLE)):
            turn = (self._turn + offset) % len(_CYCLE)
            lane = _CYCLE[turn]
            principals = _LANES[lane]
            if lane is Lane.LIVE:
                principals = (
                    principals[self._live_next :] + principals[: self._live_next]
                )
            for principal in principals:
                queue = self._queues[principal]
                if queue and queue[0].ready_ns <= now:
                    item = self._active = queue.popleft()
                    self._receipts[item.key] = item, State.ACTIVE
                    self._turn = (turn + 1) % len(_CYCLE)
                    if lane is Lane.LIVE:
                        self._live_next = int(principal is Principal.ATOM)
                    while self._starts and self._starts[0] <= now - _SECOND:
                        self._starts.popleft()
                    self._starts.append(now)
                    return item
        return None

    def finish(self, key: str, now: int, outcome: Outcome) -> State:
        self._advance(now)
        if self._active is None or self._active.key != key:
            receipt = self._receipts.get(key)
            return receipt[1] if receipt is not None else State.UNKNOWN
        state = State.UNCERTAIN if outcome.status is None else State.FINISHED
        if outcome.status == 403:
            self._hold = _MAX_NS + 1
        if outcome.status == 429 or (
            outcome.status == 503 and outcome.retry_after is not None
        ):
            delay = _hold_ns(outcome)
            self._hold = max(self._hold, now + delay)
        self._receipts[key] = self._active, state
        self._active = None
        self._pace = now + _GAP
        return state
