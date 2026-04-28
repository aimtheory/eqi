from __future__ import annotations

import argparse
import json
import os
import sys
from urllib import request


def _post_json(url: str, payload: dict[str, object], *, api_key_header: str, api_key: str | None) -> dict[str, object]:
    body = json.dumps(payload).encode("utf-8")
    req = request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header(api_key_header, api_key)
    with request.urlopen(req, timeout=3600) as resp:
        data = resp.read().decode("utf-8")
    parsed = json.loads(data)
    if not isinstance(parsed, dict):
        raise RuntimeError("EQI reconciliation endpoint returned a non-object payload")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run EQI scheduled reconciliation via the EQI API")
    parser.add_argument("--base-url", default=os.getenv("EQI_RECONCILIATION_BASE_URL", "http://eqi:8000"))
    parser.add_argument("--mode", default=os.getenv("EQI_RECONCILIATION_MODE", "daily_and_rolling"))
    parser.add_argument("--start-date", default=os.getenv("EQI_RECONCILIATION_START_DATE"))
    parser.add_argument("--end-date", default=os.getenv("EQI_RECONCILIATION_END_DATE"))
    args = parser.parse_args(argv)

    base_url = str(args.base_url).rstrip("/")
    payload: dict[str, object] = {"mode": args.mode}
    if args.start_date:
        payload["start_date"] = args.start_date
    if args.end_date:
        payload["end_date"] = args.end_date
    api_key_header = os.getenv("EQI_API_KEY_HEADER", "X-EQI-API-Key")
    api_key = os.getenv("EQI_RECONCILIATION_API_KEY")
    result = _post_json(f"{base_url}/api/v1/admin/reconcile", payload, api_key_header=api_key_header, api_key=api_key)
    print(json.dumps(result, sort_keys=True))
    if result.get("ok") is not True:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
