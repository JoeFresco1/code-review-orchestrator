"""Bounded transport for an OpenAI-compatible chat-completions endpoint.

The adapter owns only one HTTP request: authentication, timeouts, response-size
limits, and parsing of the assistant message.  It deliberately does not retry,
follow redirects, stream, execute tools, or read credentials from the
environment.  The caller supplies the base URL, model ID, and API key, and owns
the tool loop, schema validation, and retry policy.

Errors and representations are built from sanitized text only.  The API key is
sent as a bearer header, is excluded from :func:`repr`, and is redacted from any
transport detail included in an error.  Provider response bodies are never
included in an error.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from . import __version__

_DEFAULT_TIMEOUT_SECONDS = 30.0
_DEFAULT_MAX_RESPONSE_BYTES = 2_000_000
_MAX_SESSION_ID_LENGTH = 256
_CHAT_COMPLETIONS_SUFFIX = "/chat/completions"
_USER_AGENT = f"code-review-engine/{__version__} (coding-agent)"
_BEARER_PATTERN = re.compile(r"(?i)\b(bearer\s+)[^\s\"',}]+")
_USERINFO_PATTERN = re.compile(r"(?i)\b(https?://)[^/\s@]+@")
_SECRET_FIELD_PATTERN = re.compile(
    r"(?i)(?<![\w-])([\"']?)(api[_-]?key|authorization|access[_-]?token|token|secret)"
    r"\1(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}]+)"
)
_MISSING = object()
_HTTP_STATUS_LABELS = {
    400: "bad request",
    401: "unauthorized",
    403: "forbidden",
    404: "not found",
    408: "request timeout",
    409: "conflict",
    422: "unprocessable entity",
    429: "rate limited",
    500: "server error",
    502: "bad gateway",
    503: "service unavailable",
    504: "gateway timeout",
}


class ProviderError(Exception):
    """Base class for provider configuration, transport, and response errors."""


class ProviderConfigurationError(ProviderError, ValueError):
    """The caller supplied an invalid provider configuration or request."""


class ProviderTransportError(ProviderError):
    """The HTTP request failed before a usable response was received."""


class ProviderTimeout(ProviderTransportError):
    """The provider request exceeded its explicit timeout."""

    timeout_seconds: float

    def __init__(self, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds
        super().__init__(f"provider request timed out after {timeout_seconds:g}s")


class ProviderHTTPError(ProviderError):
    """The provider returned a non-success HTTP status."""

    status_code: int

    def __init__(self, status_code: int, label: str | None = None) -> None:
        self.status_code = status_code
        safe_label = label if label is not None else _HTTP_STATUS_LABELS.get(status_code)
        detail = f"provider HTTP {status_code}"
        if safe_label:
            detail = f"{detail} ({safe_label})"
        super().__init__(detail)


class ProviderRedirectError(ProviderHTTPError):
    """The provider attempted a redirect, which is never followed."""

    def __init__(self, status_code: int) -> None:
        super().__init__(status_code, "redirect refused; redirects are not followed")


class ProviderResponseError(ProviderError):
    """The provider response was malformed or exceeded the configured limit."""


class ProviderMalformedOutput(ProviderResponseError):
    """The assistant produced malformed structured content.

    This is a model-output failure, not a transport or envelope failure.  The
    control plane may retry it exactly once under FR-022; other provider errors
    must not be retried.
    """


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """One request message in OpenAI chat-completions wire format."""

    role: str
    content: str | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: Sequence[Mapping[str, Any]] | None = None

    def to_wire(self) -> dict[str, Any]:
        """Return this message as a JSON-ready mapping."""
        role = _require_non_blank("message role", self.role)
        if self.content is not None and not isinstance(self.content, str):
            raise ProviderConfigurationError("message content must be a string or None")
        if self.name is not None and not isinstance(self.name, str):
            raise ProviderConfigurationError("message name must be a string or None")
        if self.tool_call_id is not None and not isinstance(self.tool_call_id, str):
            raise ProviderConfigurationError("message tool_call_id must be a string or None")

        message: dict[str, Any] = {"role": role, "content": self.content}
        if self.name is not None:
            message["name"] = self.name
        if self.tool_call_id is not None:
            message["tool_call_id"] = self.tool_call_id
        if self.tool_calls is not None:
            if isinstance(self.tool_calls, (str, bytes, Mapping)):
                raise ProviderConfigurationError(
                    "message tool_calls must be a sequence of mappings"
                )
            message["tool_calls"] = [_copy_mapping(call) for call in self.tool_calls]
        return message


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A parsed assistant tool call.  The adapter never executes it."""

    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Optional token accounting reported by the provider."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class CompletionResult:
    """Typed assistant response returned to the caller."""

    content: str | None
    structured: Any | None
    tool_calls: tuple[ToolCall, ...]
    finish_reason: str | None
    usage: TokenUsage | None

    @property
    def structured_content(self) -> Any | None:
        """Alias for :attr:`structured` for callers that prefer the longer name."""
        return self.structured


@dataclass(frozen=True, slots=True)
class _RawResponse:
    """Bounded HTTP result before status and body semantics are applied."""

    status_code: int
    body: bytes
    too_large: bool = False


class OpenAICompatibleProvider:
    """One-shot async transport for an OpenAI-compatible provider.

    Args:
        base_url: Provider API root, for example ``https://gateway.example/v1``.
            A full ``/chat/completions`` URL is also accepted.  User-info,
            queries, fragments, and non-HTTP schemes are rejected.
        model: Provider model ID supplied by the caller; never defaulted.
        api_key: Bearer credential supplied by the caller; never defaulted and
            never read from the environment.
        timeout_seconds: Positive, finite timeout applied to every HTTP phase.
        max_response_bytes: Positive cap on the decoded response body.
        transport: Optional ``httpx`` async transport, normally
            :class:`httpx.MockTransport` in tests.
        session_id: Optional stable conversation/session identifier.  When
            supplied it is sent as ``x-opencode-session``; it must contain only
            printable, header-safe ASCII characters.
    """

    __slots__ = (
        "_api_key",
        "_base_url",
        "_endpoint_url",
        "_max_response_bytes",
        "_model",
        "_session_id",
        "_timeout_seconds",
        "_transport",
    )

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        *,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
        transport: httpx.AsyncBaseTransport | None = None,
        session_id: str | None = None,
    ) -> None:
        self._base_url = _validate_base_url(base_url)
        self._endpoint_url = _chat_completions_url(self._base_url)
        self._model = _require_non_blank("model", model)
        self._api_key = _validate_api_key(api_key)
        self._timeout_seconds = _validate_timeout(timeout_seconds)
        self._max_response_bytes = _validate_max_response_bytes(max_response_bytes)
        self._transport = transport
        self._session_id = _validate_session_id(session_id)

    @property
    def base_url(self) -> str:
        """Validated provider base URL (never contains credentials)."""
        return self._base_url

    @property
    def model(self) -> str:
        """Configured provider model ID."""
        return self._model

    @property
    def model_id(self) -> str:
        """Alias for :attr:`model`."""
        return self._model

    @property
    def endpoint_url(self) -> str:
        """Absolute chat-completions URL used for requests."""
        return self._endpoint_url

    @property
    def timeout_seconds(self) -> float:
        """Explicit timeout applied to every HTTP phase."""
        return self._timeout_seconds

    @property
    def max_response_bytes(self) -> int:
        """Maximum decoded response body size in bytes."""
        return self._max_response_bytes

    @property
    def session_id(self) -> str | None:
        """Configured optional conversation/session identifier."""
        return self._session_id

    def __repr__(self) -> str:
        base_url = _redact_secrets(self._base_url, self._api_key)
        model = _redact_secrets(self._model, self._api_key)
        return (
            f"{type(self).__name__}(base_url={base_url!r}, model={model!r}, "
            f"timeout_seconds={self._timeout_seconds:g}, "
            f"max_response_bytes={self._max_response_bytes})"
        )

    async def complete(
        self,
        messages: Sequence[ChatMessage | Mapping[str, Any]],
        *,
        response_schema: Mapping[str, Any] | None = None,
        response_schema_name: str = "response",
        tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> CompletionResult:
        """Send one chat-completions request and parse the assistant message.

        Args:
            messages: One or more :class:`ChatMessage` objects or OpenAI-style
                message mappings.
            response_schema: Optional JSON Schema for structured output.  When
                supplied, the assistant content is parsed as JSON into
                :attr:`CompletionResult.structured`.
            response_schema_name: Non-empty name for the JSON Schema wrapper.
            tools: Optional OpenAI-style tool definitions.  They are forwarded
                only; this adapter never executes a tool.

        Raises:
            ProviderConfigurationError: Invalid configuration, messages, or
                non-JSON-serializable request data.
            ProviderTimeout: The explicit timeout expired.
            ProviderTransportError: The network request failed.
            ProviderRedirectError: The provider returned a redirect.
            ProviderHTTPError: The provider returned a non-success status.
            ProviderMalformedOutput: The assistant's structured content was
                missing or not valid JSON. This is a retryable model-output
                failure, unlike transport, HTTP, or envelope failures.
            ProviderResponseError: The response body was malformed or too large.
        """
        body = self._build_request_body(
            messages,
            response_schema=response_schema,
            response_schema_name=response_schema_name,
            tools=tools,
        )
        response_body = await self._post(body)
        return _parse_completion(response_body, structured=response_schema is not None)

    def _build_request_body(
        self,
        messages: Sequence[ChatMessage | Mapping[str, Any]],
        *,
        response_schema: Mapping[str, Any] | None,
        response_schema_name: str,
        tools: Sequence[Mapping[str, Any]] | None,
    ) -> bytes:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": _normalize_messages(messages),
        }

        if response_schema is not None:
            if not isinstance(response_schema, Mapping):
                raise ProviderConfigurationError("response_schema must be a mapping")
            schema_name = _require_non_blank("response_schema_name", response_schema_name)
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": _copy_json(response_schema, "response_schema"),
                },
            }

        if tools is not None:
            payload["tools"] = _normalize_tools(tools)

        encoded: bytes | None = None
        try:
            encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            pass

        if encoded is None:
            raise ProviderConfigurationError("request payload must be JSON-serializable") from None
        return encoded

    async def _post(self, body: bytes) -> bytes:
        failure: ProviderError | None = None
        try:
            response = await self._send(body)
        except httpx.TimeoutException:
            failure = ProviderTimeout(self._timeout_seconds)
        except Exception as exc:
            failure = ProviderTransportError(_sanitize_text(_exception_text(exc), self._api_key))
        else:
            if response.too_large:
                raise ProviderResponseError(
                    f"provider response exceeded the {self._max_response_bytes}-byte limit"
                )
            status = response.status_code
            if 300 <= status < 400:
                raise ProviderRedirectError(status)
            if not 200 <= status < 300:
                raise ProviderHTTPError(status)
            return response.body

        # Raise outside the except block so no raw transport exception is kept
        # as __context__ or exposed through a chained traceback.
        assert failure is not None
        raise failure from None

    async def _send(self, body: bytes) -> _RawResponse:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }
        if self._session_id is not None:
            headers["x-opencode-session"] = self._session_id
        timeout = httpx.Timeout(self._timeout_seconds)

        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            async with client.stream(
                "POST",
                self._endpoint_url,
                content=body,
                headers=headers,
            ) as response:
                status = response.status_code
                if 200 <= status < 300:
                    response_body, too_large = await _read_response_body(
                        response,
                        self._max_response_bytes,
                    )
                    return _RawResponse(status, response_body, too_large)
                return _RawResponse(status, b"")


def _normalize_messages(
    messages: Sequence[ChatMessage | Mapping[str, Any]],
) -> list[dict[str, Any]]:
    if isinstance(messages, (str, bytes, Mapping)):
        raise ProviderConfigurationError(
            "messages must be a sequence of ChatMessage objects or mappings"
        )
    if not isinstance(messages, Sequence):
        raise ProviderConfigurationError(
            "messages must be a sequence of ChatMessage objects or mappings"
        )
    if not messages:
        raise ProviderConfigurationError("messages must contain at least one message")

    normalized: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, ChatMessage):
            normalized.append(message.to_wire())
        elif isinstance(message, Mapping):
            wire = dict(message)
            _require_non_blank("message role", wire.get("role"))
            normalized.append(wire)
        else:
            raise ProviderConfigurationError(
                "each message must be a ChatMessage object or a mapping"
            )
    return normalized


def _normalize_tools(tools: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(tools, (str, bytes, Mapping)):
        raise ProviderConfigurationError("tools must be a sequence of tool mappings")
    if not isinstance(tools, Sequence):
        raise ProviderConfigurationError("tools must be a sequence of tool mappings")
    if not tools:
        raise ProviderConfigurationError("tools must contain at least one tool definition")

    normalized: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, Mapping):
            raise ProviderConfigurationError("each tool definition must be a mapping")
        normalized.append(_copy_json(tool, "tool definition"))
    return normalized


def _copy_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    return cast(dict[str, Any], _copy_json(value, "message tool call"))


def _copy_json(value: Any, label: str) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError):
        pass
    raise ProviderConfigurationError(f"{label} must be JSON-serializable") from None


def _parse_completion(body: bytes, *, structured: bool) -> CompletionResult:
    document: Any = _MISSING
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        pass

    if document is _MISSING:
        raise ProviderResponseError("provider response body is not valid JSON") from None

    if not isinstance(document, Mapping):
        raise ProviderResponseError("provider response must be a JSON object")

    choices = document.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ProviderResponseError("provider response must contain at least one choice")

    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise ProviderResponseError("provider choice must be a JSON object")

    message = choice.get("message")
    if not isinstance(message, Mapping):
        raise ProviderResponseError("provider choice must contain an assistant message")

    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ProviderResponseError("assistant content must be a string or null")

    tool_calls = _parse_tool_calls(message.get("tool_calls"))

    structured_content: Any | None = None
    if structured:
        if content is None:
            if not tool_calls:
                raise ProviderMalformedOutput(
                    "structured response is missing assistant content and tool calls"
                )
        else:
            structured_content = _MISSING
            try:
                structured_content = json.loads(content)
            except json.JSONDecodeError:
                pass
            if structured_content is _MISSING:
                raise ProviderMalformedOutput(
                    "structured response content is not valid JSON"
                ) from None

    finish_reason = choice.get("finish_reason")
    if finish_reason is not None and not isinstance(finish_reason, str):
        finish_reason = None

    return CompletionResult(
        content=content,
        structured=structured_content,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        usage=_parse_usage(document.get("usage")),
    )


def _parse_tool_calls(value: Any) -> tuple[ToolCall, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ProviderResponseError("assistant tool_calls must be a list or null")

    parsed: list[ToolCall] = []
    for raw_call in value:
        if not isinstance(raw_call, Mapping):
            raise ProviderResponseError("each assistant tool call must be a JSON object")

        call_type = raw_call.get("type")
        if call_type is not None and call_type != "function":
            raise ProviderResponseError("assistant tool call type must be 'function'")

        call_id = raw_call.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise ProviderResponseError("assistant tool call is missing a non-empty id")

        function = raw_call.get("function")
        if not isinstance(function, Mapping):
            raise ProviderResponseError("assistant tool call is missing a function object")

        name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ProviderResponseError("assistant tool call is missing a non-empty name")

        raw_arguments = function.get("arguments")
        if isinstance(raw_arguments, str):
            arguments: Any = _MISSING
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError:
                pass
            if arguments is _MISSING:
                raise ProviderResponseError(
                    "provider tool call arguments are not valid JSON"
                ) from None
            if not isinstance(arguments, dict):
                raise ProviderResponseError("provider tool call arguments must be a JSON object")
            raw_text = raw_arguments
        elif isinstance(raw_arguments, Mapping):
            arguments = dict(raw_arguments)
            raw_text = json.dumps(arguments, sort_keys=True)
        else:
            raise ProviderResponseError(
                "provider tool call arguments must be a JSON object or a JSON string"
            )

        parsed.append(
            ToolCall(
                id=call_id,
                name=name,
                arguments=arguments,
                raw_arguments=raw_text,
            )
        )
    return tuple(parsed)


def _parse_usage(value: Any) -> TokenUsage | None:
    if not isinstance(value, Mapping):
        return None

    def _integer(key: str) -> int | None:
        candidate = value.get(key)
        return candidate if isinstance(candidate, int) and not isinstance(candidate, bool) else None

    usage = TokenUsage(
        prompt_tokens=_integer("prompt_tokens"),
        completion_tokens=_integer("completion_tokens"),
        total_tokens=_integer("total_tokens"),
    )
    if (
        usage.prompt_tokens is None
        and usage.completion_tokens is None
        and usage.total_tokens is None
    ):
        return None
    return usage


async def _read_response_body(
    response: httpx.Response,
    limit: int,
) -> tuple[bytes, bool]:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > limit:
            return b"", True
        body.extend(chunk)
    return bytes(body), False


def _exception_text(exc: BaseException) -> str:
    try:
        message = str(exc)
    except Exception:
        message = "<unprintable>"
    return f"{type(exc).__name__}: {message}"


def _redact_secrets(value: str, api_key: str) -> str:
    redacted = _BEARER_PATTERN.sub(r"\1[REDACTED]", value)
    redacted = _USERINFO_PATTERN.sub(r"\1[REDACTED]@", redacted)
    redacted = _SECRET_FIELD_PATTERN.sub(r"\1\2\3[REDACTED]", redacted)
    if api_key:
        redacted = redacted.replace(api_key, "[REDACTED]")
        encoded = quote(api_key, safe="")
        if encoded != api_key:
            redacted = redacted.replace(encoded, "[REDACTED]")
    return redacted


def _sanitize_text(value: str, api_key: str) -> str:
    return " ".join(_redact_secrets(value, api_key).split())[:300]


def _validate_base_url(value: str) -> str:
    if not isinstance(value, str):
        raise ProviderConfigurationError("base_url must be a string")

    raw = value.strip()
    if not raw:
        raise ProviderConfigurationError("base_url must be a non-empty string")
    if any(character.isspace() or ord(character) < 32 for character in raw):
        raise ProviderConfigurationError(
            "base_url must not contain whitespace or control characters"
        )

    try:
        parts = urlsplit(raw)
    except ValueError:
        parts = None
    if parts is None:
        raise ProviderConfigurationError("base_url is not a valid URL") from None

    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ProviderConfigurationError("base_url must use http or https")

    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ProviderConfigurationError("base_url must not contain embedded credentials")
    if not parts.hostname:
        raise ProviderConfigurationError("base_url must include a host")
    try:
        _ = parts.port
    except ValueError:
        port_invalid = True
    else:
        port_invalid = False
    if port_invalid:
        raise ProviderConfigurationError("base_url has an invalid port") from None
    if parts.query or parts.fragment:
        raise ProviderConfigurationError("base_url must not contain a query or fragment")

    path = parts.path.rstrip("/")
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def _chat_completions_url(base_url: str) -> str:
    if base_url.endswith(_CHAT_COMPLETIONS_SUFFIX):
        return base_url
    return f"{base_url}{_CHAT_COMPLETIONS_SUFFIX}"


def _validate_api_key(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProviderConfigurationError("api_key must be a non-empty string")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ProviderConfigurationError("api_key must not contain control characters")
    return value


def _validate_session_id(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProviderConfigurationError("session_id must be a string or None")
    if not value or len(value) > _MAX_SESSION_ID_LENGTH:
        raise ProviderConfigurationError(
            f"session_id must be 1-{_MAX_SESSION_ID_LENGTH} characters"
        )
    if any(ord(character) < 33 or ord(character) > 126 for character in value):
        raise ProviderConfigurationError(
            "session_id must contain only printable, header-safe ASCII characters"
        )
    return value


def _validate_timeout(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderConfigurationError("timeout_seconds must be a real number")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ProviderConfigurationError("timeout_seconds must be a positive, finite number")
    return timeout


def _validate_max_response_bytes(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProviderConfigurationError("max_response_bytes must be an integer")
    if value <= 0:
        raise ProviderConfigurationError("max_response_bytes must be positive")
    return value


def _require_non_blank(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ProviderConfigurationError(f"{name} must be a string")
    if not value.strip():
        raise ProviderConfigurationError(f"{name} must be a non-empty string")
    return value


__all__ = [
    "ChatMessage",
    "CompletionResult",
    "OpenAICompatibleProvider",
    "ProviderConfigurationError",
    "ProviderError",
    "ProviderHTTPError",
    "ProviderMalformedOutput",
    "ProviderRedirectError",
    "ProviderResponseError",
    "ProviderTimeout",
    "ProviderTransportError",
    "TokenUsage",
    "ToolCall",
]
