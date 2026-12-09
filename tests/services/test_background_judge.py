"""Tests for ``BackgroundJudgeRunner`` (#520)."""

import asyncio
import logging
from uuid import uuid4

import pytest

from qfa.domain.errors import LLMError
from qfa.domain.usage_models import Operation
from qfa.services.background_judge import BackgroundJudgeRunner
from qfa.services.call_context import call_scope, current_call_context


@pytest.mark.asyncio
async def test_schedule_returns_before_the_judge_runs() -> None:
    runner = BackgroundJudgeRunner()
    ran = asyncio.Event()

    async def judge() -> None:
        ran.set()

    runner.schedule(judge(), name="t")

    assert not ran.is_set()
    assert runner.pending == 1
    await runner.drain()
    assert ran.is_set()


@pytest.mark.asyncio
async def test_finished_task_leaves_the_pending_set() -> None:
    runner = BackgroundJudgeRunner()

    async def judge() -> None:
        return None

    runner.schedule(judge(), name="t")
    await runner.drain()

    assert runner.pending == 0


@pytest.mark.asyncio
async def test_failure_is_logged_and_not_raised(caplog) -> None:
    runner = BackgroundJudgeRunner()

    async def judge() -> None:
        raise LLMError("boom")

    with caplog.at_level(logging.WARNING, logger="qfa.services.background_judge"):
        runner.schedule(judge(), name="analyze_bulk:judge")
        await runner.drain()

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "name=analyze_bulk:judge" in m and "error_class=LLMError" in m for m in messages
    )
    # The exception text can hold provider output; only the class is logged.
    assert not any("boom" in m for m in messages)


@pytest.mark.asyncio
async def test_task_sees_the_call_scope_it_was_scheduled_in() -> None:
    """The task copies the ContextVars, so Langfuse and usage keep the call_id."""
    runner = BackgroundJudgeRunner()
    request_id = uuid4()
    seen = []

    async def judge() -> None:
        ctx = current_call_context.get()
        seen.append(None if ctx is None else ctx.call_id)

    async with call_scope("tenant", Operation.ANALYZE, request_id):
        runner.schedule(judge(), name="t")
    # Scope is closed before the task runs, as after an HTTP response.
    await runner.drain()

    assert seen == [request_id]


@pytest.mark.asyncio
async def test_drain_cancels_tasks_that_outlive_the_timeout(caplog) -> None:
    runner = BackgroundJudgeRunner()
    cancelled = asyncio.Event()

    async def judge() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    runner.schedule(judge(), name="t")
    with caplog.at_level(logging.WARNING, logger="qfa.services.background_judge"):
        await runner.drain(timeout=0.01)

    assert cancelled.is_set()
    assert runner.pending == 0
    assert any("Cancelling 1" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_drain_with_nothing_pending_returns() -> None:
    await BackgroundJudgeRunner().drain(timeout=0.01)
