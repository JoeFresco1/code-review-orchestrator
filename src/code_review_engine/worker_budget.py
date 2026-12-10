"""Bounded, per-worker execution budgets (FR-022, FR-024).

This module is deterministic control-plane logic for future provider adapters.
It owns no model provider, performs no repository access, persists nothing, and
emits no report. A caller creates one :class:`WorkerContext` per worker and
passes the caller's asynchronous work to :meth:`WorkerContext.execute`.

Two limits are enforced together:

* a monotonic wall-clock deadline for the whole worker, including a permitted
  malformed-output retry; and
* a strict maximum number of tool calls for that worker context, counted across
  attempts rather than reset by a retry.

A malformed-output retry is permitted at most once, and only for the exception
type the caller explicitly designates as a schema validation error. Network,
timeout, and tool failures are never retried by this module. Cancellation
propagates unchanged, while an expired deadline aborts the in-flight work and
raises a named :class:`WorkerTimeout`.

Cleanup is bounded: after cancellation, this module waits at most
:data:`_ABORT_GRACE_SECONDS` for the work to finish, then detaches it so
``execute`` cannot hang. This is a cooperative in-process guard, not a hard
stop. A coroutine that ignores cancellation, or synchronous blocking code, can
keep running after the deadline; forcibly stopping it and guaranteeing no
orphan work requires an isolated process boundary to be integrated later.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

_T = TypeVar("_T")

BudgetKind = Literal["wall_clock", "tool_calls"]

# Upper bound on how long cleanup waits for cancelled work to acknowledge
# cancellation. Work that ignores it is detached rather than awaited forever.
_ABORT_GRACE_SECONDS = 0.1

# Failure classes this module must never treat as retryable schema errors.
_UNRETRYABLE_TYPES: tuple[type[BaseException], ...] = (
    asyncio.CancelledError,
    TimeoutError,
    OSError,
)


class WorkerError(Exception):
    """Base class for a failure attributed to one named worker."""

    worker: str

    def __init__(self, worker: str, detail: str) -> None:
        self.worker = worker
        super().__init__(f"worker {worker!r}: {detail}")


class WorkerBudgetExceeded(WorkerError):
    """Base class for exceeding a configured worker budget."""

    budget: BudgetKind

    def __init__(self, worker: str, budget: BudgetKind, detail: str) -> None:
        self.budget = budget
        super().__init__(worker, f"{budget} budget exceeded: {detail}")


class WorkerTimeout(WorkerBudgetExceeded):
    """The worker's monotonic wall-clock deadline expired."""

    timeout_seconds: float

    def __init__(self, worker: str, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds
        super().__init__(
            worker,
            "wall_clock",
            f"deadline of {timeout_seconds:g}s expired",
        )


class WorkerToolCallLimitExceeded(WorkerBudgetExceeded):
    """The worker attempted one more tool call than its strict maximum."""

    limit: int
    attempted: int

    def __init__(self, worker: str, limit: int, attempted: int) -> None:
        self.limit = limit
        self.attempted = attempted
        super().__init__(
            worker,
            "tool_calls",
            f"maximum of {limit} tool call(s) exceeded (attempt {attempted})",
        )


class WorkerMalformedOutput(WorkerError):
    """The worker's schema validation failed again after its single retry."""

    attempts: int

    def __init__(self, worker: str) -> None:
        self.attempts = 2
        super().__init__(
            worker,
            "schema validation failed twice; exactly one retry was attempted",
        )


def _validate_worker(worker: object) -> str:
    if not isinstance(worker, str) or not worker.strip():
        raise ValueError("worker must be a non-empty string")
    return worker


@dataclass(frozen=True, slots=True)
class WorkerBudget:
    """Configured limits for one model-driven worker.

    Args:
        worker: Stable worker name used in every error message, such as a lens
            or verifier identifier.
        wall_clock_seconds: Positive, finite wall-clock allowance for the whole
            worker, including a permitted malformed-output retry.
        max_tool_calls: Strict non-negative maximum number of tool calls for
            this worker context. ``0`` forbids tool calls entirely.
    """

    worker: str
    wall_clock_seconds: float
    max_tool_calls: int

    def __post_init__(self) -> None:
        _validate_worker(self.worker)

        seconds = self.wall_clock_seconds
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise TypeError("wall_clock_seconds must be a real number")
        seconds = float(seconds)
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("wall_clock_seconds must be a positive, finite number")
        object.__setattr__(self, "wall_clock_seconds", seconds)

        calls = self.max_tool_calls
        if isinstance(calls, bool) or not isinstance(calls, int):
            raise TypeError("max_tool_calls must be an integer")
        if calls < 0:
            raise ValueError("max_tool_calls must be non-negative")


SchemaErrorTypes = type[Exception] | tuple[type[Exception], ...]


def _validate_schema_error(
    schema_error: SchemaErrorTypes | None,
) -> tuple[type[Exception], ...] | None:
    if schema_error is None:
        return None
    if isinstance(schema_error, type):
        candidates: tuple[object, ...] = (schema_error,)
    elif isinstance(schema_error, tuple) and schema_error:
        candidates = schema_error
    else:
        raise TypeError("schema_error must be an exception type or a non-empty tuple of them")

    validated: list[type[Exception]] = []
    for candidate in candidates:
        if not isinstance(candidate, type) or not issubclass(candidate, Exception):
            raise TypeError(f"{candidate!r} is not an Exception subclass")
        if candidate is Exception:
            raise ValueError("schema_error must name a schema validation error type, not Exception")
        if issubclass(candidate, (*_UNRETRYABLE_TYPES, WorkerError)):
            raise ValueError(
                f"{candidate.__name__} must not be treated as a schema validation "
                "error; cancellation, timeouts, network/tool failures, and budget "
                "failures are never retried"
            )
        validated.append(candidate)
    return tuple(validated)


class WorkerContext:
    """Per-worker budget state and asynchronous execution helpers."""

    __slots__ = ("_budget", "_clock", "_deadline", "_retry_used", "_tool_calls_used")

    def __init__(
        self,
        budget: WorkerBudget,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(budget, WorkerBudget):
            raise TypeError("budget must be a WorkerBudget")
        self._budget = budget
        self._clock = clock
        self._deadline = clock() + budget.wall_clock_seconds
        self._tool_calls_used = 0
        self._retry_used = False

    @property
    def worker(self) -> str:
        """Name of the worker this context bounds."""
        return self._budget.worker

    @property
    def budget(self) -> WorkerBudget:
        """The immutable configured budget."""
        return self._budget

    @property
    def deadline(self) -> float:
        """Monotonic-clock instant at which this worker expires."""
        return self._deadline

    @property
    def remaining_seconds(self) -> float:
        """Remaining wall-clock seconds; ``<= 0`` means the deadline passed."""
        return self._deadline - self._clock()

    @property
    def tool_calls_used(self) -> int:
        """Tool calls consumed so far, including calls in a retry attempt."""
        return self._tool_calls_used

    @property
    def retry_used(self) -> bool:
        """Whether the single permitted malformed-output retry was consumed."""
        return self._retry_used

    def check_deadline(self) -> None:
        """Raise :class:`WorkerTimeout` when the wall-clock deadline has passed."""
        if self.remaining_seconds <= 0:
            raise WorkerTimeout(self.worker, self._budget.wall_clock_seconds)

    def record_tool_call(self) -> None:
        """Reserve one tool call for an adapter that invokes the tool itself.

        Raises:
            WorkerTimeout: If the worker's deadline has already expired.
            WorkerToolCallLimitExceeded: If the strict maximum would be exceeded.
        """
        self.check_deadline()
        attempted = self._tool_calls_used + 1
        if attempted > self._budget.max_tool_calls:
            raise WorkerToolCallLimitExceeded(self.worker, self._budget.max_tool_calls, attempted)
        self._tool_calls_used = attempted

    async def tool_call(self, tool: Callable[[], Awaitable[_T]]) -> _T:
        """Run one budgeted tool call and return its result.

        The call is counted before it starts, so a failing tool still consumes
        budget. The call is bounded by the worker's remaining wall-clock time.
        """
        self.record_tool_call()
        return await self._await_within_deadline(tool)

    async def execute(
        self,
        work: Callable[[], Awaitable[_T]],
        *,
        schema_error: SchemaErrorTypes | None = None,
    ) -> _T:
        """Run the worker's asynchronous work within its budgets.

        Args:
            work: Zero-argument factory returning the work awaitable. It is
                invoked again for the one permitted retry.
            schema_error: Caller-designated schema validation exception type(s).
                A raised instance is retried at most once. If omitted, nothing
                is retried. Cancellation, timeout, network, tool, and budget
                failures are rejected as designations and are never retried.

        Returns:
            The work result.

        Raises:
            WorkerTimeout: The wall-clock deadline expired.
            WorkerToolCallLimitExceeded: A tool call would exceed the maximum.
            WorkerMalformedOutput: Schema validation failed a second time.
            ValueError, TypeError: The budget or retry designation is invalid.
            asyncio.CancelledError: Propagated unchanged if the caller cancels.
        """
        retry_types = _validate_schema_error(schema_error)

        while True:
            try:
                return await self._await_within_deadline(work)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if retry_types is not None and isinstance(exc, retry_types):
                    if self._retry_used:
                        raise WorkerMalformedOutput(self.worker) from exc
                    self._retry_used = True
                    self.check_deadline()
                    continue
                raise

    async def _await_within_deadline(self, factory: Callable[[], Awaitable[_T]]) -> _T:
        remaining = self.remaining_seconds
        if remaining <= 0:
            raise WorkerTimeout(self.worker, self._budget.wall_clock_seconds)

        task = asyncio.ensure_future(factory())
        try:
            done, _ = await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError:
            await _abort(task)
            raise

        if not done:
            await _abort(task)
            raise WorkerTimeout(self.worker, self._budget.wall_clock_seconds)
        return task.result()


async def _abort[T](task: asyncio.Future[T]) -> None:
    """Cancel a task and wait only a bounded grace period for it to finish.

    A task that acknowledges cancellation is fully retired here. A task that
    suppresses or ignores cancellation is detached after the grace period so
    the caller still receives its named timeout promptly. This cannot forcibly
    stop hostile coroutine code or synchronous blocking code; hard-stop and
    no-orphan-work guarantees need an isolated process boundary integrated
    later.
    """
    task.cancel()
    if task.done():
        _consume_task_result(task)
        return

    try:
        done, _ = await asyncio.wait({task}, timeout=_ABORT_GRACE_SECONDS)
    except asyncio.CancelledError:
        task.cancel()
        if not task.done():
            task.add_done_callback(_consume_task_result)
        raise

    if done:
        _consume_task_result(task)
        return

    # The work ignored cancellation. Request it again, then detach it: the
    # done-callback retrieves a late result or exception and keeps the event
    # loop from warning about an unretrieved failure.
    task.cancel()
    task.add_done_callback(_consume_task_result)


def _consume_task_result[T](task: asyncio.Future[T]) -> None:
    """Retrieve and discard a task's terminal result or exception."""
    with contextlib.suppress(asyncio.CancelledError, Exception):
        task.result()


__all__ = [
    "BudgetKind",
    "SchemaErrorTypes",
    "WorkerBudget",
    "WorkerBudgetExceeded",
    "WorkerContext",
    "WorkerError",
    "WorkerMalformedOutput",
    "WorkerTimeout",
    "WorkerToolCallLimitExceeded",
]
