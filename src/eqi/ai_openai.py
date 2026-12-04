from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any

import httpx


_ERROR_EXCERPT_CHARS = 200


@dataclass(frozen=True)
class OpenAIConfig:
    api_key: str = field(repr=False)
    model: str
    max_output_tokens: int
    temperature: float
    timeout_seconds: float
    # OpenAI-compatible API root. DeepInfra serves the same API under /v1/openai.
    base_url: str = "https://api.openai.com/v1"


class OpenAIError(RuntimeError):
    """An OpenAI-compatible request failed.

    ``status_code`` is the HTTP status when a response arrived and ``None`` for
    transport failures. ``retryable`` says whether another attempt can succeed.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code

    @property
    def retryable(self) -> bool:
        if self.status_code is None:
            return True
        return self.status_code in (408, 429) or self.status_code >= 500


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


def _post(*, cfg: OpenAIConfig, path: str, body: dict[str, Any]) -> httpx.Response:
    """POST a JSON body to the configured OpenAI-compatible API."""
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }
    try:
        with httpx.Client(timeout=cfg.timeout_seconds) as client:
            return client.post(f"{cfg.base_url}{path}", headers=headers, json=body)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise OpenAIError("OpenAI request failed") from exc


def _error_excerpt(text: str) -> str:
    return " ".join(text.split())[:_ERROR_EXCERPT_CHARS]


def _assistant_content(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content.strip() if isinstance(content, str) else ""


def create_response(*, cfg: OpenAIConfig, messages: list[dict[str, Any]]) -> str:
    body: dict[str, Any] = {
        "model": cfg.model,
        # Message-compatible input.
        "input": messages,
        "max_output_tokens": cfg.max_output_tokens,
        "temperature": cfg.temperature,
        # Avoid storing user prompts/questions for this prototype path.
        "store": False,
    }

    try:
        resp = _post(cfg=cfg, path="/responses", body=body)
        resp.raise_for_status()
        payload = resp.json()
    except httpx.HTTPStatusError as exc:
        raise OpenAIError("OpenAI request failed", status_code=exc.response.status_code) from exc
    except json.JSONDecodeError as exc:
        raise OpenAIError("OpenAI request failed", status_code=resp.status_code) from exc

    text = _extract_output_text(payload)
    if not text:
        raise OpenAIError("OpenAI returned no output text", status_code=resp.status_code)
    return text


def create_chat_completion(*, cfg: OpenAIConfig, messages: list[dict[str, str]], json_mode: bool = False) -> str:
    """Return the assistant message text from an OpenAI-compatible chat completion."""
    body: dict[str, Any] = {
        "model": cfg.model,
        "messages": messages,
        "max_tokens": cfg.max_output_tokens,
        "temperature": cfg.temperature,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}

    resp = _post(cfg=cfg, path="/chat/completions", body=body)
    if resp.status_code >= 400:
        excerpt = _error_excerpt(resp.text)
        if cfg.api_key:
            excerpt = excerpt.replace(cfg.api_key, "[redacted]")
        raise OpenAIError(f"OpenAI request failed ({resp.status_code}): {excerpt}", status_code=resp.status_code)
    try:
        payload = resp.json()
    except json.JSONDecodeError as exc:
        raise OpenAIError("OpenAI returned malformed JSON", status_code=resp.status_code) from exc
    if not isinstance(payload, dict):
        raise OpenAIError("OpenAI returned malformed JSON", status_code=resp.status_code)

    content = _assistant_content(payload)
    if not content:
        raise OpenAIError("OpenAI returned no output text", status_code=resp.status_code)
    return content
