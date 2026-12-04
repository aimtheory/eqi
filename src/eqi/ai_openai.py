from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

DEEPINFRA_CHAT_URL = "https://api.deepinfra.com/v1/openai/chat/completions"


class _ChatMessage(BaseModel):
    content: str


class _ChatChoice(BaseModel):
    message: _ChatMessage


class _ChatCompletion(BaseModel):
    choices: list[_ChatChoice]


@dataclass(frozen=True)
class OpenAIConfig:
    api_key: str
    model: str
    max_output_tokens: int
    temperature: float
    timeout_seconds: float
    api_url: str = "https://api.openai.com/v1/responses"


class OpenAIError(RuntimeError):
    pass


def _extract_output_text(payload: dict[str, Any]) -> str:
    """
    Parse the OpenAI Responses API JSON shape and extract the assistant output text.

    We intentionally avoid taking a dependency on the OpenAI SDK to keep the
    runtime small and predictable for this prototype.
    """
    parts: list[str] = []
    for item in payload.get("output", []) or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "message":
            continue
        content = item.get("content", []) or []
        if not isinstance(content, list):
            continue
        for c in content:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "output_text" and isinstance(c.get("text"), str):
                parts.append(c["text"])
    return "\n".join([p.strip() for p in parts if p and p.strip()]).strip()


def create_response(*, cfg: OpenAIConfig, messages: list[dict[str, Any]]) -> str:
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }
    body: dict[str, Any] = {
        "model": cfg.model,
        # Message-compatible input.
        "input": messages,
        "max_output_tokens": cfg.max_output_tokens,
        "temperature": cfg.temperature,
        # Avoid storing user prompts/questions for this prototype path.
        "store": False,
    }
    if cfg.api_url == DEEPINFRA_CHAT_URL:
        body = {
            "model": cfg.model,
            "messages": messages,
            "max_tokens": cfg.max_output_tokens,
            "temperature": cfg.temperature,
        }

    try:
        with httpx.Client(timeout=cfg.timeout_seconds) as client:
            resp = client.post(cfg.api_url, headers=headers, json=body)
            resp.raise_for_status()
            payload = resp.json()
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        raise OpenAIError("OpenAI request failed") from exc

    if cfg.api_url == DEEPINFRA_CHAT_URL:
        try:
            completion = _ChatCompletion.model_validate(payload)
        except ValidationError as exc:
            raise OpenAIError("Invalid chat completion response") from exc
        text = completion.choices[0].message.content.strip() if completion.choices else ""
    else:
        text = _extract_output_text(payload)
    if not text:
        raise OpenAIError("OpenAI returned no output text")
    return text
