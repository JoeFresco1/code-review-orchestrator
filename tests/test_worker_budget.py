"""Deterministic tests for bounded worker budgets (FR-022, FR-024)."""

from __future__ import annotations

import asyncio
import contextlib
import socket

import pytest

from code_review_engine import worker_budget as worker_budget_module
from code_review_engine.worker_budget import (
    WorkerBudget,
    WorkerBudgetExceeded,
    WorkerContext,
    WorkerMalformedOutput,
    WorkerTimeout,
    WorkerToolCallLimitExceeded,
)


class SchemaProblem(Exception):
    """Stand-in for a provider adapter's schema validation error."""


_REAL_SOCKET_CONNECT = socket.socket.connect


@pytest.fixture(autouse=True)
def _permit_loopback_for_event_loop(offline_guard: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-allow only loopback so asyncio can build its Windows self-pipe.

    The session-level ``offline_guard`` denies every connection, which also
    blocks the local ``socketpair`` fallback used to construct an asyncio event
    loop on Windows. These tests never open a network connection; the guard is
    overridden just enough to let the loop initialize.
    """
    guarded_connect = socket.socket.connect

    def loopback_only_connect(self: socket.socket, address: tuple[str, int]) -> None:
        if address[0] in ("127.0.0.1", "::1", "localhost"):
            _REAL_SOCKET_CONNECT(self, address)
            return
        guarded_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only_connect)


class ManualClock:
    """Controllable monotonic clock; no test depends on real elapsed time."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_context(
    *,
    worker: str = "test-worker",
    wall_clock_seconds: float = 30.0,
    max_tool_calls: int = 3,
    clock: ManualClock | None = None,
) -> WorkerContext:
    budget = WorkerBudget(
        worker=worker,
        wall_clock_seconds=wall_clock_seconds,
        max_tool_calls=max_tool_calls,
    )
    return WorkerContext(budget, clock=clock) if clock is not None else WorkerContext(budget)


def test_work_within_both_budgets_succeeds_and_counts_calls() -> None:
    ctx = make_context(max_tool_calls=3)
    calls: list[int] = []

    async def tool() -> int:
        calls.append(len(calls) + 1)
        return calls[-1]

    async def work() -> str:
        for _ in range(3):
            await ctx.tool_call(tool)
        return "done"

    assert asyncio.run(ctx.execute(work)) == "done"
    assert calls == [1, 2, 3]
    assert ctx.tool_calls_used == 3
    assert ctx.retry_used is False


def test_exceeding_tool_call_limit_names_worker_and_budget() -> None:
    ctx = make_context(worker="lens-security", max_tool_calls=2)
    executed = 0

    async def tool() -> None:
        nonlocal executed
        executed += 1

    async def work() -> None:
        for _ in range(3):
            await ctx.tool_call(tool)

    with pytest.raises(WorkerToolCallLimitExceeded) as excinfo:
        asyncio.run(ctx.execute(work))

    error = excinfo.value
    assert isinstance(error, WorkerBudgetExceeded)
    assert error.worker == "lens-security"
    assert error.budget == "tool_calls"
    assert error.limit == 2
    assert error.attempted == 3
    assert "lens-security" in str(error)
    assert "tool_calls" in str(error)
    assert executed == 2
    assert ctx.tool_calls_used == 2


def test_expired_deadline_raises_named_timeout_without_running_work() -> None:
    clock = ManualClock(100.0)
    ctx = make_context(worker="verifier-1", wall_clock_seconds=5.0, clock=clock)
    clock.now = 106.0
    invoked = False

    async def work() -> str:
        nonlocal invoked
        invoked = True
        return "too late"

    with pytest.raises(WorkerTimeout) as excinfo:
        asyncio.run(ctx.execute(work))

    error = excinfo.value
    assert error.worker == "verifier-1"
    assert error.budget == "wall_clock"
    assert error.timeout_seconds == 5.0
    assert "verifier-1" in str(error)
    assert "wall_clock" in str(error)
    assert invoked is False


def test_timeout_aborts_running_worker_cleanly() -> None:
    ctx = make_context(worker="hanging-worker", wall_clock_seconds=0.05)
    cancelled = False

    async def work() -> None:
        nonlocal cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
            raise

    with pytest.raises(WorkerTimeout) as excinfo:
        asyncio.run(ctx.execute(work))

    assert excinfo.value.worker == "hanging-worker"
    assert cancelled is True


def test_cleanup_is_bounded_when_worker_suppresses_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Execute must return a named timeout without waiting for hostile work."""
    monkeypatch.setattr(worker_budget_module, "_ABORT_GRACE_SECONDS", 0.01)
    release = asyncio.Event()
    started = asyncio.Event()
    inner_tasks: list[asyncio.Task[None]] = []

    async def scenario() -> WorkerTimeout:
        ctx = make_context(worker="hostile-worker", wall_clock_seconds=0.01)

        async def stubborn() -> None:
            current = asyncio.current_task()
            assert current is not None
            inner_tasks.append(current)
            started.set()
            while True:
                try:
                    await release.wait()
                    return
                except asyncio.CancelledError:
                    # Suppress cancellation until the test releases us.
                    continue

        try:
            with pytest.raises(WorkerTimeout) as excinfo:
                await asyncio.wait_for(ctx.execute(stubborn), timeout=2.0)
            assert started.is_set()
            assert inner_tasks and not inner_tasks[0].done()
            assert release.is_set() is False
            return excinfo.value
        finally:
            release.set()
            for task in inner_tasks:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    error = asyncio.run(scenario())

    assert error.worker == "hostile-worker"
    assert error.budget == "wall_clock"


def test_outer_cancellation_propagates_and_cancels_work() -> None:
    started = asyncio.Event()
    work_cancelled = False

    async def scenario() -> bool:
        nonlocal work_cancelled
        ctx = make_context(worker="cancellable-worker", wall_clock_seconds=60.0)

        async def work() -> None:
            nonlocal work_cancelled
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                work_cancelled = True
                raise

        task = asyncio.create_task(ctx.execute(work))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return work_cancelled

    assert asyncio.run(scenario()) is True


def test_one_malformed_output_retry_succeeds() -> None:
    ctx = make_context()
    attempts = 0

    async def work() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SchemaProblem("first response was malformed")
        return "valid"

    assert asyncio.run(ctx.execute(work, schema_error=SchemaProblem)) == "valid"
    assert attempts == 2
    assert ctx.retry_used is True


def test_second_malformed_output_fails_cleanly() -> None:
    ctx = make_context(worker="disprover-2")
    attempts = 0

    async def work() -> str:
        nonlocal attempts
        attempts += 1
        raise SchemaProblem(f"malformed attempt {attempts}")

    with pytest.raises(WorkerMalformedOutput) as excinfo:
        asyncio.run(ctx.execute(work, schema_error=SchemaProblem))

    error = excinfo.value
    assert error.worker == "disprover-2"
    assert error.attempts == 2
    assert "disprover-2" in str(error)
    assert isinstance(error.__cause__, SchemaProblem)
    assert attempts == 2
    assert ctx.retry_used is True


@pytest.mark.parametrize(
    "failure",
    [
        OSError("network down"),
        TimeoutError("tool timed out"),
        RuntimeError("tool failed"),
    ],
    ids=["network", "timeout", "tool"],
)
def test_no_retry_for_non_schema_failures(failure: Exception) -> None:
    ctx = make_context()
    attempts = 0

    async def work() -> str:
        nonlocal attempts
        attempts += 1
        raise failure

    with pytest.raises(type(failure)) as excinfo:
        asyncio.run(ctx.execute(work, schema_error=SchemaProblem))

    assert excinfo.value is failure
    assert attempts == 1
    assert ctx.retry_used is False


def test_tool_calls_are_shared_across_the_single_retry() -> None:
    ctx = make_context(worker="lens-data", max_tool_calls=1)
    tool_calls = 0
    attempts = 0

    async def tool() -> int:
        nonlocal tool_calls
        tool_calls += 1
        return tool_calls

    async def work() -> str:
        nonlocal attempts
        attempts += 1
        await ctx.tool_call(tool)
        raise SchemaProblem("malformed")

    with pytest.raises(WorkerToolCallLimitExceeded) as excinfo:
        asyncio.run(ctx.execute(work, schema_error=SchemaProblem))

    assert excinfo.value.worker == "lens-data"
    assert excinfo.value.attempted == 2
    assert tool_calls == 1
    assert ctx.tool_calls_used == 1
    assert attempts == 2
    assert ctx.retry_used is True


def test_retry_attempts_also_count_toward_the_call_limit() -> None:
    ctx = make_context(max_tool_calls=2)
    tool_calls = 0
    attempts = 0

    async def tool() -> int:
        nonlocal tool_calls
        tool_calls += 1
        return tool_calls

    async def work() -> str:
        nonlocal attempts
        attempts += 1
        await ctx.tool_call(tool)
        raise SchemaProblem("malformed")

    with pytest.raises(WorkerMalformedOutput):
        asyncio.run(ctx.execute(work, schema_error=SchemaProblem))

    assert tool_calls == 2
    assert ctx.tool_calls_used == 2
    assert attempts == 2


def test_concurrent_worker_budgets_are_isolated() -> None:
    async def scenario() -> tuple[list[object], int, int]:
        good = make_context(worker="good-worker", max_tool_calls=2)
        bad = make_context(worker="bad-worker", max_tool_calls=1)

        async def tool() -> str:
            await asyncio.sleep(0)
            return "ok"

        async def good_work() -> str:
            await good.tool_call(tool)
            await good.tool_call(tool)
            return "good result"

        async def bad_work() -> str:
            await bad.tool_call(tool)
            await bad.tool_call(tool)
            return "unreachable"

        results = await asyncio.gather(
            good.execute(good_work),
            bad.execute(bad_work),
            return_exceptions=True,
        )
        return results, good.tool_calls_used, bad.tool_calls_used

    results, good_used, bad_used = asyncio.run(scenario())

    assert results[0] == "good result"
    assert isinstance(results[1], WorkerToolCallLimitExceeded)
    assert results[1].worker == "bad-worker"
    assert good_used == 2
    assert bad_used == 1


def test_record_tool_call_is_strict_at_the_limit() -> None:
    ctx = make_context(max_tool_calls=1)

    ctx.record_tool_call()
    with pytest.raises(WorkerToolCallLimitExceeded):
        ctx.record_tool_call()

    assert ctx.tool_calls_used == 1


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"worker": " "}, ValueError),
        ({"wall_clock_seconds": 0.0}, ValueError),
        ({"wall_clock_seconds": -1.0}, ValueError),
        ({"wall_clock_seconds": float("inf")}, ValueError),
        ({"max_tool_calls": -1}, ValueError),
        ({"max_tool_calls": 1.5}, TypeError),
        ({"max_tool_calls": True}, TypeError),
    ],
)
def test_invalid_budget_configuration_is_rejected(
    overrides: dict[str, object], expected: type[Exception]
) -> None:
    fields: dict[str, object] = {
        "worker": "worker",
        "wall_clock_seconds": 5.0,
        "max_tool_calls": 1,
    }
    fields.update(overrides)

    with pytest.raises(expected):
        WorkerBudget(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "designation",
    [Exception, TimeoutError, WorkerBudgetExceeded, asyncio.CancelledError],
    ids=["exception", "timeout", "budget", "cancellation"],
)
def test_unretryable_failure_types_cannot_be_designated_as_schema_errors(
    designation: type[BaseException],
) -> None:
    ctx = make_context()

    async def work() -> str:
        return "unused"

    with pytest.raises((TypeError, ValueError)):
        asyncio.run(ctx.execute(work, schema_error=designation))  # type: ignore[arg-type]
