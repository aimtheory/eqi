import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from eqi.ai_openai import OpenAIConfig, create_response
from eqi.config import load_settings
from eqi.extraction import ExtractionPipeline


@pytest.fixture(autouse=True)
def extraction_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("EQI_LLM_EXTRACTION_ENABLED", "true")
    monkeypatch.setenv("EQI_DEEPINFRA_API_KEY", "test-extraction-key")
    monkeypatch.setenv("EQI_CACHE_DB_PATH", str(tmp_path / "cache.sqlite"))
    monkeypatch.setenv("EQI_FILING_DOC_CACHE_DIR", str(tmp_path / "filings"))
    for key in ("EQI_LLM_TIER1_MODEL", "EQI_LLM_TIER2_MODEL", "EQI_LLM_MAX_TEXT_CHARS"):
        monkeypatch.delenv(key, raising=False)


def completion(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        request=httpx.Request("POST", "https://api.deepinfra.com/v1/openai/chat/completions"),
        json={"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]},
    )


def test_pipeline_merges_missing_facts_when_tier1_succeeds() -> None:
    # Given: one regex fact, plus all seven LLM fields (a conflicting price must not win).
    text = "The offering price is $2.00 per share. More terms in a table."
    fields = {
        "offering_shares": 100,
        "offering_price": 9.0,
        "gross_proceeds": 200.0,
        "warrant_exercise_price": 3.0,
        "warrant_expiration": "January 1, 2027",
        "convertible_principal": 1000.0,
        "convertible_conversion_price": 4.0,
    }
    with patch("httpx.Client.post", side_effect=[completion(json.dumps(fields)), completion('{"gross_proceeds":200}')]) as post:
        # When: extracting through the real pipeline and HTTP adapter.
        result = ExtractionPipeline().extract(accession="test", form_type="424B3", text=text)
    # Then: missed fields are filled, regex precedence and provenance are retained.
    facts = {fact.field: fact for fact in result.facts}
    assert {name: fact.value for name, fact in facts.items()} == {**fields, "offering_price": 2.0}
    assert facts["offering_price"].source == "regex"
    assert facts["offering_shares"].source == "llm_tier1"
    assert result.extraction_method == "llm_fallback"
    assert result.accession == "test"
    assert result.overall_confidence > 0
    assert all(fact.validation_passed for fact in result.facts)
    assert [call.kwargs["json"]["model"] for call in post.call_args_list] == [
        "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo", "deepseek-ai/DeepSeek-V3.2",
    ]
    assert all(call.args[0] == "https://api.deepinfra.com/v1/openai/chat/completions" for call in post.call_args_list)
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer test-extraction-key"
    assert post.call_args.kwargs["json"]["messages"] == post.call_args_list[0].kwargs["json"]["messages"]
    assert post.call_args.kwargs["json"]["max_tokens"] > 0
    assert "input" not in post.call_args.kwargs["json"]


@pytest.mark.parametrize("content", ["not JSON", "{}", "[]", '{"offering_shares":true}',
    '{"offering_shares":1.5}', '{"offering_price":-1}', '{"gross_proceeds":1e999}',
    '{"offering_price":"2"}', '{"gross_proceeds":null}', '{"unknown":100}'])
def test_pipeline_keeps_regex_when_response_has_no_valid_facts(content: str) -> None:
    # Given: a low-confidence regex result and an unusable model response.
    with patch("httpx.Client.post", return_value=completion(content)):
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="S-3", text="Offering price is $2.00 per share.")
    # Then
    assert [(fact.field, fact.value, fact.source) for fact in result.facts] == [("offering_price", 2.0, "regex")]
    assert result.extraction_method == "llm_fallback"
    assert result.overall_confidence == 0.65


@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.ConnectError("offline")])
def test_pipeline_keeps_regex_when_request_fails(error: httpx.HTTPError) -> None:
    # Given
    with patch("httpx.Client.post", side_effect=error):
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="S-3", text="Offering price is $2.00 per share.")
    # Then
    assert [(fact.field, fact.value) for fact in result.facts] == [("offering_price", 2.0)]


@pytest.mark.parametrize("response", [
    httpx.Response(429, request=httpx.Request("POST", "https://api.deepinfra.com")),
    httpx.Response(200, request=httpx.Request("POST", "https://api.deepinfra.com"), json={"choices": []}),
    httpx.Response(200, request=httpx.Request("POST", "https://api.deepinfra.com"), json={"choices": [{"message": {"content": None}}]}),
])
def test_pipeline_falls_back_when_provider_rejects_or_malforms_response(response: httpx.Response) -> None:
    # Given
    with patch("httpx.Client.post", return_value=response):
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="424B3", text="Table of terms")
    # Then
    assert result.facts == []


def test_tier2_overrides_net_proceeds_when_values_disagree() -> None:
    # Given: Tier 1 confuses net with gross; Tier 2 reports the gross.
    with patch("httpx.Client.post", side_effect=[completion('{"gross_proceeds":985000}'), completion('{"gross_proceeds":1000000,"offering_price":999}')]):
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="424B2", text="Table of terms")
    # Then: only gross is taken from the verifier, not its other fields.
    assert [(fact.field, fact.value, fact.source) for fact in result.facts] == [("gross_proceeds", 1000000.0, "llm_tier2")]


def test_tier2_ignores_invalid_fields_outside_gross_verification() -> None:
    # Given: the verifier's gross is valid but unrelated fields are malformed.
    with patch("httpx.Client.post", side_effect=[completion('{"gross_proceeds":985000}'), completion('{"gross_proceeds":1000000,"offering_shares":1.5,"offering_price":"unknown"}')]):
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="424B2", text="Terms table")
    # Then
    assert [(fact.field, fact.value) for fact in result.facts] == [("gross_proceeds", 1000000.0)]


@pytest.mark.parametrize("verification", [completion("{}"), completion("invalid"), httpx.ReadTimeout("slow")])
def test_pipeline_keeps_regex_when_tier2_fails(verification: httpx.Response | httpx.HTTPError) -> None:
    # Given: verification is unavailable, so unverified Tier 1 must not leak into output.
    with patch("httpx.Client.post", side_effect=[completion('{"gross_proceeds":985000}'), verification]):
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="424B2", text="Offering price is $2.00 per share.")
    # Then
    assert [(fact.field, fact.value) for fact in result.facts] == [("offering_price", 2.0)]


@pytest.mark.parametrize("enabled,key", [(None, "key"), ("false", "key"), ("true", ""), ("true", "   ")])
def test_pipeline_makes_no_request_when_gate_is_closed(monkeypatch: pytest.MonkeyPatch, enabled: str | None, key: str) -> None:
    # Given
    if enabled is None:
        monkeypatch.delenv("EQI_LLM_EXTRACTION_ENABLED", raising=False)
    else:
        monkeypatch.setenv("EQI_LLM_EXTRACTION_ENABLED", enabled)
    monkeypatch.setenv("EQI_DEEPINFRA_API_KEY", key)
    with patch("httpx.Client.post", side_effect=AssertionError("network forbidden")) as post:
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="S-3", text="No terms")
    # Then
    assert result.facts == []
    assert result.extraction_method == "llm_fallback"
    post.assert_not_called()


def test_pipeline_uses_configured_models_and_bounded_text(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: overrides distinct from the defaults.
    monkeypatch.setenv("EQI_LLM_TIER1_MODEL", "test/extract")
    monkeypatch.setenv("EQI_LLM_TIER2_MODEL", "test/verify")
    monkeypatch.setenv("EQI_LLM_MAX_TEXT_CHARS", "12")
    with patch("httpx.Client.post", side_effect=[completion('{"gross_proceeds":100}'), completion('{"gross_proceeds":200}')]) as post:
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="424B3", text="x" * 12 + "PRIVATE_TAIL")
    # Then
    assert result.facts[0].value == 200.0
    assert [call.kwargs["json"]["model"] for call in post.call_args_list] == ["test/extract", "test/verify"]
    assert all(call.kwargs["json"]["messages"][1]["content"].endswith("x" * 12) for call in post.call_args_list)
    assert all("PRIVATE_TAIL" not in call.kwargs["json"]["messages"][1]["content"] for call in post.call_args_list)


def test_openai_chat_path_remains_responses_api() -> None:
    # Given: the existing chat config has no DeepInfra selection.
    cfg = OpenAIConfig(api_key="chat-key", model="chat-model", max_output_tokens=20, temperature=0, timeout_seconds=5)
    response = httpx.Response(200, request=httpx.Request("POST", "https://api.openai.com/v1/responses"),
        json={"output": [{"type": "message", "content": [{"type": "output_text", "text": "answer"}]}]})
    with patch("httpx.Client.post", return_value=response) as post:
        # When
        answer = create_response(cfg=cfg, messages=[{"role": "user", "content": "question"}])
    # Then
    assert answer == "answer"
    assert post.call_args.args[0] == "https://api.openai.com/v1/responses"
    assert "input" in post.call_args.kwargs["json"]


def test_settings_exposes_extraction_config() -> None:
    # Given: the isolated extraction environment.
    # When
    settings = load_settings()
    # Then
    assert settings.llm_extraction_enabled is True
    assert settings.deepinfra_api_key == "test-extraction-key"
    assert settings.llm_max_text_chars == 5000


@pytest.mark.parametrize("content", ['{"warrant_exercise_price":3}', '```json\n{"warrant_exercise_price":3}\n```'])
def test_tier1_enriches_without_verifier_when_gross_is_absent(content: str) -> None:
    # Given: valid terms without proceeds, including the benchmark's fenced output.
    with patch("httpx.Client.post", return_value=completion(content)) as post:
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="S-3", text="Terms table")
    # Then
    assert [(fact.field, fact.value, fact.source) for fact in result.facts] == [("warrant_exercise_price", 3.0, "llm_tier1")]
    post.assert_called_once()


def test_pipeline_bounds_default_excerpt_to_5000_characters() -> None:
    # Given
    with patch("httpx.Client.post", return_value=completion('{"offering_price":2}')) as post:
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="424B3", text="x" * 5000 + "PRIVATE_TAIL")
    # Then
    assert result.facts[0].value == 2.0
    assert post.call_args.kwargs["json"]["messages"][1]["content"].endswith("x" * 5000)
    assert "PRIVATE_TAIL" not in post.call_args.kwargs["json"]["messages"][1]["content"]


def test_pipeline_validates_inconsistent_llm_terms() -> None:
    # Given: both models report proceeds inconsistent with shares times price.
    with patch("httpx.Client.post", side_effect=[completion('{"offering_shares":100,"offering_price":2,"gross_proceeds":1000}'), completion('{"gross_proceeds":1000}')]):
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="424B3", text="Terms table")
    # Then
    assert result.overall_confidence < 0.7
    assert all(not fact.validation_passed for fact in result.facts)


@pytest.mark.parametrize("limit", ["0", "-1"])
def test_pipeline_skips_request_when_text_limit_is_nonpositive(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    # Given
    monkeypatch.setenv("EQI_LLM_MAX_TEXT_CHARS", limit)
    with patch("httpx.Client.post", side_effect=AssertionError("network forbidden")) as post:
        # When
        result = ExtractionPipeline().extract(accession="test", form_type="424B3", text="Terms table")
    # Then
    assert result.facts == []
    post.assert_not_called()
