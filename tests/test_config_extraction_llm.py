from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from eqi import extraction_llm
from eqi.ai_openai import OpenAIConfig
from eqi.config import load_settings
from eqi.extraction import extraction_pipeline_for_settings

LLM_ENV = (
    "EQI_EXTRACTION_LLM_ENABLED",
    "EQI_EXTRACTION_LLM_API_KEY",
    "EQI_EXTRACTION_LLM_BASE_URL",
    "EQI_EXTRACTION_LLM_MODEL",
    "EQI_EXTRACTION_LLM_VERIFY_MODEL",
    "EQI_EXTRACTION_LLM_TIMEOUT_SECONDS",
    "EQI_EXTRACTION_LLM_MAX_ATTEMPTS",
    "EQI_EXTRACTION_LLM_MAX_INPUT_CHARS",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    for name in LLM_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("EQI_ENABLE_EXTRACTION", raising=False)


def test_llm_extraction_is_disabled_unless_enabled(clean_env: Callable[[], None]) -> None:
    assert load_settings().extraction_llm_enabled is False


@pytest.mark.usefixtures("clean_env")
def test_settings_repr_omits_the_llm_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EQI_EXTRACTION_LLM_API_KEY", "secret-key")

    settings = load_settings()

    assert settings.extraction_llm_api_key == "secret-key"
    assert "secret-key" not in repr(settings)


@pytest.mark.usefixtures("clean_env")
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The underwriters have an option to purchase additional shares. Gross proceeds will fund clinical trials.", {}),
        (
            (
                "This prospectus relates to the offering of up to 1,000,000 shares of common stock. "
                "The offering price is $5.00 per share. The aggregate offering price is $5,000,000. "
                "Gross proceeds before expenses are approximately $5,000,000."
            ),
            {"offering_shares": 1_000_000.0, "offering_price": 5.0, "gross_proceeds": 5_000_000.0},
        ),
    ],
    ids=["low-confidence", "high-confidence"],
)
def test_disabled_factory_does_not_call_the_model(
    monkeypatch: pytest.MonkeyPatch, text: str, expected: Mapping[str, float],
) -> None:
    def unexpected_call(
        *, cfg: OpenAIConfig, messages: list[dict[str, str]], json_mode: bool = False,
    ) -> str:
        raise AssertionError(
            f"Disabled model was invoked: {cfg.model}, {len(messages)} messages, json_mode={json_mode}"
        )

    monkeypatch.setenv("EQI_EXTRACTION_LLM_API_KEY", "secret-key")
    monkeypatch.setattr(extraction_llm, "create_chat_completion", unexpected_call)
    pipeline = extraction_pipeline_for_settings(load_settings())

    result = pipeline.extract(accession="0000000000-26-000101", form_type="424B5", text=text)

    assert {fact.field: fact.value for fact in result.facts} == expected


def test_env_round_trips_into_settings(monkeypatch: pytest.MonkeyPatch, clean_env: Callable[[], None]) -> None:
    monkeypatch.setenv("EQI_EXTRACTION_LLM_ENABLED", "yes")
    monkeypatch.setenv("EQI_ENABLE_EXTRACTION", "true")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_API_KEY", "secret-key")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_BASE_URL", "https://llm.test/v1/openai")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_MODEL", "vendor/model-a")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_VERIFY_MODEL", "")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_TIMEOUT_SECONDS", "12.5")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_MAX_INPUT_CHARS", "9000")

    settings = load_settings()

    assert settings.extraction_llm_enabled is True
    assert settings.extraction_llm_api_key == "secret-key"
    assert settings.extraction_llm_base_url == "https://llm.test/v1/openai"
    assert settings.extraction_llm_model == "vendor/model-a"
    assert settings.extraction_llm_verify_model == ""
    assert settings.extraction_llm_timeout_seconds == 12.5
    assert settings.extraction_llm_max_attempts == 5
    assert settings.extraction_llm_max_input_chars == 9000


def test_enabled_without_api_key_names_the_variable(monkeypatch: pytest.MonkeyPatch, clean_env: Callable[[], None]) -> None:
    monkeypatch.setenv("EQI_EXTRACTION_LLM_ENABLED", "true")
    monkeypatch.setenv("EQI_ENABLE_EXTRACTION", "true")

    with pytest.raises(ValueError, match="EQI_EXTRACTION_LLM_API_KEY"):
        load_settings()


def test_enabled_without_model_names_the_variable(monkeypatch: pytest.MonkeyPatch, clean_env: Callable[[], None]) -> None:
    monkeypatch.setenv("EQI_EXTRACTION_LLM_ENABLED", "true")
    monkeypatch.setenv("EQI_ENABLE_EXTRACTION", "true")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_API_KEY", "secret-key")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_MODEL", "")

    with pytest.raises(ValueError, match="EQI_EXTRACTION_LLM_MODEL"):
        load_settings()


def test_enabled_without_extraction_names_the_flag(monkeypatch: pytest.MonkeyPatch, clean_env: Callable[[], None]) -> None:
    monkeypatch.setenv("EQI_EXTRACTION_LLM_ENABLED", "true")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_API_KEY", "secret-key")

    with pytest.raises(ValueError, match="EQI_ENABLE_EXTRACTION"):
        load_settings()


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("EQI_EXTRACTION_LLM_MAX_INPUT_CHARS", "0"),
        ("EQI_EXTRACTION_LLM_MAX_INPUT_CHARS", "-5"),
        ("EQI_EXTRACTION_LLM_TIMEOUT_SECONDS", "0"),
        ("EQI_EXTRACTION_LLM_MAX_ATTEMPTS", "0"),
    ],
)
def test_enabled_with_an_out_of_range_number_names_the_variable(
    monkeypatch: pytest.MonkeyPatch,
    clean_env: Callable[[], None],
    variable: str,
    value: str,
) -> None:
    monkeypatch.setenv("EQI_EXTRACTION_LLM_ENABLED", "true")
    monkeypatch.setenv("EQI_ENABLE_EXTRACTION", "true")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_API_KEY", "secret-key")
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValueError, match=variable):
        load_settings()


@pytest.mark.parametrize("value", ["inf", "nan"])
def test_enabled_with_a_non_finite_timeout_names_the_variable(
    monkeypatch: pytest.MonkeyPatch,
    clean_env: Callable[[], None],
    value: str,
) -> None:
    monkeypatch.setenv("EQI_EXTRACTION_LLM_ENABLED", "true")
    monkeypatch.setenv("EQI_ENABLE_EXTRACTION", "true")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_API_KEY", "secret-key")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_TIMEOUT_SECONDS", value)

    with pytest.raises(ValueError, match="EQI_EXTRACTION_LLM_TIMEOUT_SECONDS"):
        load_settings()


@pytest.mark.parametrize("key", ["secr\u00e9t", "secret key", "secret\nkey"])
def test_enabled_with_a_key_that_cannot_be_sent_names_the_variable(
    monkeypatch: pytest.MonkeyPatch,
    clean_env: Callable[[], None],
    key: str,
) -> None:
    monkeypatch.setenv("EQI_EXTRACTION_LLM_ENABLED", "true")
    monkeypatch.setenv("EQI_ENABLE_EXTRACTION", "true")
    monkeypatch.setenv("EQI_EXTRACTION_LLM_API_KEY", key)

    with pytest.raises(ValueError, match="EQI_EXTRACTION_LLM_API_KEY"):
        load_settings()
