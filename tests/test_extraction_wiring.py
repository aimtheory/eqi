from __future__ import annotations

from datetime import date
import json
from pathlib import Path
from typing import NamedTuple

import pytest

import eqi.extraction_llm as extraction_llm
from eqi.ai_openai import OpenAIConfig, OpenAIError
from eqi.backfill_pipeline import BackfillPipeline
from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.daily_index import master_idx_url
from eqi.dilution_schema import DilutionSchema
from eqi.filing_docs import fetch_and_cache_filing_document, submission_txt_url


TIER_ONE = "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo"
TIER_TWO = "deepseek-ai/DeepSeek-V3.2"
GROSS = 4_836_000

# The regex reads shares and price from this (two facts, confidence 0.80) but misses gross proceeds.
OFFERING_TEXT = (
    "We are offering 483,600 shares of our common stock, at a public offering price of $9.70 per share. "
    "Gross proceeds of approximately $4,836,000 will fund clinical trials."
)
TIER_ONE_REPLY = json.dumps(
    {
        "offering_shares": 483600,
        "offering_price": 9.7,
        "gross_proceeds": 4_836_000,
        "warrant_exercise_price": None,
        "warrant_expiration": None,
        "convertible_principal": None,
        "convertible_conversion_price": None,
    }
)
TIER_TWO_REPLY = json.dumps({"gross_proceeds": GROSS})


class Call(NamedTuple):
    model: str
    json_mode: bool


class FakeChat:
    """Stands in for the chat call; records requests and answers from a script."""

    def __init__(self, answers: list[str | OpenAIError]) -> None:
        self.answers = answers
        self.calls: list[Call] = []

    def __call__(self, *, cfg: OpenAIConfig, messages: list[dict[str, str]], json_mode: bool = False) -> str:
        self.calls.append(Call(model=cfg.model, json_mode=json_mode))
        answer = self.answers[min(len(self.calls) - 1, len(self.answers) - 1)]
        if isinstance(answer, OpenAIError):
            raise answer
        return answer


class FakeSec:
    def __init__(self, responses: dict[str, str]) -> None:
        self.responses = responses

    def fetch_text(self, url: str, *, accept: str) -> str:  # noqa: ARG002
        return self.responses[url]


class NoWaitLimiter:
    def acquire(self, tokens: float = 1.0) -> None:  # noqa: ARG002
        return None


def _settings(db_path: str, filings_dir: str, **overrides: object) -> Settings:
    return Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=False,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
        filing_doc_cache_dir=filings_dir,
        extraction_llm_enabled=True,
        extraction_llm_api_key="secret-key",
        **overrides,
    )


def _persisted_facts(cache: CacheStore, accession: str) -> tuple[str, dict[str, dict[str, object]]]:
    payload = json.loads(cache.get_latest_filing_event_by_accession(accession)["extracted_facts_json"])
    return payload["extraction_method"], {fact["field"]: fact for fact in payload["facts"]}


def test_doc_worker_persists_llm_verified_facts_and_the_offering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    accession = "0000000000-26-000777"
    cik = "0000123456"
    cache.insert_filing_event(
        {
            "accession": accession,
            "cik": cik,
            "ticker": "ACME",
            "form_type": "424B5",
            "filed_date": "2026-02-01",
            "updated_at": "2026-02-01T12:00:00Z",
            "index_url": "https://example.com/acme-424b5",
            "company_name": "ACME CORP",
            "title": "424B5 Prospectus Supplement",
        }
    )
    settings = _settings(db_path, str(tmp_path / "filings"), enable_filing_doc_cache=True, enable_extraction=True)
    chat = FakeChat([TIER_ONE_REPLY, TIER_TWO_REPLY])
    monkeypatch.setattr(extraction_llm, "create_chat_completion", chat)
    raw = f"<DOCUMENT>\n<TYPE>424B5\n<FILENAME>primary.htm\n<TEXT>\n{OFFERING_TEXT}\n</TEXT>\n</DOCUMENT>"

    sec = FakeSec({submission_txt_url(cik=cik, accession=accession): raw})

    fetch_and_cache_filing_document(settings=settings, sec=sec, cache=cache, accession=accession, cik=cik)

    method, facts = _persisted_facts(cache, accession)
    assert method == "llm_verified"
    assert facts["gross_proceeds"] == {"field": "gross_proceeds", "value": float(GROSS), "confidence": 0.9, "source": "llm_verified", "validation_passed": True}
    assert facts["offering_shares"]["source"] == "llm"
    assert [call.model for call in chat.calls] == [TIER_ONE, TIER_TWO]
    assert all(call.json_mode for call in chat.calls)

    schema = DilutionSchema(db_path)
    try:
        offering = schema.list_offerings(cik)[0]
    finally:
        schema.close()
    assert (offering["shares_offered"], offering["price_per_share"], offering["gross_proceeds"]) == (483_600.0, 9.7, float(GROSS))
    cache.close()


def test_backfill_extraction_step_uses_the_llm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    # The doc-worker step skips extraction here, so the backfill's own extraction step is the one under test.
    settings = _settings(db_path, str(tmp_path / "filings"), backfill_start_date="2021-01-01", backfill_end_date="2021-12-31")
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)
    day_url = master_idx_url(date(2021, 1, 30))
    accession = "0000000000-21-000777"
    submission_url = f"https://www.sec.gov/Archives/edgar/data/1234567/{accession.replace('-', '')}/{accession}.txt"
    monkeypatch.setattr(
        pipeline,
        "_sec",
        FakeSec(
            {
                day_url: f"CIK|Company Name|Form Type|Date Filed|File Name\n----\n1234567|ACME|S-1|20210130|edgar/data/1234567/{accession}.txt\n",
                submission_url: f"<DOCUMENT>\n<TYPE>S-1\n<FILENAME>primary.htm\n<TEXT>\n{OFFERING_TEXT}\n</TEXT>\n</DOCUMENT>",
            }
        ),
    )
    monkeypatch.setattr(pipeline, "_rate_limiter", NoWaitLimiter())
    chat = FakeChat([TIER_ONE_REPLY, TIER_TWO_REPLY])
    monkeypatch.setattr(extraction_llm, "create_chat_completion", chat)

    pipeline.backfill_range("2021-01-30", "2021-01-30")

    method, facts = _persisted_facts(cache, accession)
    assert method == "llm_verified"
    assert facts["gross_proceeds"]["value"] == float(GROSS)
    assert [call.model for call in chat.calls] == [TIER_ONE, TIER_TWO]
    cache.close()
    schema.close()
