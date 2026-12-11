"""Bounded, read-only model worker loop.

Each call to :func:`run_model_worker` executes exactly one named role (a lens,
verifier, arbitrator, partitioner, or triage step).  The caller supplies the
system prompt, untrusted content, strict response model, provider, and the
read-only tools this role may use.

Security properties enforced here, not by the model:

* Only tools named in :data:`READ_ONLY_TOOL_NAMES` can be registered.  An
  assistant request for any other name, including write, shell, or git tools,
  is rejected with a bounded error result and never executed.
* Tool arguments are parsed and validated by a strict Pydantic model before
  the handler runs.  Validation errors report field paths and error kinds, not
  submitted or repository values.
* Every tool invocation (and every rejected attempt) is routed through
  :meth:`WorkerContext.tool_call`, so the worker's single wall-clock deadline
  and tool-call budget are shared across all rounds and the malformed-output
  retry.
* Tool output is serialized to JSON.  When it exceeds
  ``max_tool_output_bytes``, the model receives a valid JSON truncation
  envelope with exact byte metadata and an optional exact prefix, never a
  marker injected into repository text.
* A fresh message list is built for every attempt.  A verifier therefore never
  inherits a specialist's transcript, and a malformed-output retry does not
  inherit the failed attempt's tool history.
* The final assistant payload is validated against the caller's Pydantic model
  with strict validation.  Only schema/JSON failures are retried, exactly
  once.  Provider, network, timeout, and tool failures are never retried.

Errors raised by this module are :class:`WorkerError` subclasses that name the
worker and contain only exception type names or validation locations -- never
prompts, repository content, tool output, credentials, or raw provider text.

Cleanup is cooperative: :class:`WorkerContext` cancels the attempt task and
waits a bounded grace period for it to acknowledge cancellation.  This module
does not claim process-level termination; synchronous tool handlers run in a
worker thread, which cannot be forcibly killed if it ignores cancellation.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol, cast

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from code_review_engine.provider import (
    ChatMessage,
    CompletionResult,
    ProviderMalformedOutput,
    ToolCall,
)
from code_review_engine.repo_tools import RepositoryReader
from code_review_engine.worker_budget import WorkerBudget, WorkerContext, WorkerError

__all__ = [
    "DEFAULT_MAX_TOOL_OUTPUT_BYTES",
    "ModelProvider",
    "READ_ONLY_TOOL_NAMES",
    "ReadOnlyTool",
    "WorkerProviderError",
    "WorkerToolError",
    "build_repository_tools",
    "run_model_worker",
]

DEFAULT_MAX_TOOL_OUTPUT_BYTES: Final[int] = 256 * 1024

READ_FILE_TOOL: Final[str] = "read_file"
LIST_DIR_TOOL: Final[str] = "list_dir"
SEARCH_TEXT_TOOL: Final[str] = "search_text"

READ_ONLY_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    {READ_FILE_TOOL, LIST_DIR_TOOL, SEARCH_TEXT_TOOL}
)

_UNTRUSTED_DATA_CLASSIFICATION: Final[str] = "untrusted_data"
_UNTRUSTED_DATA_KEY: Final[str] = "untrustedData"
_MIN_TRUNCATION_BYTES: Final[int] = len('{"truncated":true}')

# Used only to label a rejection clearly.  Every name outside the read-only
# allowlist is rejected, whether or not it appears in this set.
_MUTATING_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    {
        "apply_patch",
        "bash",
        "checkout",
        "commit",
        "create_file",
        "delete_file",
        "edit_file",
        "exec",
        "execute",
        "git_checkout",
        "git_commit",
        "git_push",
        "git_reset",
        "move_file",
        "patch",
        "push",
        "reset",
        "rm",
        "run_command",
        "shell",
        "write",
        "write_file",
    }
)


class ModelProvider(Protocol):
    """Minimal provider surface this module depends on."""

    async def complete(
        self,
        messages: Sequence[ChatMessage | Mapping[str, Any]],
        *,
        response_schema: Mapping[str, Any] | None = None,
        response_schema_name: str = "response",
        tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> CompletionResult:
        """Send one chat-completions request and return the assistant result."""
        ...


class WorkerProviderError(WorkerError):
    """A provider request failed; the raw provider message is not retained."""

    error_type: str

    def __init__(self, worker: str, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(worker, f"provider request failed ({error_type})")


class WorkerToolError(WorkerError):
    """An allowlisted tool handler failed; repository values are not retained."""

    tool: str
    error_type: str

    def __init__(self, worker: str, tool: str, error_type: str) -> None:
        self.tool = tool
        self.error_type = error_type
        super().__init__(worker, f"tool {tool!r} failed ({error_type})")


class _ModelOutputInvalid(Exception):
    """Internal marker for a retryable malformed final assistant payload."""


class _StrictToolArguments(BaseModel):
    """Base for tool argument models: exact fields only, no coercion."""

    model_config = ConfigDict(extra="forbid", strict=True)


class _ReadFileArguments(_StrictToolArguments):
    path: str


class _ListDirArguments(_StrictToolArguments):
    path: str = "."


class _SearchTextArguments(_StrictToolArguments):
    query: str
    path: str = "."


ToolHandler = Callable[[Mapping[str, Any]], object | Awaitable[object]]


@dataclass(frozen=True, slots=True)
class ReadOnlyTool:
    """A model-facing tool with an allowlisted name and strict arguments.

    The handler receives already-validated arguments.  It may be synchronous
    or asynchronous; synchronous handlers run in a worker thread.
    """

    name: str
    description: str
    arguments_model: type[BaseModel]
    handler: ToolHandler

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or self.name not in READ_ONLY_TOOL_NAMES:
            raise ValueError(
                f"tool {self.name!r} is not an allowlisted read-only tool; "
                f"allowed: {', '.join(sorted(READ_ONLY_TOOL_NAMES))}"
            )
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError(f"tool {self.name!r} must have a non-empty description")
        if not isinstance(self.arguments_model, type) or not issubclass(
            self.arguments_model, BaseModel
        ):
            raise TypeError(f"tool {self.name!r} arguments_model must be a Pydantic model")
        if not callable(self.handler):
            raise TypeError(f"tool {self.name!r} handler must be callable")

        config = self.arguments_model.model_config
        if config.get("strict") is not True or config.get("extra") != "forbid":
            raise ValueError(
                f"tool {self.name!r} arguments model must set strict=True and extra='forbid'"
            )
        schema = self.arguments_model.model_json_schema()
        if schema.get("type") != "object":
            raise ValueError(f"tool {self.name!r} arguments schema must describe an object")

    @property
    def definition(self) -> dict[str, Any]:
        """Return the OpenAI-style function definition sent to the provider."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.arguments_model.model_json_schema(),
            },
        }


async def run_model_worker[ResponseModelT: BaseModel](
    *,
    worker: str,
    system_prompt: str,
    untrusted_content: object,
    response_model: type[ResponseModelT],
    provider: ModelProvider,
    budget: WorkerBudget,
    tools: Sequence[ReadOnlyTool] = (),
    max_tool_output_bytes: int = DEFAULT_MAX_TOOL_OUTPUT_BYTES,
) -> ResponseModelT:
    """Run one named model worker to one strictly validated response.

    Args:
        worker: Stable role name used in every error.  Must match
            ``budget.worker``.
        system_prompt: Explicit role instructions.  Untrusted content is never
            concatenated into this string.
        untrusted_content: Repository text, diffs, candidate findings, or tool
            context.  It is serialized under a labelled ``untrustedData``
            envelope in the user message.
        response_model: Strict Pydantic model for the final assistant payload.
        provider: Provider-like object exposing the async ``complete`` method.
        budget: Shared wall-clock and tool-call budget.
        tools: Allowlisted read-only tools available to this role.  Tool names
            outside :data:`READ_ONLY_TOOL_NAMES` are rejected at construction.
        max_tool_output_bytes: Positive byte cap for each tool result.  It must
            be large enough for the JSON truncation envelope
            (``{"truncated":true}``).

    Returns:
        The validated response model instance.

    Raises:
        WorkerTimeout: The wall-clock deadline expired.
        WorkerToolCallLimitExceeded: A tool call, including a rejected one,
            would exceed the strict maximum.
        WorkerMalformedOutput: The final payload was malformed twice.
        WorkerProviderError: The provider request failed; never retried.
        WorkerToolError: An allowlisted tool handler failed; never retried.
        asyncio.CancelledError: Propagated unchanged when the caller cancels.
        TypeError, ValueError: Invalid configuration supplied by the caller.
    """

    _validate_worker_name(worker)
    if not isinstance(budget, WorkerBudget):
        raise TypeError(f"worker {worker!r}: budget must be a WorkerBudget")
    if budget.worker != worker:
        raise ValueError(f"worker {worker!r}: budget belongs to worker {budget.worker!r}")
    if not isinstance(system_prompt, str) or not system_prompt.strip():
        raise ValueError(f"worker {worker!r}: system_prompt must be a non-empty string")
    if not isinstance(response_model, type) or not issubclass(response_model, BaseModel):
        raise TypeError(f"worker {worker!r}: response_model must be a Pydantic model type")
    if not callable(getattr(provider, "complete", None)):
        raise TypeError(f"worker {worker!r}: provider must expose an async complete method")
    if type(max_tool_output_bytes) is not int or max_tool_output_bytes < 1:
        raise ValueError(f"worker {worker!r}: max_tool_output_bytes must be a positive integer")
    if max_tool_output_bytes < _MIN_TRUNCATION_BYTES:
        raise ValueError(
            f"worker {worker!r}: max_tool_output_bytes must be at least "
            f"{_MIN_TRUNCATION_BYTES} bytes to mark truncated output as valid JSON"
        )

    tools_by_name = _index_tools(worker, tools)
    try:
        user_content = _build_untrusted_message(response_model, untrusted_content)
    except (TypeError, ValueError, RecursionError):
        raise ValueError(
            f"worker {worker!r}: untrusted_content must be JSON-serializable"
        ) from None

    tool_definitions: tuple[Mapping[str, Any], ...] | None = (
        tuple(tool.definition for tool in tools) if tools else None
    )
    try:
        response_schema = response_model.model_json_schema()
        adapter: TypeAdapter[ResponseModelT] = TypeAdapter(response_model)
    except Exception:
        raise ValueError(
            f"worker {worker!r}: response_model cannot produce a JSON schema"
        ) from None
    response_schema_name = response_model.__name__
    context = WorkerContext(budget)

    async def attempt() -> ResponseModelT:
        # A fresh list per attempt: no shared specialist/verifier state and no
        # tool history carried into the single malformed-output retry.
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        while True:
            result = await _complete(
                worker=worker,
                provider=provider,
                messages=messages,
                response_schema=response_schema,
                response_schema_name=response_schema_name,
                tool_definitions=tool_definitions,
            )

            if not result.tool_calls:
                return _validate_final_payload(
                    worker=worker,
                    adapter=adapter,
                    response_model=response_model,
                    result=result,
                )

            messages.append(_assistant_tool_message(result))
            for tool_call in result.tool_calls:
                content = await _execute_tool_call(
                    worker=worker,
                    context=context,
                    tools_by_name=tools_by_name,
                    tool_call=tool_call,
                    max_output_bytes=max_tool_output_bytes,
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": content,
                    }
                )

    return await context.execute(attempt, schema_error=_ModelOutputInvalid)


def build_repository_tools(reader: RepositoryReader) -> tuple[ReadOnlyTool, ...]:
    """Return the allowlisted tools bound to a read-only repository reader."""
    if not isinstance(reader, RepositoryReader):
        raise TypeError("reader must be a RepositoryReader")

    def read_file(arguments: Mapping[str, Any]) -> object:
        return reader.read_file(cast(str, arguments["path"]))

    def list_dir(arguments: Mapping[str, Any]) -> object:
        return reader.list_dir(cast(str, arguments["path"]))

    def search_text(arguments: Mapping[str, Any]) -> object:
        return reader.search_text(
            cast(str, arguments["query"]),
            cast(str, arguments["path"]),
        )

    return (
        ReadOnlyTool(
            name=READ_FILE_TOOL,
            description=(
                "Read one UTF-8 text file from the repository root. "
                "The path must be repository-relative."
            ),
            arguments_model=_ReadFileArguments,
            handler=read_file,
        ),
        ReadOnlyTool(
            name=LIST_DIR_TOOL,
            description=(
                "List one directory under the repository root. "
                "The path must be repository-relative; '.' lists the root."
            ),
            arguments_model=_ListDirArguments,
            handler=list_dir,
        ),
        ReadOnlyTool(
            name=SEARCH_TEXT_TOOL,
            description=(
                "Search for a case-sensitive literal string in a repository file "
                "or directory. The path must be repository-relative."
            ),
            arguments_model=_SearchTextArguments,
            handler=search_text,
        ),
    )


def _validate_worker_name(worker: object) -> None:
    if not isinstance(worker, str) or not worker.strip():
        raise ValueError("worker must be a non-empty string")


def _index_tools(
    worker: str,
    tools: Sequence[ReadOnlyTool],
) -> dict[str, ReadOnlyTool]:
    if isinstance(tools, (str, bytes, Mapping)):
        raise TypeError(f"worker {worker!r}: tools must be a sequence of ReadOnlyTool")
    indexed: dict[str, ReadOnlyTool] = {}
    for tool in tools:
        if not isinstance(tool, ReadOnlyTool):
            raise TypeError(f"worker {worker!r}: tools must contain only ReadOnlyTool values")
        if tool.name in indexed:
            raise ValueError(f"worker {worker!r}: duplicate tool name {tool.name!r}")
        indexed[tool.name] = tool
    return indexed


async def _complete(
    *,
    worker: str,
    provider: ModelProvider,
    messages: Sequence[Mapping[str, Any]],
    response_schema: Mapping[str, Any],
    response_schema_name: str,
    tool_definitions: Sequence[Mapping[str, Any]] | None,
) -> CompletionResult:
    failure_type = "UnknownError"
    try:
        result = await provider.complete(
            messages,
            response_schema=response_schema,
            response_schema_name=response_schema_name,
            tools=tool_definitions,
        )
    except asyncio.CancelledError:
        raise
    except ProviderMalformedOutput:
        # The assistant, not the network, produced unusable structured output.
        # Surface it as the retryable schema-class failure so the shared
        # WorkerContext performs the one permitted retry with the same budget.
        raise _ModelOutputInvalid(
            f"worker {worker!r}: provider returned malformed structured content"
        ) from None
    except WorkerError:
        raise
    except Exception as exc:
        # Deliberately keep only the exception type.  Provider messages may
        # contain response bodies or request fragments.
        failure_type = type(exc).__name__
    else:
        return result

    # Raise outside the except block so no raw provider exception is kept as
    # __context__ or exposed through a chained traceback.
    raise WorkerProviderError(worker, failure_type)


def _call_sync(handler: ToolHandler, arguments: Mapping[str, Any]) -> Any:
    """Invoke a sync handler in a worker thread; awaitable results still work."""
    return handler(arguments)


async def _execute_tool_call(
    *,
    worker: str,
    context: WorkerContext,
    tools_by_name: Mapping[str, ReadOnlyTool],
    tool_call: ToolCall,
    max_output_bytes: int,
) -> str:
    tool = tools_by_name.get(tool_call.name)
    if tool is None:
        kind = "write_tool" if tool_call.name in _MUTATING_TOOL_NAMES else "unknown_tool"
        detail = "tool is not in the read-only allowlist"

        async def reject_unknown() -> str:
            return _encode_error(kind, tool_call.name, detail, max_output_bytes)

        return await context.tool_call(reject_unknown)

    if not isinstance(tool_call.arguments, Mapping):

        async def reject_non_object() -> str:
            return _encode_error(
                "invalid_arguments",
                tool.name,
                "arguments must be a JSON object",
                max_output_bytes,
            )

        return await context.tool_call(reject_non_object)

    try:
        validated = tool.arguments_model.model_validate(tool_call.arguments)
    except ValidationError as exc:
        summary = _validation_summary(exc)

        async def reject_invalid() -> str:
            return _encode_error(
                "invalid_arguments",
                tool.name,
                summary,
                max_output_bytes,
            )

        return await context.tool_call(reject_invalid)

    arguments = validated.model_dump()

    async def invoke() -> object:
        failure_type = "UnknownError"
        try:
            if inspect.iscoroutinefunction(tool.handler):
                outcome = tool.handler(arguments)
                if not inspect.isawaitable(outcome):
                    return outcome
                return await cast(Awaitable[object], outcome)
            loop = asyncio.get_running_loop()
            outcome = await loop.run_in_executor(
                None,
                _call_sync,
                tool.handler,
                arguments,
            )
            if inspect.isawaitable(outcome):
                return await cast(Awaitable[object], outcome)
            return outcome
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure_type = type(exc).__name__

        # Raise outside the except block so repository/provider text held by
        # the handler exception is not retained as __context__.
        raise WorkerToolError(worker, tool.name, failure_type)

    value = await context.tool_call(invoke)

    encoded: str | None = None
    try:
        encoded = _encode_tool_output(value, max_output_bytes)
    except (TypeError, ValueError, RecursionError):
        pass
    if encoded is None:
        raise WorkerToolError(worker, tool.name, "UnserializableToolResult")
    return encoded


def _assistant_tool_message(result: CompletionResult) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": result.content,
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.raw_arguments},
            }
            for call in result.tool_calls
        ],
    }


def _validate_final_payload[ResponseModelT: BaseModel](
    *,
    worker: str,
    adapter: TypeAdapter[ResponseModelT],
    response_model: type[ResponseModelT],
    result: CompletionResult,
) -> ResponseModelT:
    payload: Any = result.structured
    if payload is None:
        if result.content is None:
            raise _ModelOutputInvalid(f"worker {worker!r}: assistant returned no output")
        try:
            payload = json.loads(result.content)
        except (TypeError, ValueError):
            raise _ModelOutputInvalid(
                f"worker {worker!r}: assistant content is not valid JSON"
            ) from None

    if isinstance(payload, Mapping):
        allowed_keys = set(response_model.model_fields)
        for field in response_model.model_fields.values():
            if field.alias is not None:
                allowed_keys.add(field.alias)
        if any(key not in allowed_keys for key in payload):
            raise _ModelOutputInvalid(
                f"worker {worker!r}: assistant output failed schema validation"
            )

    try:
        value = adapter.validate_python(payload, strict=True)
    except (ValidationError, TypeError, ValueError):
        raise _ModelOutputInvalid(
            f"worker {worker!r}: assistant output failed schema validation"
        ) from None

    if not isinstance(value, response_model):
        raise _ModelOutputInvalid(f"worker {worker!r}: assistant output failed schema validation")
    return value


def _build_untrusted_message(
    response_model: type[BaseModel],
    untrusted_content: object,
) -> str:
    payload = {
        "dataClassification": _UNTRUSTED_DATA_CLASSIFICATION,
        "outputContract": response_model.__name__,
        _UNTRUSTED_DATA_KEY: {"content": _to_jsonable(untrusted_content)},
    }
    return _json_dumps(payload)


def _to_jsonable(value: object) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, Mapping):
        return {str(key): _to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(item) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _to_jsonable(dataclasses.asdict(cast(Any, value)))
    raise TypeError(f"unsupported value type: {type(value).__name__}")


def _json_dumps(value: object, *, sort_keys: bool = False) -> str:
    return json.dumps(
        _to_jsonable(value),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        sort_keys=sort_keys,
    )


def _encode_tool_output(value: object, max_bytes: int) -> str:
    text = _json_dumps(value, sort_keys=True)
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    if max_bytes < _MIN_TRUNCATION_BYTES:
        raise ValueError("byte cap is too small for a JSON truncation envelope")
    return _truncate_json_output(text, max_bytes)


def _truncate_json_output(text: str, max_bytes: int) -> str:
    """Return a valid JSON envelope whose preview is an exact prefix of *text*.

    The marker lives in metadata, never inside repository text, so the model
    cannot mistake it for source or cite it as evidence.
    """
    original_bytes = len(text.encode("utf-8"))
    metadata: dict[str, Any] = {"truncated": True}
    with_size = {"originalBytes": original_bytes, "truncated": True}
    if len(_json_dumps(with_size, sort_keys=True).encode("utf-8")) <= max_bytes:
        metadata = with_size

    best = _json_dumps(metadata, sort_keys=True)
    if len(best.encode("utf-8")) > max_bytes:
        metadata = {"truncated": True}
        best = _json_dumps(metadata, sort_keys=True)
    if len(best.encode("utf-8")) > max_bytes:
        raise ValueError("byte cap is too small for a JSON truncation envelope")

    low = 1
    high = min(len(text), max_bytes)
    while low <= high:
        middle = (low + high) // 2
        candidate = _json_dumps(
            {**metadata, "preview": text[:middle]},
            sort_keys=True,
        )
        if len(candidate.encode("utf-8")) <= max_bytes:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


def _validation_summary(error: ValidationError) -> str:
    parts: list[str] = []
    for item in error.errors():
        location = ".".join(str(part) for part in item.get("loc", ())) or "<root>"
        kind = str(item.get("type", "invalid"))
        parts.append(f"{location}: {kind}")
    summary = "; ".join(parts)
    return summary[:300] or "arguments failed strict validation"


def _encode_error(kind: str, tool_name: object, detail: str, max_bytes: int) -> str:
    payload = {
        "error": {
            "kind": kind,
            "tool": _safe_label(tool_name),
            "detail": detail,
        }
    }
    return _encode_tool_output(payload, max_bytes)


def _safe_label(value: object, *, limit: int = 64) -> str:
    text = value if isinstance(value, str) else "<invalid>"
    cleaned = "".join(character for character in text if character.isprintable())
    return cleaned[:limit] or "<unnamed>"
