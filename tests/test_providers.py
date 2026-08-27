from __future__ import annotations

import json

import httpx
import pytest

from src.intelligence.providers import (
    AnthropicProvider,
    GeminiProvider,
    GroqProvider,
    OpenRouterProvider,
    LlmProvider,
    OllamaProvider,
    ProviderError,
    extract_json,
    get_provider,
)


class ScriptedProvider(LlmProvider):
    name = "scripted"

    def __init__(self, replies: list[object]) -> None:
        self.replies = list(replies)
        self.users: list[str] = []

    def _complete_text(self, system: str, user: str, max_tokens: int) -> str:
        self.users.append(user)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return str(reply)


@pytest.mark.parametrize(("reply", "expected"), [
    ('```json\n{"ok": true}\n```', {"ok": True}),
    ('Here is a brace {not json}; result: {"ok": 2}', {"ok": 2}),
    ('{"items": [1, 2,],}', {"items": [1, 2]}),
])
def test_extract_json_repairs_common_provider_output(reply: str, expected: dict) -> None:
    assert extract_json(reply) == expected


def test_complete_json_retries_once_with_repair_instruction() -> None:
    provider = ScriptedProvider(["not json", '{"fixed": true}'])
    assert provider.complete_json("system", "user", "{}") == {"fixed": True}
    assert len(provider.users) == 2
    assert "previous reply could not be parsed" in provider.users[1]


def test_complete_json_raises_after_two_failures() -> None:
    provider = ScriptedProvider(["bad", "still bad"])
    with pytest.raises(ProviderError, match="after retry"):
        provider.complete_json("system", "user", "{}")


@pytest.mark.parametrize("provider_kind", ["groq", "anthropic", "ollama"])
def test_http_providers_use_expected_protocol_without_network(provider_kind: str) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if provider_kind == "anthropic":
            return httpx.Response(200, json={"content": [{"type": "text", "text": '{"ok":true}'}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}]})

    transport = httpx.MockTransport(handler)
    if provider_kind == "groq":
        provider = GroqProvider(api_key="test", model="model", transport=transport)
    elif provider_kind == "anthropic":
        provider = AnthropicProvider(api_key="test", model="model", transport=transport)
    else:
        provider = OllamaProvider(base_url="http://ollama.test/v1", model="model", transport=transport)

    assert provider.complete_json("system", "user", "{}") == {"ok": True}
    body = json.loads(requests[0].content)
    assert body["model"] == "model"
    assert body["messages"][-1]["content"] == "user"
    assert requests[0].url.path == ("/v1/messages" if provider_kind == "anthropic"
                                    else "/openai/v1/chat/completions" if provider_kind == "groq"
                                    else "/v1/chat/completions")


def _gemini(handler) -> GeminiProvider:
    return GeminiProvider(api_key="test", model="gemini-2.5-pro",
                          transport=httpx.MockTransport(handler))


def test_gemini_uses_the_generate_content_protocol_without_network() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": '{"ok":true}'}]},
                            "finishReason": "STOP"}],
        })

    assert _gemini(handler).complete_json("system", "user", "{}") == {"ok": True}

    request = requests[0]
    assert request.url.path == "/v1beta/models/gemini-2.5-pro:generateContent"
    # The key belongs in a header, never the query string.
    assert request.headers["x-goog-api-key"] == "test"
    assert "test" not in str(request.url)
    body = json.loads(request.content)
    assert body["systemInstruction"]["parts"][0]["text"].startswith("system")
    assert body["contents"][0]["parts"][0]["text"] == "user"
    assert body["generationConfig"]["responseMimeType"] == "application/json"


def test_gemini_joins_a_multi_part_response() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"text": '{"ok":'}, {"text": ' true}'},
        ]}}]})

    assert _gemini(handler).complete_json("system", "user", "{}") == {"ok": True}


@pytest.mark.parametrize(("payload", "expected"), [
    # A safety block on the prompt returns no candidates at all.
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "blocked"),
    ({"candidates": []}, "no candidates"),
    # The token limit can be hit before any text is emitted.
    ({"candidates": [{"content": {"parts": []}, "finishReason": "MAX_TOKENS"}]},
     "no text"),
    ({"candidates": [{"finishReason": "SAFETY"}]}, "no text"),
])
def test_gemini_turns_an_empty_response_into_a_useful_error(payload, expected) -> None:
    """An empty candidate must not reach the JSON parser as an empty string."""
    provider = _gemini(lambda _request: httpx.Response(200, json=payload))

    with pytest.raises(ProviderError) as error:
        provider.complete_json("system", "user", "{}")

    assert expected in str(error.value)
    assert "gemini" in str(error.value)


def _openrouter(handler) -> OpenRouterProvider:
    return OpenRouterProvider(api_key="sk-or-test", model="google/gemini-2.5-pro",
                              transport=httpx.MockTransport(handler))


def test_openrouter_uses_the_openai_protocol_without_network() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"ok":true}'},
                         "finish_reason": "stop"}]})

    assert _openrouter(handler).complete_json("system", "user", "{}") == {"ok": True}

    request = requests[0]
    assert request.url.path == "/api/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer sk-or-test"
    body = json.loads(request.content)
    assert body["model"] == "google/gemini-2.5-pro"
    assert body["messages"][-1]["content"] == "user"
    # JSON mode is deliberately not requested: the gateway fronts models that
    # reject response_format outright.
    assert "response_format" not in body


def test_openrouter_surfaces_a_gateway_error_returned_with_status_200() -> None:
    """A routing or upstream failure can arrive as 200 with an error body."""
    provider = _openrouter(lambda _r: httpx.Response(200, json={
        "error": {"message": "No endpoints found for model", "code": 404}}))

    with pytest.raises(ProviderError) as error:
        provider.complete_json("system", "user", "{}")

    assert "No endpoints found" in str(error.value)


@pytest.mark.parametrize(("payload", "expected"), [
    ({"choices": []}, "no choices"),
    ({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}, "no text"),
    ({"choices": [{"finish_reason": "content_filter"}]}, "no text"),
])
def test_openrouter_turns_an_empty_response_into_a_useful_error(payload, expected) -> None:
    provider = _openrouter(lambda _r: httpx.Response(200, json=payload))

    with pytest.raises(ProviderError) as error:
        provider.complete_json("system", "user", "{}")

    assert expected in str(error.value)
    assert "openrouter" in str(error.value)


def test_openrouter_recovers_prose_wrapped_json_without_json_mode() -> None:
    """Without response_format the model may pad its reply; extraction handles it."""
    provider = _openrouter(lambda _r: httpx.Response(200, json={"choices": [
        {"message": {"content": 'Sure!\n```json\n{"ok": true}\n```'}}]}))

    assert provider.complete_json("system", "user", "{}") == {"ok": True}


def test_gemini_http_failure_is_wrapped_like_the_others() -> None:
    provider = _gemini(lambda _request: httpx.Response(429, text="quota"))

    with pytest.raises(ProviderError, match="429"):
        provider.complete_json("system", "user", "{}")


def test_http_failure_is_retried_then_wrapped() -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(503, text="down"))
    provider = GroqProvider(api_key="test", transport=transport)
    with pytest.raises(ProviderError, match="503"):
        provider.complete_json("system", "user", "{}")


def test_provider_factory_rejects_unknown_name() -> None:
    assert get_provider("mock").name == "mock"
    with pytest.raises(ValueError, match="unknown provider"):
        get_provider("other")


def test_provider_factory_builds_every_supported_provider() -> None:
    for name in ("groq", "anthropic", "gemini", "openrouter", "ollama", "mock"):
        assert get_provider(name).name == name

