from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

import eqi.ai_openai as ai_openai


BEARER = "Bearer test-key"
DEEPINFRA_BASE_URL = "https://api.deepinfra.com/v1/openai"
MESSAGES = [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]


def _config(base_url: str = DEEPINFRA_BASE_URL) -> ai_openai.OpenAIConfig:
    return ai_openai.OpenAIConfig(
        api_key="test-key",
        model="test-model",
        max_output_tokens=600,
        temperature=0.0,
        timeout_seconds=5.0,
        base_url=base_url,
    )


def _chat_payload(content: str | None) -> dict[str, object]:
    """Mirror of a DeepInfra chat.completions response."""
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "reasoning_content": None,
                    "name": None,
                    "tool_calls": None,
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _ok(content: str | None) -> httpx.Response:
    return httpx.Response(200, json=_chat_payload(content))


def _failing(status: int, message: str = "Model is busy, retry later") -> httpx.Response:
    return httpx.Response(
        status,
        json={"error": {"message": message, "type": "invalid_request_error", "param": None, "code": "engine_overloaded"}},
    )


def _connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


Answer = httpx.Response | Callable[[httpx.Request], httpx.Response]


class Wire:
    """Captures what the client sends and answers with canned responses, in order.

    An answer is a response, or a responder that receives the request so it can
    return a response or raise a transport error.
    """

    def __init__(self, answers: list[Answer]) -> None:
        self.answers = answers
        self.requests: list[httpx.Request] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers[min(len(self.requests) - 1, len(self.answers) - 1)]
        return answer(request) if callable(answer) else answer

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_client = httpx.Client
        transport = httpx.MockTransport(self._handle)
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=transport, **kwargs))

    def body(self, index: int = -1) -> dict[str, object]:
        raw = self.requests[index].read()
        parsed: dict[str, object] = json.loads(raw)
        return parsed


Wired = Callable[[list[Answer]], Wire]


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> Wired:
    def make(answers: list[Answer]) -> Wire:
        wire = Wire(answers)
        wire.install(monkeypatch)
        return wire

    return make


def test_create_response_keeps_default_openai_url_and_error_text(wired: Wired) -> None:
    wire = wired([httpx.Response(500, json={"error": {"message": "boom"}})])
    cfg = ai_openai.OpenAIConfig(api_key="test-key", model="test-model", max_output_tokens=600, temperature=0.0, timeout_seconds=5.0)

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_response(cfg=cfg, messages=MESSAGES)

    assert str(excinfo.value) == "OpenAI request failed"
    request = wire.requests[0]
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["Authorization"] == BEARER
    assert wire.body()["input"] == MESSAGES


def test_create_chat_completion_returns_content_and_posts_openai_params(wired: Wired) -> None:
    wire = wired([_ok('{"gross_proceeds": 10}')])

    content = ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES)

    assert content == '{"gross_proceeds": 10}'
    request = wire.requests[0]
    assert str(request.url) == "https://api.deepinfra.com/v1/openai/chat/completions"
    assert request.headers["Authorization"] == BEARER
    body = wire.body()
    assert body["model"] == "test-model"
    assert body["messages"] == MESSAGES
    assert body["max_tokens"] == 600
    assert body["temperature"] == 0.0
    assert "response_format" not in body


def test_create_chat_completion_json_mode_requests_json_object(wired: Wired) -> None:
    wire = wired([_ok("{}")])

    ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES, json_mode=True)

    assert wire.body()["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_client_errors_carry_status_and_are_not_retryable(
    wired: Wired,
    status: int,
) -> None:
    wired([_failing(status, message="The model `x` does not exist")])

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES, json_mode=True)

    error = excinfo.value
    assert error.status_code == status
    assert error.retryable is False
    assert "OpenAI request failed" in str(error)
    assert "does not exist" in str(error)


@pytest.mark.parametrize("status", [429, 500, 503])
def test_throttling_and_server_errors_are_retryable(
    wired: Wired,
    status: int,
) -> None:
    wired([_failing(status)])

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES)

    assert excinfo.value.status_code == status
    assert excinfo.value.retryable is True


def test_transport_error_is_retryable_without_status(wired: Wired) -> None:
    wired([_connect_error])

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES)

    assert excinfo.value.status_code is None
    assert excinfo.value.retryable is True


@pytest.mark.parametrize("content", ["", None])
def test_empty_content_is_a_non_retryable_error(
    wired: Wired,
    content: str | None,
) -> None:
    wired([_ok(content)])

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES)

    assert excinfo.value.retryable is False


def test_error_excerpt_is_capped_and_single_line(wired: Wired) -> None:
    wired([_failing(400, message="x" * 5000 + "\nsecond line " + "y" * 5000)])

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES)

    text = str(excinfo.value)
    assert "x" * 5000 not in text
    assert "second line" not in text
    assert len(text) < 400
    assert "\n" not in text
    assert "test-key" not in text


def test_default_error_has_no_status_and_is_retryable() -> None:
    error = ai_openai.OpenAIError("plain")

    assert isinstance(error, RuntimeError)
    assert error.status_code is None
    assert error.retryable is True
    assert str(error) == "plain"


@pytest.mark.parametrize(
    "body",
    [
        [],
        "not an object",
        42,
        None,
        {"choices": {"0": {"message": {"content": "{}"}}}},
    ],
)
def test_response_body_that_is_not_a_chat_completion_is_a_non_retryable_error(wired: Wired, body: object) -> None:
    wired([httpx.Response(200, text=json.dumps(body))])

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES)

    assert excinfo.value.retryable is False


def test_config_repr_omits_the_api_key() -> None:
    assert "test-key" not in repr(_config())


def test_error_text_never_contains_the_api_key(wired: Wired) -> None:
    wired([_failing(401, message="Incorrect API key provided: test-key")])

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES)

    assert "test-key" not in str(excinfo.value)
    assert "Incorrect API key provided" in str(excinfo.value)


@pytest.mark.parametrize(
    "body",
    [
        b'{"a": "\xff"}',
        b"[" * 3000 + b"]" * 3000,
        b"9" * 4301,
    ],
)
def test_success_body_that_cannot_be_decoded_is_a_non_retryable_error(wired: Wired, body: bytes) -> None:
    wired([httpx.Response(200, content=body, headers={"content-type": "application/json"})])

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES)

    assert excinfo.value.retryable is False


def test_undecodable_success_body_keeps_the_responses_error_text(wired: Wired) -> None:
    wired([httpx.Response(200, content=b'{"a": "\xff"}', headers={"content-type": "application/json"})])
    cfg = ai_openai.OpenAIConfig(api_key="test-key", model="test-model", max_output_tokens=600, temperature=0.0, timeout_seconds=5.0)

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_response(cfg=cfg, messages=MESSAGES)

    assert str(excinfo.value) == "OpenAI request failed"


def test_key_straddling_the_excerpt_cut_leaves_no_fragment(wired: Wired) -> None:
    # 21 characters of JSON prefix, then 172 of filler: the key starts at 193 and the cut is at 200.
    wired([_failing(401, message="x" * 172 + "test-key" + "y" * 300)])

    with pytest.raises(ai_openai.OpenAIError) as excinfo:
        ai_openai.create_chat_completion(cfg=_config(), messages=MESSAGES)

    assert "test" not in str(excinfo.value)


def test_request_that_cannot_be_built_surfaces_as_a_value_error(wired: Wired) -> None:
    # httpx refuses to serialize NaN. The failure must not be masked by a handler reading a response that never arrived.
    wired([_connect_error])
    cfg = ai_openai.OpenAIConfig(api_key="test-key", model="test-model", max_output_tokens=600, temperature=float("nan"), timeout_seconds=5.0)

    with pytest.raises(ValueError, match="Out of range float values are not JSON compliant"):
        ai_openai.create_response(cfg=cfg, messages=MESSAGES)
