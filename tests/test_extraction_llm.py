from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import json
from typing import NamedTuple

import httpx
import pytest

import eqi.extraction_llm as extraction_llm
from eqi.ai_openai import OpenAIConfig, OpenAIError
from eqi.config import Settings
from eqi.extraction import (
    DeterministicExtractor,
    ExtractionResult,
    LLMExtractionConfig,
    LLMExtractor,
    extraction_pipeline_for_settings,
)


MODEL = "vendor/tier-one"
HEAD = 3_000

NO_TERMS = "The company reported quarterly revenue of $10 million and net income of $2 million."
ANCHOR_ONLY = "The underwriters have an option to purchase additional shares. Gross proceeds will fund clinical trials."
PAR_PRICE = "The offering price is $1.00 per share. Gross proceeds will fund working capital."
CONSISTENT = (
    "This prospectus relates to the offering of up to 1,000,000 shares of common stock. "
    "The offering price is $5.00 per share. The aggregate offering price is $5,000,000. "
    "Gross proceeds before expenses are approximately $5,000,000."
)
INCONSISTENT = (
    "This prospectus relates to the offering of up to 1,000,000 shares of common stock. "
    "The offering price is $5.00 per share. The aggregate offering price is $8,000,000."
)
LONG_FILING = "x" * 3_500 + "GROSS PROCEEDS" + "y" * 20_000 + "warrant exercise price is $3.00" + "z" * 3_000

NULLS = {
    "offering_shares": None,
    "offering_price": None,
    "gross_proceeds": None,
    "warrant_exercise_price": None,
    "warrant_expiration": None,
    "convertible_principal": None,
    "convertible_conversion_price": None,
}


class Call(NamedTuple):
    model: str
    messages: list[dict[str, str]]
    json_mode: bool


class FakeTransport:
    """Stands in for the chat call: records every request and answers from a script."""

    def __init__(self, answers: list[str | OpenAIError]) -> None:
        self.answers = answers
        self.calls: list[Call] = []

    def __call__(self, *, cfg: OpenAIConfig, messages: list[dict[str, str]], json_mode: bool = False) -> str:
        self.calls.append(Call(model=cfg.model, messages=messages, json_mode=json_mode))
        answer = self.answers[min(len(self.calls) - 1, len(self.answers) - 1)]
        if isinstance(answer, OpenAIError):
            raise answer
        return answer


def _extractor(
    answers: list[str | OpenAIError],
    *,
    max_input_chars: int = 12_000,
    max_attempts: int = 3,
    verify_model: str = "",
    sleep: Callable[[float], None] = lambda _seconds: None,
) -> tuple[LLMExtractor, FakeTransport]:
    transport = FakeTransport(answers)
    config = LLMExtractionConfig(
        openai=OpenAIConfig(
            api_key="test-key",
            model=MODEL,
            max_output_tokens=600,
            temperature=0.0,
            timeout_seconds=5.0,
            base_url="https://llm.test/v1/openai",
        ),
        max_input_chars=max_input_chars,
        max_attempts=max_attempts,
        verify_model=verify_model,
    )
    return LLMExtractor(config, transport=transport, sleep=sleep), transport


def _extract(extractor: LLMExtractor, text: str, *, form_type: str = "424B5") -> ExtractionResult:
    regex = DeterministicExtractor().extract(accession="0000000000-26-000100", form_type=form_type, text=text)
    return extractor.extract(regex, confidence_threshold=0.7, text=text)


def _regex(text: str, *, form_type: str = "424B5") -> ExtractionResult:
    return DeterministicExtractor().extract(accession="0000000000-26-000100", form_type=form_type, text=text)


def _facts(result: ExtractionResult) -> dict[str, object]:
    return {fact.field: fact.value for fact in result.facts}


def _user_text(transport: FakeTransport, index: int = 0) -> str:
    return transport.calls[index].messages[1]["content"]


def _llm(payload: dict[str, object]) -> str:
    return json.dumps({**NULLS, **payload})


def test_legacy_extractor_without_config_only_relabels_the_regex_result() -> None:
    regex = _regex(PAR_PRICE)

    result = LLMExtractor().extract(regex, confidence_threshold=0.7, text=PAR_PRICE)

    assert result.extraction_method == "llm_fallback"
    assert result.facts == regex.facts
    assert result.overall_confidence == regex.overall_confidence


@pytest.mark.parametrize("form_type", ["10-Q", "10-K", "S-8", "DEF 14A", "S-8 POS", ""])
def test_forms_outside_offering_scope_never_call_the_model(form_type: str) -> None:
    extractor, transport = _extractor([_llm({"gross_proceeds": 5_000_000})])

    result = _extract(extractor, CONSISTENT, form_type=form_type)

    assert transport.calls == []
    assert result.extraction_method == "deterministic"
    assert result.facts == _regex(CONSISTENT, form_type=form_type).facts


@pytest.mark.parametrize("form_type", ["S-1", "S-1/A", "S-3", "S-3ASR", "424B2", "424B5", "8-K", "8-K/A", "8-k", "F-1", "F-3/A", "f-3"])
def test_offering_forms_reach_the_tier_one_model(form_type: str) -> None:
    extractor, transport = _extractor([_llm({"gross_proceeds": 5_000_000})])

    result = _extract(extractor, ANCHOR_ONLY, form_type=form_type)

    assert [call.model for call in transport.calls] == [MODEL]
    assert result.extraction_method == "llm"
    assert _facts(result) == {"gross_proceeds": 5_000_000.0}


def test_text_without_offering_terms_never_calls_the_model() -> None:
    extractor, transport = _extractor([_llm({"gross_proceeds": 5_000_000})])

    result = _extract(extractor, NO_TERMS, form_type="8-K")

    assert transport.calls == []
    assert result.extraction_method == "deterministic"


def test_model_values_replace_regex_facts_and_fill_gaps() -> None:
    extractor, _ = _extractor(
        [_llm({"offering_shares": 2_000_000, "offering_price": 4.0, "gross_proceeds": 8_000_000})]
    )

    result = _extract(extractor, PAR_PRICE)

    facts = {fact.field: fact for fact in result.facts}
    assert set(facts) == {"offering_shares", "offering_price", "gross_proceeds"}
    assert facts["offering_shares"].value == 2_000_000.0
    assert facts["offering_price"].value == 4.0
    assert facts["gross_proceeds"].value == 8_000_000.0
    assert {fact.source for fact in result.facts} == {"llm"}


def test_regex_priced_facts_stay_when_the_model_finds_any_priced_term() -> None:
    extractor, _ = _extractor([_llm({"offering_shares": 500_000})])

    result = _extract(extractor, PAR_PRICE)

    facts = {fact.field: fact for fact in result.facts}
    assert _facts(result) == {"offering_price": 1.0, "offering_shares": 500_000.0}
    assert facts["offering_price"].source == "regex"
    assert facts["offering_shares"].source == "llm"


def test_unknown_keys_never_reach_the_facts() -> None:
    extractor, _ = _extractor(
        [_llm({"withdrawn": True, "completed": "yes", "net_proceeds": "5000", "public_offering_price_max": 9, "gross_proceeds": 1_000.0})]
    )

    result = _extract(extractor, ANCHOR_ONLY)

    assert _facts(result) == {"gross_proceeds": 1_000.0}


def test_model_abstaining_on_every_priced_field_overrules_the_regex() -> None:
    # The regex reads a $1.00 par value as the offering price; asked about the same filing, the model finds no price.
    extractor, _ = _extractor(["{}"])

    result = _extract(extractor, PAR_PRICE)

    assert result.extraction_method == "llm"
    assert _facts(result) == {}


def test_a_consistent_regex_triple_survives_a_priced_abstention() -> None:
    extractor, _ = _extractor(["{}"])

    result = _extract(extractor, CONSISTENT)

    assert _facts(result) == {"offering_shares": 1_000_000, "offering_price": 5.0, "gross_proceeds": 5_000_000.0}
    assert {fact.source for fact in result.facts} == {"regex"}


def test_non_priced_regex_facts_survive_an_empty_model_reply() -> None:
    text = "The warrants expire on January 1, 2030. Gross proceeds will fund working capital."
    extractor, _ = _extractor(["{}"])

    result = _extract(extractor, text)

    assert result.extraction_method == "llm"
    assert _facts(result) == {"warrant_expiration": "January 1, 2030"}


@pytest.mark.parametrize(
    "value",
    [0, -5, True, "5,000,000", "1000", float("nan"), float("inf")],
)
def test_values_that_are_not_finite_positive_numbers_are_dropped(value: object) -> None:
    extractor, _ = _extractor([json.dumps({"gross_proceeds": value})])

    result = _extract(extractor, ANCHOR_ONLY)

    assert _facts(result) == {}


@pytest.mark.parametrize(
    "content",
    [
        '{"gross_proceeds": 1200000.5}',
        '```json\n{"gross_proceeds": 1200000.5}\n```',
        '```\n{"gross_proceeds": 1200000.5}\n```',
        'Here is the extracted data in JSON format:\n\n```\n{"gross_proceeds": 1200000.5}\n```\n\nNote that other fields are null.',
    ],
)
def test_parse_tolerates_fences_and_surrounding_prose(content: str) -> None:
    extractor, _ = _extractor([content])

    result = _extract(extractor, ANCHOR_ONLY)

    assert _facts(result) == {"gross_proceeds": 1_200_000.5}


@pytest.mark.parametrize(
    "content",
    ["not json at all", "[1, 2, 3]", "", '{"gross_proceeds": 1e}'],
)
def test_malformed_output_is_llm_error_and_keeps_regex_facts(content: str) -> None:
    extractor, _ = _extractor([content])

    result = _extract(extractor, PAR_PRICE)

    assert result.extraction_method == "llm_error"
    assert result.facts == _regex(PAR_PRICE).facts


def test_transport_failure_is_llm_error_and_keeps_regex_facts() -> None:
    extractor, _ = _extractor([OpenAIError("OpenAI request failed (503): busy", status_code=503)])

    result = _extract(extractor, PAR_PRICE)

    assert result.extraction_method == "llm_error"
    assert result.facts == _regex(PAR_PRICE).facts


def test_warrant_expiration_must_be_a_non_empty_string() -> None:
    text, _ = _extractor([_llm({"warrant_expiration": "January 1, 2030"})])
    numeric, _ = _extractor([_llm({"warrant_expiration": 2030})])
    blank, _ = _extractor([_llm({"warrant_expiration": "   "})])

    assert _facts(_extract(text, ANCHOR_ONLY)) == {"warrant_expiration": "January 1, 2030"}
    assert _facts(_extract(numeric, ANCHOR_ONLY)) == {}
    assert _facts(_extract(blank, ANCHOR_ONLY)) == {}


def test_model_breaking_a_consistent_regex_triple_restores_the_regex_triple() -> None:
    extractor, _ = _extractor([_llm({"offering_shares": 999})])

    result = _extract(extractor, CONSISTENT)

    assert _facts(result) == {"offering_shares": 1_000_000, "offering_price": 5.0, "gross_proceeds": 5_000_000.0}
    assert {fact.source for fact in result.facts} == {"regex"}
    assert all(fact.validation_passed for fact in result.facts)


def test_model_can_repair_an_inconsistent_regex_triple() -> None:
    extractor, _ = _extractor([_llm({"gross_proceeds": 5_000_000})])

    result = _extract(extractor, INCONSISTENT)

    facts = {fact.field: fact for fact in result.facts}
    assert _facts(result) == {"offering_shares": 1_000_000, "offering_price": 5.0, "gross_proceeds": 5_000_000.0}
    assert facts["gross_proceeds"].source == "llm"
    assert all(fact.validation_passed for fact in result.facts)


def test_model_receives_json_mode_and_a_bounded_window_of_the_filing() -> None:
    # Head 3_000 + the gross-proceeds neighborhood 1_014 fits; adding the warrant neighborhood does not.
    extractor, transport = _extractor([_llm({"gross_proceeds": 1})], max_input_chars=4_500)

    _extract(extractor, LONG_FILING, form_type="424B5")

    call = transport.calls[0]
    user_text = call.messages[1]["content"]
    assert call.json_mode is True
    assert "424B5" in user_text
    filing_window = user_text.split("\n", 1)[1]
    assert filing_window.startswith("x" * HEAD)
    assert "GROSS PROCEEDS" in user_text
    assert "warrant exercise price is $3.00" not in user_text
    assert len(user_text) <= 4_500 + len("\n[…]\n")


def test_input_budget_decides_how_much_of_a_long_filing_is_sent() -> None:
    wide, wide_transport = _extractor(["{}"], max_input_chars=12_000)
    narrow, narrow_transport = _extractor(["{}"], max_input_chars=4_000)

    _extract(narrow, LONG_FILING)
    _extract(wide, LONG_FILING)

    assert "GROSS PROCEEDS" not in _user_text(narrow_transport)
    assert "GROSS PROCEEDS" in _user_text(wide_transport)
    assert "warrant exercise price is $3.00" in _user_text(wide_transport)


def test_api_key_never_appears_in_logs_for_a_failed_call(caplog: pytest.LogCaptureFixture) -> None:
    extractor, _ = _extractor([OpenAIError("OpenAI request failed (401): bad key", status_code=401)])

    with caplog.at_level("WARNING"):
        _extract(extractor, PAR_PRICE)

    assert "LLM extraction failed" in caplog.text
    assert "test-key" not in caplog.text


def test_retryable_failures_are_retried_until_the_call_succeeds() -> None:
    sleeps: list[float] = []
    extractor, transport = _extractor(
        [OpenAIError("OpenAI request failed (429): busy", status_code=429), OpenAIError("OpenAI request failed (503): down", status_code=503), _llm({"gross_proceeds": 5.0})],
        max_attempts=3,
        sleep=sleeps.append,
    )

    result = _extract(extractor, ANCHOR_ONLY)

    assert _facts(result) == {"gross_proceeds": 5.0}
    assert len(transport.calls) == 3
    assert sleeps == [1.0, 2.0]


def test_transport_failure_is_retried() -> None:
    extractor, transport = _extractor([OpenAIError("OpenAI request failed"), _llm({"gross_proceeds": 5.0})])

    result = _extract(extractor, ANCHOR_ONLY)

    assert _facts(result) == {"gross_proceeds": 5.0}
    assert len(transport.calls) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_client_errors_are_not_retried(status: int) -> None:
    extractor, transport = _extractor([OpenAIError(f"OpenAI request failed ({status})", status_code=status)])

    result = _extract(extractor, PAR_PRICE)

    assert len(transport.calls) == 1
    assert result.extraction_method == "llm_error"
    assert result.facts == _regex(PAR_PRICE).facts


def test_persistent_failure_stops_after_max_attempts() -> None:
    sleeps: list[float] = []
    extractor, transport = _extractor(
        [OpenAIError("OpenAI request failed (503): down", status_code=503)], max_attempts=3, sleep=sleeps.append
    )

    result = _extract(extractor, PAR_PRICE)

    assert len(transport.calls) == 3
    assert sleeps == [1.0, 2.0]
    assert result.extraction_method == "llm_error"
    assert result.facts == _regex(PAR_PRICE).facts


def test_malformed_output_is_not_retried() -> None:
    extractor, transport = _extractor(["not json at all"])

    result = _extract(extractor, ANCHOR_ONLY)

    assert len(transport.calls) == 1
    assert result.extraction_method == "llm_error"


def _two_tier(answers: list[str | OpenAIError], *, sleep: Callable[[float], None] = lambda _seconds: None) -> tuple[LLMExtractor, FakeTransport]:
    return _extractor(answers, verify_model="vendor/tier-two", sleep=sleep)


def test_tier_two_confirms_and_replaces_the_tier_one_gross_proceeds() -> None:
    extractor, transport = _two_tier([_llm({"gross_proceeds": 938_725.5}), '{"gross_proceeds": 978000}'])

    result = _extract(extractor, ANCHOR_ONLY)

    gross = {fact.field: fact for fact in result.facts}["gross_proceeds"]
    assert gross.value == 978_000.0
    assert gross.source == "llm_verified"
    assert gross.confidence == 0.9
    assert result.extraction_method == "llm_verified"
    assert [call.model for call in transport.calls] == [MODEL, "vendor/tier-two"]
    assert all(call.json_mode for call in transport.calls)


@pytest.mark.parametrize("answer", ['{"gross_proceeds": null}', "{}", '{"gross_proceeds": 0}'])
def test_tier_two_finding_nothing_downgrades_the_tier_one_value(answer: str) -> None:
    extractor, _ = _two_tier([_llm({"gross_proceeds": 200_000_000.0}), answer])

    result = _extract(extractor, ANCHOR_ONLY)

    gross = {fact.field: fact for fact in result.facts}["gross_proceeds"]
    assert gross.value == 200_000_000.0
    assert gross.source == "llm"
    assert gross.confidence == 0.5
    assert result.extraction_method == "llm"


def test_tier_two_failure_keeps_the_tier_one_value_and_is_not_retried() -> None:
    sleeps: list[float] = []
    extractor, transport = _two_tier(
        [_llm({"gross_proceeds": 200_000_000.0}), OpenAIError("OpenAI request failed (503): down", status_code=503)], sleep=sleeps.append
    )

    result = _extract(extractor, ANCHOR_ONLY)

    gross = {fact.field: fact for fact in result.facts}["gross_proceeds"]
    assert len(transport.calls) == 2
    assert sleeps == []
    assert gross.value == 200_000_000.0
    assert gross.source == "llm"
    assert gross.confidence == 0.7
    assert result.extraction_method == "llm"


def test_tier_two_is_skipped_without_a_tier_one_gross_proceeds() -> None:
    extractor, transport = _two_tier([_llm({"offering_shares": 10.0}), '{"gross_proceeds": 1}'])

    result = _extract(extractor, ANCHOR_ONLY)

    assert [call.model for call in transport.calls] == [MODEL]
    assert result.extraction_method == "llm"


def test_tier_two_is_skipped_when_no_verify_model_is_configured() -> None:
    extractor, transport = _extractor([_llm({"gross_proceeds": 5.0}), '{"gross_proceeds": 6}'])

    result = _extract(extractor, ANCHOR_ONLY)

    assert len(transport.calls) == 1
    assert _facts(result) == {"gross_proceeds": 5.0}


def test_tier_two_reads_a_narrower_proceeds_only_window() -> None:
    extractor, transport = _two_tier([_llm({"gross_proceeds": 5.0}), '{"gross_proceeds": 5}'])

    _extract(extractor, LONG_FILING)

    assert "warrant exercise price is $3.00" in _user_text(transport, 0)
    tier_two_text = _user_text(transport, 1)
    assert "GROSS PROCEEDS" in tier_two_text
    assert "warrant exercise price is $3.00" not in tier_two_text
    assert len(tier_two_text) < len(_user_text(transport, 0))


def _settings(**overrides: object) -> Settings:
    return Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=":memory:",
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=False,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
        enable_extraction=True,
        **overrides,
    )


def test_factory_without_the_llm_keeps_the_legacy_regex_only_pipeline() -> None:
    pipeline = extraction_pipeline_for_settings(_settings())

    low = pipeline.extract(accession="0000000000-26-000101", form_type="S-3", text=ANCHOR_ONLY)
    high = pipeline.extract(accession="0001839882-26-021914", form_type="424B2", text=CONSISTENT)

    assert low.extraction_method == "llm_fallback"
    assert high.extraction_method == "deterministic"


def test_factory_with_the_llm_consults_it_even_when_the_regex_is_confident(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([_llm({"gross_proceeds": 5_000_000.0})])
    monkeypatch.setattr(extraction_llm, "create_chat_completion", transport)
    settings = _settings(
        extraction_llm_enabled=True,
        extraction_llm_api_key="secret-key",
        extraction_llm_model="vendor/model-a",
        extraction_llm_base_url="https://llm.test/v1/openai",
        extraction_llm_verify_model="",
    )

    result = extraction_pipeline_for_settings(settings).extract(accession="0001839882-26-021914", form_type="424B2", text=CONSISTENT)

    assert [call.model for call in transport.calls] == ["vendor/model-a"]
    assert result.extraction_method == "llm"


def test_factory_defaults_call_deepinfra_with_the_two_approved_models(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([_llm({"gross_proceeds": 5_000_000.0}), '{"gross_proceeds": 5000000}'])
    seen_base_urls: list[str] = []
    real_call = transport.__call__

    def recording_call(*, cfg: OpenAIConfig, messages: list[dict[str, str]], json_mode: bool = False) -> str:
        seen_base_urls.append(cfg.base_url)
        return real_call(cfg=cfg, messages=messages, json_mode=json_mode)

    monkeypatch.setattr(extraction_llm, "create_chat_completion", recording_call)
    settings = _settings(extraction_llm_enabled=True, extraction_llm_api_key="secret-key")

    result = extraction_pipeline_for_settings(settings).extract(accession="0001839882-26-021914", form_type="424B2", text=CONSISTENT)

    assert [call.model for call in transport.calls] == [
        "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo",
        "deepseek-ai/DeepSeek-V3.2",
    ]
    assert seen_base_urls == ["https://api.deepinfra.com/v1/openai"] * 2
    assert result.extraction_method == "llm_verified"


HUGE = "9" * 400


def _openai_config() -> OpenAIConfig:
    return OpenAIConfig(api_key="test-key", model=MODEL, max_output_tokens=600, temperature=0.0, timeout_seconds=5.0)


def test_oversized_integer_in_a_tier_one_reply_is_dropped_without_raising() -> None:
    extractor, _ = _extractor(['{"offering_shares": 1000, "gross_proceeds": ' + HUGE + "}"])

    result = _extract(extractor, ANCHOR_ONLY)

    assert result.extraction_method == "llm"
    assert _facts(result) == {"offering_shares": 1_000.0}


def test_oversized_integer_in_a_tier_two_reply_counts_as_nothing_found() -> None:
    extractor, _ = _two_tier([_llm({"gross_proceeds": 5_000_000}), '{"gross_proceeds": ' + HUGE + "}"])

    result = _extract(extractor, ANCHOR_ONLY)

    gross = {fact.field: fact for fact in result.facts}["gross_proceeds"]
    assert result.extraction_method == "llm"
    assert gross.value == 5_000_000.0
    assert gross.confidence == 0.5


def test_deeply_nested_reply_is_llm_error_without_raising() -> None:
    extractor, _ = _extractor(['{"gross_proceeds": ' + "[" * 3000 + "]" * 3000 + "}"])

    result = _extract(extractor, PAR_PRICE)

    assert result.extraction_method == "llm_error"
    assert result.facts == _regex(PAR_PRICE).facts


@pytest.mark.parametrize(("field", "value"), [("max_input_chars", 0), ("max_attempts", 0)])
def test_extractor_config_refuses_out_of_range_values(field: str, value: int) -> None:
    with pytest.raises(ValueError, match=field):
        LLMExtractionConfig(openai=_openai_config(), **{field: value})


def test_restoring_the_regex_triple_after_tier_two_is_not_stamped_llm_verified() -> None:
    extractor, _ = _two_tier([_llm({"gross_proceeds": 1_000_000}), '{"gross_proceeds": 1000}'])

    result = _extract(extractor, CONSISTENT)

    assert _facts(result) == {"offering_shares": 1_000_000, "offering_price": 5.0, "gross_proceeds": 5_000_000.0}
    assert {fact.source for fact in result.facts} == {"regex"}
    assert result.extraction_method == "llm"


def test_settings_repr_omits_the_llm_api_key() -> None:
    settings = _settings(extraction_llm_enabled=True, extraction_llm_api_key="secret-key")

    assert settings.extraction_llm_api_key == "secret-key"
    assert "secret-key" not in repr(settings)


def test_failure_log_names_the_cause_type(caplog: pytest.LogCaptureFixture) -> None:
    error = OpenAIError("OpenAI request failed")
    error.__cause__ = httpx.ConnectError("connection refused")
    extractor, _ = _extractor([error])

    with caplog.at_level("WARNING"):
        _extract(extractor, PAR_PRICE)

    assert "LLM extraction failed" in caplog.text
    assert "status=None" in caplog.text
    assert "cause=ConnectError" in caplog.text


TOO_MANY_DIGITS = "9" * 4301
PRICE_AND_GROSS = "The offering price is $4.00 per share. The aggregate offering price is $10,000,000. Warrants expire on January 1, 2030."


def test_integer_too_long_for_the_json_decoder_is_llm_error_without_raising() -> None:
    extractor, _ = _extractor(['{"gross_proceeds": ' + TOO_MANY_DIGITS + "}"])

    result = _extract(extractor, PAR_PRICE)

    assert result.extraction_method == "llm_error"
    assert result.facts == _regex(PAR_PRICE).facts


def test_integer_too_long_in_a_tier_two_reply_leaves_the_tier_one_value() -> None:
    extractor, _ = _two_tier([_llm({"gross_proceeds": 5_000_000.0}), '{"gross_proceeds": ' + TOO_MANY_DIGITS + "}"])

    result = _extract(extractor, ANCHOR_ONLY)

    assert _facts(result) == {"gross_proceeds": 5_000_000.0}
    assert {fact.field: fact for fact in result.facts}["gross_proceeds"].confidence == 0.7
    assert result.extraction_method == "llm"


def test_model_returning_only_warrant_terms_overrules_the_regex_priced_facts() -> None:
    extractor, _ = _extractor([_llm({"warrant_expiration": "January 1, 2030"})])

    result = _extract(extractor, PRICE_AND_GROSS)

    assert set(_facts(_regex(PRICE_AND_GROSS))) == {"offering_price", "gross_proceeds", "warrant_expiration"}
    assert _facts(result) == {"warrant_expiration": "January 1, 2030"}


def test_tier_two_failure_log_names_the_cause_type(caplog: pytest.LogCaptureFixture) -> None:
    error = OpenAIError("OpenAI request failed")
    error.__cause__ = httpx.ReadTimeout("timed out")
    extractor, _ = _two_tier([_llm({"gross_proceeds": 5_000_000.0}), error])

    with caplog.at_level("WARNING"):
        result = _extract(extractor, ANCHOR_ONLY)

    assert result.extraction_method == "llm"
    assert "LLM gross-proceeds verification failed" in caplog.text
    assert "cause=ReadTimeout" in caplog.text


@pytest.mark.parametrize("value", ["inf", "nan"])
def test_extractor_config_refuses_a_non_finite_timeout(value: str) -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        LLMExtractionConfig(openai=replace(_openai_config(), timeout_seconds=float(value)))


@pytest.mark.parametrize("key", ["secr\u00e9t", "secret key"])
def test_extractor_config_refuses_a_key_that_cannot_be_sent(key: str) -> None:
    with pytest.raises(ValueError, match="api_key"):
        LLMExtractionConfig(openai=replace(_openai_config(), api_key=key))


def test_unusable_priced_value_counts_as_no_priced_term() -> None:
    extractor, _ = _extractor([_llm({"gross_proceeds": "n/a"})])

    result = _extract(extractor, PAR_PRICE)

    assert _facts(result) == {}


def test_extractor_config_refuses_an_empty_key() -> None:
    with pytest.raises(ValueError, match="api_key"):
        LLMExtractionConfig(openai=replace(_openai_config(), api_key=""))
