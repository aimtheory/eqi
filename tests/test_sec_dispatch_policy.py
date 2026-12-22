import json
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

import pytest

from eqi.sec_dispatch_policy import (
    ClockFault,
    DispatchPolicy,
    Lane,
    Outcome,
    Principal,
    Request,
    State,
    window_open_ns,
)

S = 1_000_000_000
GAP = 130_000_000
UTC = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
LEAP_UTC = datetime(2016, 12, 31, 23, 59, 30, tzinfo=timezone.utc)


def request(
    key: str,
    principal: Principal = Principal.ATOM,
    *,
    times: tuple[int, int] = (0, 100 * S),
) -> Request:
    lanes = {
        Principal.ATOM: Lane.LIVE,
        Principal.SUSPENSIONS: Lane.LIVE,
        Principal.DEMAND: Lane.DEMAND,
        Principal.RECOVERY: Lane.RECOVERY,
    }
    return Request(key, principal, lanes[principal], *times)


def report(row: Mapping[str, int | str | list[int] | list[str] | None]) -> None:
    print("POLICY", json.dumps(row))


def test_half_open_integer_window_and_corrupt_order() -> None:
    old = 37
    starts = (old, old + 12, old + 33, old + 53, old + 61, old + 82, old + 96, old + 99)
    ns = [S + old - 1, S + old, S + old + 1]
    counts = [sum(now - S < start <= now for start in starts) for now in ns]
    opens = [window_open_ns(starts, now) for now in ns]
    assert counts == [8, 7, 7]
    assert opens == [old + S, ns[1], ns[2]]
    for bad in ((99, 98), (99, 99), (ns[1] + 1,)):
        with pytest.raises(ClockFault):
            window_open_ns(bad, ns[1])
    report({"window_ns": ns, "counts": counts, "opens_ns": opens})


def test_saturated_turns_and_windows_count_actual_model_starts() -> None:
    policy = DispatchPolicy()
    first = 91_000_003
    work = [
        request(f"{principal.value}-{i}", principal)
        for principal in Principal
        for i in range(4)
    ]
    lanes = [Lane.LIVE] * 4 + [Lane.DEMAND] * 2 + [Lane.RECOVERY]
    for item in work:
        assert policy.admit(item, first) is State.QUEUED
    times, keys = [], []
    for index in range(22):
        now = first + index * GAP
        if index:
            assert policy.start(now - 1) is None
        attempt = policy.start(now)
        assert attempt is not None
        assert attempt.lane is lanes[index % 7]
        times.append(now)
        keys.append(attempt.key)
        assert policy.finish(attempt.key, now, Outcome(200)) is State.FINISHED
        new_item = request(f"new-{index}", attempt.principal)
        assert policy.admit(new_item, now) is State.QUEUED
    assert keys[:9] == [
        "atom-0",
        "suspensions-0",
        "atom-1",
        "suspensions-1",
        "demand-0",
        "demand-1",
        "recovery-0",
        "atom-2",
        "suspensions-2",
    ]
    counts = [sum(now - S < start <= now for start in times) for now in times]
    assert max(counts) == 8
    report({"starts_ns": times, "rolling_counts": counts, "attempt_ids": keys})


def test_idle_does_not_bank_credit_and_in_flight_waits_for_close() -> None:
    policy = DispatchPolicy()
    a, b, c = (request(key) for key in ("a", "b", "c"))
    for item in (a, b, c):
        assert policy.admit(item, 0) is State.QUEUED
    assert policy.start(20 * S) == a
    close = 32 * S
    assert policy.finish("other", close, Outcome(403)) is State.UNKNOWN
    assert policy.start(close) is None
    assert policy.finish(a.key, close, Outcome(None)) is State.UNCERTAIN
    assert policy.finish(a.key, close + 1, Outcome(403)) is State.UNCERTAIN
    assert policy.start(close + GAP - 1) is None
    assert policy.start(close + GAP) == b
    assert policy.start(close + GAP) is None
    report({"idle_ns": 20 * S, "close_ns": close, "resumed_ns": close + GAP})


def test_lent_turns_do_not_build_debt_and_ineligible_heads_stay_fifo() -> None:
    policy = DispatchPolicy()
    expired = request("expired", times=(0, 1))
    future = request("future", times=(5 * S, 10 * S))
    behind = request("behind")
    demand = request("demand", Principal.DEMAND)
    for item in (expired, future, behind, demand):
        assert policy.admit(item, 0) is State.QUEUED
    assert policy.start(S) == demand
    assert policy.admit(expired, S) is State.EXPIRED
    assert policy.finish(demand.key, S, Outcome(200)) is State.FINISHED
    assert policy.start(S + GAP) is None
    risk = request("risk", Principal.SUSPENSIONS)
    demand2 = request("demand2", Principal.DEMAND)
    for item in (risk, demand2):
        assert policy.admit(item, 2 * S) is State.QUEUED
    assert policy.start(2 * S) == demand2
    assert policy.finish(demand2.key, 2 * S, Outcome(200)) is State.FINISHED
    assert policy.start(2 * S + GAP) == risk
    assert policy.finish(risk.key, 2 * S + GAP, Outcome(200)) is State.FINISHED
    assert policy.start(5 * S - 1) is None
    assert policy.start(5 * S) == future
    assert policy.finish(future.key, 5 * S, Outcome(200)) is State.FINISHED
    assert policy.start(5 * S + GAP) == behind
    order = [demand, demand2, risk, future, behind]
    report({"lent_then_eligible": [item.key for item in order]})


@pytest.mark.parametrize(
    ("status", "header", "utc", "backoff", "delay"),
    [
        (429, "17", UTC, 6, 17),
        (503, "Thu, 17 Dec 2026 12:00:29 GMT", UTC, 5, 29),
        (503, "Thursday, 17-Dec-26 12:00:23 GMT", UTC, 5, 23),
        (503, "Thu Dec 17 12:00:19 2026", UTC, 5, 19),
        (429, "Thu, 17 Dec 2026 11:59:50 GMT", UTC, 5, 5),
        (429, "Sat, 17 Dec 2026 12:00:29 GMT", UTC, 5, 5),
        (503, "1e9", UTC, 7, 7),
        (429, None, UTC, 1, 5),
        (503, "3", UTC, 8, 8),
        (429, "0", UTC, 1, 5),
        (503, None, UTC, 10, 0),
        (429, "Sat, 31 Dec 2016 23:59:59 GMT", LEAP_UTC, 5, 29),
        (429, "Sat, 31 Dec 2016 23:59:61 GMT", LEAP_UTC, 5, 5),
        (503, "Saturday, 31-Dec-16 23:59:59 GMT", LEAP_UTC, 5, 29),
        (503, "Saturday, 31-Dec-16 23:59:61 GMT", LEAP_UTC, 5, 5),
        (503, "Sat Dec 31 23:59:59 2016", LEAP_UTC, 5, 29),
        (503, "Sat Dec 31 23:59:61 2016", LEAP_UTC, 5, 5),
        (429, "Sun, 31 Dec 2016 23:59:60 GMT", LEAP_UTC, 5, 5),
        (429, "Sat, 31 Dec 2016 23:58:60 GMT", LEAP_UTC, 5, 5),
    ],
)
def test_shared_retry_after_is_fixed_on_elapsed_despite_wall_steps(
    status: int, header: str | None, utc: datetime, backoff: int, delay: int
) -> None:
    policy = DispatchPolicy()
    a, b = request("live"), request("repair", Principal.RECOVERY)
    assert policy.admit(a, 0) is State.QUEUED
    assert policy.admit(b, 0) is State.QUEUED
    assert policy.start(0, UTC) == a
    closed = 141
    outcome = Outcome(status, header, utc, backoff * S)
    assert policy.finish(a.key, closed, outcome) is State.FINISHED
    resume = closed + (delay * S if delay else GAP)
    assert policy.start(resume - 2, UTC + timedelta(days=90)) is None
    assert policy.start(resume - 1, UTC - timedelta(days=90)) is None
    assert policy.start(resume, UTC) == b
    report(
        {"status": status, "header": header, "closed_ns": closed, "resume_ns": resume}
    )


@pytest.mark.parametrize(
    "outcome",
    [
        Outcome(403),
        Outcome(429, "9" * 5_000),
        Outcome(503, "Thu, 17 Dec 2026 12:00:29 GMT"),
        Outcome(429, "Thu, 17 Dec 2026 12:00:29 GMT", datetime(2026, 12, 17)),
        Outcome(429, "9223372036"),
        Outcome(429, "Sat, 31 Dec 2016 23:59:60 GMT", LEAP_UTC),
        Outcome(503, "Saturday, 31-Dec-16 23:59:60 GMT", LEAP_UTC),
        Outcome(503, "Sat Dec 31 23:59:60 2016", LEAP_UTC),
        Outcome(429, "Fri, 31 Dec 9999 23:59:59 GMT", UTC),
    ],
    ids=["forbidden", "oversized-delay", "no-utc", "naive-utc", "overflow"]
    + ["leap-imf", "leap-rfc850", "leap-asctime", "date-overflow"],
)
def test_operator_hold_cannot_be_bypassed_by_wall_shift(outcome: Outcome) -> None:
    policy = DispatchPolicy()
    a, b = request("live"), request("demand", Principal.DEMAND)
    assert policy.admit(a, 0) is State.QUEUED
    assert policy.admit(b, 0) is State.QUEUED
    assert policy.start(0) == a
    assert policy.finish(a.key, 2 * S, outcome) is State.FINISHED
    assert policy.start(7 * S, outcome.utc) is None
    assert policy.start(20 * S, UTC + timedelta(days=365)) is None
    assert policy.start(60 * S) is None
    assert policy.admit(b, 60 * S) is State.QUEUED
    report({"operator_hold": outcome.status, "refused_at_ns": 60 * S})


def test_missing_utc_cannot_treat_an_obsolete_date_as_malformed() -> None:
    policy = DispatchPolicy()
    a, b = request("a"), request("b")
    assert policy.admit(a, 0) is State.QUEUED
    assert policy.admit(b, 0) is State.QUEUED
    assert policy.start(0) == a
    assert (
        policy.finish(a.key, 0, Outcome(429, "Tuesday, 17-Dec-26 12:00:29 GMT"))
        is State.FINISHED
    )
    assert policy.start(6 * S, UTC) is None
    report({"obsolete_date_without_utc": "operator-hold"})


def test_refusals_and_idempotency_do_not_overwrite_or_spend_capacity() -> None:
    policy = DispatchPolicy()
    demand = request("same", Principal.DEMAND)
    escalation = Request("same", Principal.DEMAND, Lane.LIVE, 0, S)
    assert policy.admit(escalation, 0) is State.DENIED
    assert policy.admit(request("", Principal.DEMAND), 0) is State.INVALID
    assert policy.admit(request("bad", times=(S, S)), 0) is State.INVALID
    assert policy.admit(demand, 0) is State.QUEUED
    assert policy.admit(request("same", Principal.RECOVERY), 0) is State.CONFLICT
    for i in range(15):
        assert policy.admit(request(str(i), Principal.DEMAND), 0) is State.QUEUED
    for i in range(4):
        assert policy.admit(demand, 0) is State.QUEUED
        assert policy.admit(request(f"a-{i}"), 0) is State.QUEUED
    assert policy.admit(request("atom-flood"), 0) is State.FULL
    risk = request("risk", Principal.SUSPENSIONS)
    assert policy.admit(risk, 0) is State.QUEUED
    deferred = request("deferred", Principal.DEMAND)
    assert policy.admit(deferred, 0) is State.FULL
    for i in range(32):
        assert policy.admit(request(f"r-{i}", Principal.RECOVERY), 0) is State.QUEUED
    assert policy.admit(request("repair-flood", Principal.RECOVERY), 0) is State.FULL
    for index, expected in enumerate(("a-0", "risk", "a-1", "a-2")):
        at = index * GAP
        attempt = policy.start(at)
        assert attempt is not None and attempt.key == expected
        assert policy.finish(expected, at, Outcome(200)) is State.FINISHED
    now = 4 * GAP
    assert policy.start(now) == demand
    assert policy.admit(demand, now) is State.ACTIVE
    assert policy.admit(deferred, now) is State.FULL
    with pytest.raises(ClockFault):
        policy.finish(demand.key, now - 1, Outcome(200))
    assert policy.finish(demand.key, now, Outcome(200)) is State.FINISHED
    assert policy.admit(demand, now) is State.FINISHED
    assert policy.admit(deferred, now) is State.QUEUED
    report(
        {
            "refusals": ["denied", "invalid", "conflict", "full", "backwards"],
            "replay": "finished",
        }
    )
