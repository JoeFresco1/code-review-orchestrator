"""Offline contract tests for the bounded OpenAI-compatible transport."""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import traceback
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

from code_review_engine.provider import (
    ChatMessage,
    OpenAICompatibleProvider,
    ProviderConfigurationError,
    ProviderHTTPError,
    ProviderMalformedOutput,
    ProviderRedirectError,
    ProviderResponseError,
    ProviderTimeout,
    ProviderTransportError,
)

API_KEY = "sk-test-secret-do-not-leak"
BASE_URL = "https://provider.example.test/v1"
MODEL = "caller-supplied-model"
_LOOP = asyncio.new_event_loop()
atexit.register(_LOOP.close)


def run(awaitable: Awaitable[Any]) -> Any:
    # The offline guard blocks socket creation, and Windows event loops create a
    # socketpair for their self-pipe.  Create one loop before the per-test guard
    # starts and reuse it; MockTransport still performs no I/O.
    return _LOOP.run_until_complete(awaitable)


def make_provider(
    handler: Callable[[httpx.Request], httpx.Response],
    **kwargs: Any,
) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        BASE_URL,
        MODEL,
        API_KEY,
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def completion_document(
    *,
    content: str | None = "ok",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str | None = "stop",
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": 11,
            "completion_tokens": 7,
            "total_tokens": 18,
        },
    }


def test_request_shape_includes_auth_messages_schema_and_tools() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json=completion_document(content=json.dumps({"answer": "ok"})),
            request=request,
        )

    provider = make_provider(handler)
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read one repository file",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        }
    ]

    run(
        provider.complete(
            [
                ChatMessage("system", "Review carefully."),
                {"role": "user", "content": "Review this change."},
            ],
            response_schema=schema,
            response_schema_name="review",
            tools=tools,
        )
    )

    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert str(request.url) == f"{BASE_URL}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["accept"] == "application/json"
    assert request.headers["user-agent"].startswith("code-review-engine/")
    assert "coding-agent" in request.headers["user-agent"]
    assert "x-opencode-session" not in request.headers

    payload = json.loads(request.content)
    assert payload["model"] == MODEL
    assert payload["messages"] == [
        {"role": "system", "content": "Review carefully."},
        {"role": "user", "content": "Review this change."},
    ]
    assert payload["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "review", "strict": True, "schema": schema},
    }
    assert payload["tools"] == tools


def test_session_header_is_stable_for_the_same_session() -> None:
    seen: list[httpx.Request] = []
    session_id = "session-2f91c3a4"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=completion_document(), request=request)

    provider = make_provider(handler, session_id=session_id)

    run(provider.complete([ChatMessage("user", "First")]))
    run(provider.complete([ChatMessage("user", "Second")]))

    assert [request.headers["x-opencode-session"] for request in seen] == [
        session_id,
        session_id,
    ]
    assert all(request.headers["authorization"] == f"Bearer {API_KEY}" for request in seen)
    assert all(request.headers["user-agent"].startswith("code-review-engine/") for request in seen)
    assert API_KEY not in repr(provider)
    assert session_id not in repr(provider)


def test_generic_provider_omits_session_header_but_keeps_product_user_agent() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=completion_document(), request=request)

    provider = make_provider(handler)

    run(provider.complete([ChatMessage("user", "Generic")]))

    request = seen[0]
    assert "x-opencode-session" not in request.headers
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["user-agent"].startswith("code-review-engine/")
    assert "coding-agent" in request.headers["user-agent"]


def test_constructor_does_not_accept_authorization_header_override() -> None:
    with pytest.raises(TypeError):
        OpenAICompatibleProvider(
            BASE_URL,
            MODEL,
            API_KEY,
            headers={"Authorization": "Bearer attacker-controlled"},
        )


def test_valid_structured_response_is_parsed_into_typed_result() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=completion_document(content=json.dumps({"answer": "looks good"})),
            request=request,
        )

    provider = make_provider(handler)

    result = run(
        provider.complete(
            [ChatMessage("user", "Review")],
            response_schema={"type": "object"},
        )
    )

    assert result.content == json.dumps({"answer": "looks good"})
    assert result.structured == {"answer": "looks good"}
    assert result.structured_content == {"answer": "looks good"}
    assert result.tool_calls == ()
    assert result.finish_reason == "stop"
    assert result.usage is not None
    assert result.usage.prompt_tokens == 11
    assert result.usage.completion_tokens == 7
    assert result.usage.total_tokens == 18


def test_tool_calls_are_parsed_but_never_executed() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json=completion_document(
                content=None,
                finish_reason="tool_calls",
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": "src/app.py"}),
                        },
                    }
                ],
            ),
            request=request,
        )

    provider = make_provider(handler)

    result = run(provider.complete([ChatMessage("user", "Read the file")]))

    assert calls == 1
    assert result.content is None
    assert result.structured is None
    assert result.finish_reason == "tool_calls"
    assert len(result.tool_calls) == 1
    tool_call = result.tool_calls[0]
    assert tool_call.id == "call_1"
    assert tool_call.name == "read_file"
    assert tool_call.arguments == {"path": "src/app.py"}
    assert json.loads(tool_call.raw_arguments) == {"path": "src/app.py"}


def test_structured_schema_allows_tool_call_without_content() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=completion_document(
                content=None,
                finish_reason="tool_calls",
                tool_calls=[
                    {
                        "id": "call_2",
                        "type": "function",
                        "function": {"name": "grep", "arguments": "{}"},
                    }
                ],
            ),
            request=request,
        )

    provider = make_provider(handler)

    result = run(
        provider.complete(
            [ChatMessage("user", "Find it")],
            response_schema={"type": "object"},
        )
    )

    assert result.structured is None
    assert result.tool_calls[0].name == "grep"
    assert result.tool_calls[0].arguments == {}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"not-json", "not valid JSON"),
        (json.dumps({"choices": []}).encode(), "at least one choice"),
        (
            json.dumps({"choices": [{"message": {"content": 42}}]}).encode(),
            "content must be a string or null",
        ),
        (
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {"name": "read", "arguments": "{bad"},
                                    }
                                ],
                            }
                        }
                    ]
                }
            ).encode(),
            "arguments are not valid JSON",
        ),
    ],
)
def test_malformed_responses_raise_sanitized_response_errors(
    body: bytes,
    message: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, request=request)

    provider = make_provider(handler)

    with pytest.raises(ProviderResponseError, match=message) as info:
        run(provider.complete([ChatMessage("user", "Review")]))

    assert API_KEY not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_invalid_structured_content_is_rejected() -> None:
    raw_secret = "raw-provider-response-secret"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=completion_document(content=f'{{"secret":"{raw_secret}"'),
            request=request,
        )

    provider = make_provider(handler)

    with pytest.raises(ProviderMalformedOutput, match="structured response content") as info:
        run(
            provider.complete(
                [ChatMessage("user", "Review")],
                response_schema={"type": "object"},
            )
        )

    assert isinstance(info.value, ProviderResponseError)
    assert raw_secret not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_empty_structured_assistant_output_is_malformed_model_output() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=completion_document(content=None),
            request=request,
        )

    provider = make_provider(handler)

    with pytest.raises(ProviderMalformedOutput, match="missing assistant content") as info:
        run(
            provider.complete(
                [ChatMessage("user", "Review")],
                response_schema={"type": "object"},
            )
        )

    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_malformed_transport_envelope_is_not_malformed_model_output() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json", request=request)

    provider = make_provider(handler)

    with pytest.raises(ProviderResponseError, match="not valid JSON") as info:
        run(
            provider.complete(
                [ChatMessage("user", "Review")],
                response_schema={"type": "object"},
            )
        )

    assert not isinstance(info.value, ProviderMalformedOutput)
    assert info.value.__context__ is None


def test_oversized_response_is_rejected_before_unbounded_reading() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion_document(content="x" * 500), request=request)

    provider = make_provider(handler, max_response_bytes=64)

    with pytest.raises(ProviderResponseError, match="exceeded the 64-byte limit"):
        run(provider.complete([ChatMessage("user", "Review")]))


def test_network_failure_is_mapped_without_retry_or_credential_leak() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError(f"connection failed using {API_KEY}", request=request)

    provider = make_provider(handler)

    with pytest.raises(ProviderTransportError) as info:
        run(provider.complete([ChatMessage("user", "Review")]))

    assert calls == 1
    assert "ConnectError" in str(info.value)
    assert API_KEY not in str(info.value)
    assert "[REDACTED]" in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_injected_transport_exception_is_fully_detached_and_redacted() -> None:
    raw_secret = "raw-provider-secret"
    raw_exception = (
        f"Bearer {API_KEY}; api_key={API_KEY}; "
        f'{{"secret":"{raw_secret}","authorization":"Bearer {API_KEY}"}}'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(raw_exception)

    provider = make_provider(handler)

    with pytest.raises(ProviderTransportError) as info:
        run(provider.complete([ChatMessage("user", "Review")]))

    rendered = str(info.value)
    assert "RuntimeError" in rendered
    assert API_KEY not in rendered
    assert raw_secret not in rendered
    assert info.value.__cause__ is None
    assert info.value.__context__ is None

    formatted_traceback = "".join(traceback.format_exception(info.value))
    assert API_KEY not in formatted_traceback
    assert raw_secret not in formatted_traceback


def test_injected_transport_provider_error_is_sanitized_as_transport_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise ProviderResponseError(f"injected failure with {API_KEY}")

    provider = make_provider(handler)

    with pytest.raises(ProviderTransportError) as info:
        run(provider.complete([ChatMessage("user", "Review")]))

    assert API_KEY not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_timeout_is_explicit_and_mapped_without_credentials() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"read timed out with {API_KEY}", request=request)

    provider = make_provider(handler, timeout_seconds=0.25)

    with pytest.raises(ProviderTimeout) as info:
        run(provider.complete([ChatMessage("user", "Review")]))

    assert info.value.timeout_seconds == 0.25
    assert "0.25s" in str(info.value)
    assert API_KEY not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_http_failure_never_echoes_provider_response_body() -> None:
    calls = 0
    raw_secret = "raw-provider-response-secret"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            401,
            text=json.dumps({"error": raw_secret, "api_key": API_KEY}),
            request=request,
        )

    provider = make_provider(handler)

    with pytest.raises(ProviderHTTPError) as info:
        run(provider.complete([ChatMessage("user", "Review")]))

    rendered = str(info.value)
    assert calls == 1
    assert info.value.status_code == 401
    assert "provider HTTP 401 (unauthorized)" in rendered
    assert API_KEY not in rendered
    assert raw_secret not in rendered
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


@pytest.mark.parametrize(
    ("status_code", "label"),
    [
        (400, "bad request"),
        (403, "forbidden"),
        (429, "rate limited"),
        (500, "server error"),
        (503, "service unavailable"),
    ],
)
def test_http_status_semantics_use_safe_local_labels(
    status_code: int,
    label: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text="ignored", request=request)

    provider = make_provider(handler)

    with pytest.raises(
        ProviderHTTPError, match=f"provider HTTP {status_code} \\({label}\\)"
    ) as info:
        run(provider.complete([ChatMessage("user", "Review")]))

    assert info.value.status_code == status_code


def test_empty_success_body_is_a_malformed_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204, content=b"", request=request)

    provider = make_provider(handler)

    with pytest.raises(ProviderResponseError, match="not valid JSON"):
        run(provider.complete([ChatMessage("user", "Review")]))


def test_redirects_are_refused_and_not_followed_to_another_host() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            307,
            headers={"location": "https://untrusted.example/steal"},
            request=request,
        )

    provider = make_provider(handler)

    with pytest.raises(ProviderRedirectError) as info:
        run(provider.complete([ChatMessage("user", "Review")]))

    assert calls == 1
    assert "redirects are not followed" in str(info.value)
    assert API_KEY not in str(info.value)
    assert "untrusted.example" not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_repr_and_logs_never_expose_the_api_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion_document(), request=request)

    provider = make_provider(handler)

    with caplog.at_level(logging.DEBUG):
        run(provider.complete([ChatMessage("user", "Review")]))

    assert API_KEY not in repr(provider)
    assert API_KEY not in str(provider)
    assert MODEL in repr(provider)
    assert API_KEY not in caplog.text


def test_repr_redacts_secret_if_it_appears_in_other_configuration() -> None:
    provider = OpenAICompatibleProvider(
        f"{BASE_URL}/{API_KEY}",
        API_KEY,
        API_KEY,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=completion_document(), request=request)
        ),
    )

    rendered = repr(provider)

    assert API_KEY not in rendered
    assert "[REDACTED]" in rendered


@pytest.mark.parametrize(
    "base_url",
    [
        "",
        "provider.example.test/v1",
        "ftp://provider.example.test/v1",
        "https://user:password@provider.example.test/v1",
        "https://@provider.example.test/v1",
        "https:///v1",
        "https://provider.example.test/v1?token=abc",
        "https://provider.example.test/v1#fragment",
        "https://provider.example.test:not-a-port/v1",
        "https://provider.example.test/a b",
    ],
)
def test_invalid_base_urls_are_rejected(base_url: str) -> None:
    with pytest.raises(ProviderConfigurationError):
        OpenAICompatibleProvider(base_url, MODEL, API_KEY)


def test_embedded_credentials_are_rejected_without_disclosure() -> None:
    base_url = f"https://user:{API_KEY}@provider.example.test/v1"

    with pytest.raises(ProviderConfigurationError, match="embedded credentials") as info:
        OpenAICompatibleProvider(base_url, MODEL, API_KEY)

    assert API_KEY not in str(info.value)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"timeout_seconds": 0}, "timeout_seconds"),
        ({"timeout_seconds": -1}, "timeout_seconds"),
        ({"timeout_seconds": float("inf")}, "timeout_seconds"),
        ({"timeout_seconds": float("nan")}, "timeout_seconds"),
        ({"timeout_seconds": True}, "timeout_seconds"),
        ({"max_response_bytes": 0}, "max_response_bytes"),
        ({"max_response_bytes": True}, "max_response_bytes"),
        ({"max_response_bytes": "100"}, "max_response_bytes"),
    ],
)
def test_invalid_bounds_are_rejected(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ProviderConfigurationError, match=message):
        OpenAICompatibleProvider(BASE_URL, MODEL, API_KEY, **kwargs)


@pytest.mark.parametrize(
    ("base_url", "model", "api_key", "message"),
    [
        (BASE_URL, "  ", API_KEY, "model"),
        (BASE_URL, 42, API_KEY, "model"),
        (BASE_URL, MODEL, "  ", "api_key"),
        (BASE_URL, MODEL, "key\ninjected", "control characters"),
    ],
)
def test_invalid_required_configuration_is_rejected(
    base_url: str,
    model: Any,
    api_key: Any,
    message: str,
) -> None:
    with pytest.raises(ProviderConfigurationError, match=message):
        OpenAICompatibleProvider(base_url, model, api_key)


@pytest.mark.parametrize(
    "session_id",
    [
        "",
        "has space",
        "line\nbreak",
        "carriage\rreturn",
        "tab\tchar",
        "nön-ascii",
        "\x00control",
        "a" * 257,
        123,
    ],
)
def test_invalid_session_ids_are_rejected_without_secret_disclosure(
    session_id: Any,
) -> None:
    with pytest.raises(ProviderConfigurationError, match="session_id") as info:
        OpenAICompatibleProvider(
            BASE_URL,
            MODEL,
            API_KEY,
            session_id=session_id,
        )

    assert API_KEY not in str(info.value)


def test_full_chat_completions_url_is_accepted_without_duplication() -> None:
    provider = OpenAICompatibleProvider(
        f"{BASE_URL}/chat/completions",
        MODEL,
        API_KEY,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=completion_document(),
                request=request,
            )
        ),
    )

    assert provider.endpoint_url == f"{BASE_URL}/chat/completions"
    run(provider.complete([ChatMessage("user", "Review")]))


def test_empty_messages_and_tools_are_rejected_before_http() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=completion_document(), request=request)

    provider = make_provider(handler)

    with pytest.raises(ProviderConfigurationError, match="at least one message"):
        run(provider.complete([]))
    with pytest.raises(ProviderConfigurationError, match="at least one tool"):
        run(provider.complete([ChatMessage("user", "Review")], tools=[]))

    assert calls == 0
