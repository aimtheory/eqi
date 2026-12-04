from __future__ import annotations

from collections.abc import Callable
import json
import math
import time
from typing import Protocol

from eqi.ai_openai import OpenAIConfig, OpenAIError, create_chat_completion


NUMERIC_FIELDS: tuple[str, ...] = (
    "offering_shares",
    "offering_price",
    "gross_proceeds",
    "warrant_exercise_price",
    "convertible_principal",
    "convertible_conversion_price",
)
TEXT_FIELDS: tuple[str, ...] = ("warrant_expiration",)
# Canonical field order for prompts, parsing and persisted facts.
EXTRACTION_FIELDS: tuple[str, ...] = NUMERIC_FIELDS + TEXT_FIELDS

TIER1_MAX_OUTPUT_TOKENS = 600
VERIFY_MAX_OUTPUT_TOKENS = 200
VERIFY_WINDOW_CHARS = 6_000
RETRY_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)

TIER1_SYSTEM_PROMPT = (
    "You extract offering terms from SEC filing text. "
    "Return a JSON object with exactly these keys: "
    + ", ".join(EXTRACTION_FIELDS)
    + ". Use a number when the filing explicitly states the value for the offering this filing "
    "announces or prices; otherwise null. Never infer or calculate a value. "
    "offering_shares is the number of shares offered. "
    "offering_price is the public offering price per share of this offering: never a last reported sale price "
    "or market price, never a note principal amount or a par value. "
    "gross_proceeds is the total gross proceeds before underwriting discounts and expenses, never the net proceeds. "
    "When the text gives an amount with a word such as million or billion, return the full dollar amount "
    "(for example $75 million is 75000000). "
    "When the pricing is blank, undetermined or marked subject to completion, return null for offering_price "
    "and gross_proceeds. "
    "warrant_exercise_price and warrant_expiration describe warrants, including pre-funded warrants, offered to "
    "investors in this offering, not options granted to directors, officers or advisers; warrant_expiration is a date. "
    "convertible_principal is the aggregate principal amount of convertible notes offered. "
    "convertible_conversion_price is the conversion price per share. "
    "Ignore numbers from mergers, exchange ratios, preferred stock and prior offerings. "
    "If this filing does not announce or price an offering, return null for every key."
)
VERIFY_SYSTEM_PROMPT = (
    "You verify one fact in SEC filing text. "
    "Return a JSON object with exactly one key, gross_proceeds: the total gross proceeds of the offering "
    "before underwriting discounts and expenses, as a number, or null when the text does not state it. "
    "Never the net proceeds and never a note principal amount."
)


class ChatTransport(Protocol):
    def __call__(self, *, cfg: OpenAIConfig, messages: list[dict[str, str]], json_mode: bool = False) -> str: ...


def tier1_messages(*, form_type: str, windows: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": TIER1_SYSTEM_PROMPT},
        {"role": "user", "content": f"SEC filing (form type {form_type}):\n{windows}"},
    ]


def verify_messages(*, windows: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": VERIFY_SYSTEM_PROMPT},
        {"role": "user", "content": f"SEC filing excerpt:\n{windows}"},
    ]


def chat_with_retry(
    *,
    cfg: OpenAIConfig,
    messages: list[dict[str, str]],
    max_attempts: int,
    transport: ChatTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Call the chat endpoint in JSON mode, retrying throttling, server and transport failures."""
    call = transport or create_chat_completion
    attempt = 1
    while True:
        try:
            return call(cfg=cfg, messages=messages, json_mode=True)
        except OpenAIError as exc:
            if not exc.retryable or attempt >= max_attempts:
                raise
            sleep(RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)])
            attempt += 1


def parse_extraction_fields(content: str) -> dict[str, float | str]:
    """Validate the Tier 1 JSON into the known fields; everything else is dropped."""
    payload = _json_object(content)
    fields: dict[str, float | str] = {}
    for name in EXTRACTION_FIELDS:
        if name not in payload:
            continue
        value = payload[name]
        if name in NUMERIC_FIELDS:
            number = _positive_number(value)
            if number is not None:
                fields[name] = number
        elif isinstance(value, str) and value.strip():
            fields[name] = value.strip()
    return fields


def parse_verified_gross_proceeds(content: str) -> float | None:
    return _positive_number(_json_object(content).get("gross_proceeds"))


def _json_object(content: str) -> dict[str, object]:
    """Parse the JSON object in a model reply, tolerating code fences and prose that has no braces."""
    start, end = content.find("{"), content.rfind("}")
    if start == -1 or end <= start:
        raise OpenAIError("LLM returned no JSON object", status_code=200)
    try:
        payload = json.loads(content[start : end + 1])
    except (json.JSONDecodeError, RecursionError) as exc:
        raise OpenAIError("LLM returned malformed JSON", status_code=200) from exc
    if not isinstance(payload, dict):
        raise OpenAIError("LLM returned a JSON value that is not an object", status_code=200)
    return payload


def _positive_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number > 0 else None
