from __future__ import annotations

from email.message import Message
from urllib import error

from eqi import backfill_job


def test_backfill_job_observes_status_after_request_timeout(monkeypatch) -> None:
    statuses: list[dict[str, object]] = [
        {"historical_repair": {"in_progress": True, "last_error": None, "last_result": None, "heartbeat_at": 1}},
        {"historical_repair": {"in_progress": False, "last_error": None, "last_result": {"months_processed": 1}, "heartbeat_at": 2}},
    ]

    def fake_post_json(url: str, payload: dict[str, object], **kwargs: object) -> dict[str, object]:  # noqa: ARG001
        raise TimeoutError("request timed out")

    def fake_get_json(url: str, **kwargs: object) -> dict[str, object]:  # noqa: ARG001
        status: dict[str, object] = statuses.pop(0)
        return status

    monkeypatch.setattr(backfill_job, "_post_json", fake_post_json)
    monkeypatch.setattr(backfill_job, "_get_json", fake_get_json)
    monkeypatch.setattr(backfill_job.time, "sleep", lambda seconds: None)

    result = backfill_job._backfill_result(
        "http://eqi:8000",
        {"resume": True, "max_months": 1},
        api_key_header="X-EQI-API-Key",
        api_key=None,
        request_timeout_seconds=1.0,
        poll_interval_seconds=0.1,
        poll_timeout_seconds=5.0,
        observe_on_timeout=True,
    )

    assert result == {"ok": True, "result": {"months_processed": 1}, "observed_via_status": True}
    assert statuses == []


def test_backfill_job_observes_status_after_duplicate_run(monkeypatch) -> None:
    def fake_post_json(url: str, payload: dict[str, object], **kwargs: object) -> dict[str, object]:  # noqa: ARG001
        raise error.HTTPError(url="http://eqi:8000/api/v1/admin/backfill", code=409, msg="Conflict", hdrs=Message(), fp=None)

    def fake_get_json(url: str, **kwargs: object) -> dict[str, object]:  # noqa: ARG001
        status: dict[str, object] = {"historical_repair": {"in_progress": False, "last_error": None, "last_result": {"months_processed": 1}}}
        return status

    monkeypatch.setattr(backfill_job, "_post_json", fake_post_json)
    monkeypatch.setattr(backfill_job, "_get_json", fake_get_json)

    result = backfill_job._backfill_result(
        "http://eqi:8000",
        {"resume": True, "max_months": 1},
        api_key_header="X-EQI-API-Key",
        api_key=None,
        request_timeout_seconds=1.0,
        poll_interval_seconds=0.1,
        poll_timeout_seconds=5.0,
        observe_on_timeout=True,
    )

    assert result["ok"] is True
    assert result["observed_via_status"] is True


def test_backfill_job_returns_failure_when_observed_repair_failed(monkeypatch) -> None:
    def fake_post_json(url: str, payload: dict[str, object], **kwargs: object) -> dict[str, object]:  # noqa: ARG001
        raise TimeoutError("request timed out")

    def fake_get_json(url: str, **kwargs: object) -> dict[str, object]:  # noqa: ARG001
        status: dict[str, object] = {"historical_repair": {"in_progress": False, "last_error": "SEC unavailable", "last_result": None}}
        return status

    monkeypatch.setattr(backfill_job, "_post_json", fake_post_json)
    monkeypatch.setattr(backfill_job, "_get_json", fake_get_json)

    result = backfill_job._backfill_result(
        "http://eqi:8000",
        {"resume": True, "max_months": 1},
        api_key_header="X-EQI-API-Key",
        api_key=None,
        request_timeout_seconds=1.0,
        poll_interval_seconds=0.1,
        poll_timeout_seconds=5.0,
        observe_on_timeout=True,
    )

    assert result["ok"] is False
    assert result["error"] == "SEC unavailable"
