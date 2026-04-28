from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any
from urllib import error, request


def _json_request(
    url: str,
    *,
    method: str,
    payload: dict[str, object] | None = None,
    api_key_header: str,
    api_key: str | None,
    timeout_seconds: float | None,
) -> dict[str, object]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = request.Request(url, data=body, method=method)
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header(api_key_header, api_key)
    with request.urlopen(req, timeout=timeout_seconds) as resp:
        data = resp.read().decode("utf-8")
    parsed = json.loads(data)
    if not isinstance(parsed, dict):
        raise RuntimeError("EQI endpoint returned a non-object payload")
    return parsed


def _post_json(
    url: str,
    payload: dict[str, object],
    *,
    api_key_header: str,
    api_key: str | None,
    timeout_seconds: float | None,
) -> dict[str, object]:
    return _json_request(
        url,
        method="POST",
        payload=payload,
        api_key_header=api_key_header,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
    )


def _get_json(url: str, *, api_key_header: str, api_key: str | None, timeout_seconds: float | None) -> dict[str, object]:
    return _json_request(
        url,
        method="GET",
        api_key_header=api_key_header,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
    )


def _positive_float_from_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _optional_timeout(value: float) -> float | None:
    return value if value > 0 else None


def _historical_repair_payload(status: dict[str, object]) -> dict[str, Any]:
    repair = status.get("historical_repair")
    if not isinstance(repair, dict):
        raise RuntimeError("EQI status payload does not include historical_repair")
    return repair


def _repair_is_in_progress(status: dict[str, object]) -> bool:
    return bool(_historical_repair_payload(status).get("in_progress"))


def _repair_succeeded(status: dict[str, object]) -> bool:
    repair = _historical_repair_payload(status)
    return not bool(repair.get("in_progress")) and repair.get("last_error") is None and repair.get("last_result") is not None


def _repair_error(status: dict[str, object]) -> object | None:
    return _historical_repair_payload(status).get("last_error")


def _wait_for_repair_completion(
    status_url: str,
    *,
    api_key_header: str,
    api_key: str | None,
    request_timeout_seconds: float | None,
    poll_interval_seconds: float,
    poll_timeout_seconds: float,
) -> dict[str, object]:
    deadline = time.monotonic() + poll_timeout_seconds
    last_status: dict[str, object] | None = None
    while True:
        last_status = _get_json(
            status_url,
            api_key_header=api_key_header,
            api_key=api_key,
            timeout_seconds=request_timeout_seconds,
        )
        repair = _historical_repair_payload(last_status)
        print(json.dumps({"historical_repair": repair}, sort_keys=True), flush=True)
        if _repair_succeeded(last_status):
            return {"ok": True, "result": repair.get("last_result"), "observed_via_status": True}
        repair_error = _repair_error(last_status)
        if repair_error is not None and not _repair_is_in_progress(last_status):
            return {"ok": False, "error": repair_error, "historical_repair": repair, "observed_via_status": True}
        if time.monotonic() >= deadline:
            return {"ok": False, "error": "timed out waiting for historical repair completion", "historical_repair": repair, "observed_via_status": True}
        time.sleep(poll_interval_seconds)


def _backfill_result(
    base_url: str,
    payload: dict[str, object],
    *,
    api_key_header: str,
    api_key: str | None,
    request_timeout_seconds: float | None,
    poll_interval_seconds: float,
    poll_timeout_seconds: float,
    observe_on_timeout: bool,
) -> dict[str, object]:
    backfill_url = f"{base_url}/api/v1/admin/backfill"
    status_url = f"{base_url}/api/v1/status"
    try:
        return _post_json(
            backfill_url,
            payload,
            api_key_header=api_key_header,
            api_key=api_key,
            timeout_seconds=request_timeout_seconds,
        )
    except TimeoutError:
        if not observe_on_timeout:
            raise
        print(json.dumps({"warning": "backfill request timed out; observing durable historical_repair status"}, sort_keys=True), flush=True)
        return _wait_for_repair_completion(
            status_url,
            api_key_header=api_key_header,
            api_key=api_key,
            request_timeout_seconds=request_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
            poll_timeout_seconds=poll_timeout_seconds,
        )
    except error.HTTPError as exc:
        if exc.code != 409:
            raise
        if not observe_on_timeout:
            raise
        print(json.dumps({"warning": "historical repair already running; observing durable status"}, sort_keys=True), flush=True)
        return _wait_for_repair_completion(
            status_url,
            api_key_header=api_key_header,
            api_key=api_key,
            request_timeout_seconds=request_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
            poll_timeout_seconds=poll_timeout_seconds,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a bounded EQI historical repair batch via the EQI API")
    parser.add_argument("--base-url", default=os.getenv("EQI_BACKFILL_BASE_URL", "http://eqi:8000"))
    parser.add_argument("--start-date", default=os.getenv("EQI_BACKFILL_START_DATE"))
    parser.add_argument("--end-date", default=os.getenv("EQI_BACKFILL_END_DATE"))
    parser.add_argument("--resume", action="store_true", default=os.getenv("EQI_BACKFILL_RESUME", "true").strip().lower() in {"1", "true", "yes", "on"})
    parser.add_argument("--max-months", type=int, default=int(os.getenv("EQI_BACKFILL_MAX_MONTHS_PER_RUN", "1")))
    parser.add_argument("--request-timeout-seconds", type=float, default=_positive_float_from_env("EQI_BACKFILL_REQUEST_TIMEOUT_SECONDS", 3600.0))
    parser.add_argument("--poll-interval-seconds", type=float, default=_positive_float_from_env("EQI_BACKFILL_POLL_INTERVAL_SECONDS", 60.0))
    parser.add_argument("--poll-timeout-seconds", type=float, default=_positive_float_from_env("EQI_BACKFILL_POLL_TIMEOUT_SECONDS", 86400.0))
    parser.add_argument(
        "--no-observe-on-timeout",
        action="store_true",
        default=False,
        help="Return the HTTP timeout instead of observing durable historical_repair status until completion.",
    )
    args = parser.parse_args(argv)

    base_url = str(args.base_url).rstrip("/")
    payload: dict[str, object] = {"resume": bool(args.resume), "max_months": max(1, int(args.max_months))}
    if args.start_date:
        payload["start_date"] = str(args.start_date)
    if args.end_date:
        payload["end_date"] = str(args.end_date)
    api_key_header = os.getenv("EQI_API_KEY_HEADER", "X-EQI-API-Key")
    api_key = os.getenv("EQI_BACKFILL_API_KEY") or os.getenv("EQI_RECONCILIATION_API_KEY")
    result = _backfill_result(
        base_url,
        payload,
        api_key_header=api_key_header,
        api_key=api_key,
        request_timeout_seconds=_optional_timeout(float(args.request_timeout_seconds)),
        poll_interval_seconds=max(0.1, float(args.poll_interval_seconds)),
        poll_timeout_seconds=max(1.0, float(args.poll_timeout_seconds)),
        observe_on_timeout=not bool(args.no_observe_on_timeout),
    )
    print(json.dumps(result, sort_keys=True))
    if result.get("ok") is not True:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
