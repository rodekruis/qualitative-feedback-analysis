"""Run judge calls after the HTTP response is sent (#520, ADR-027).

The bulk insight endpoints return their generation result without waiting
for the judge. The judge still runs, in an ``asyncio`` task owned by
:class:`BackgroundJudgeRunner`, and its scores still reach Langfuse on the
request's trace: ``asyncio.create_task`` copies the ContextVars of the
caller, so ``current_call_context`` (``call_id``, tenant, operation) and
``judge_call()`` stay in force inside the task.

Tasks live in process memory only. A task that is still running when the
process stops is cancelled after :meth:`BackgroundJudgeRunner.drain`'s
timeout, and its scores are lost.
"""

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)

DRAIN_TIMEOUT_SECONDS = 30.0


class BackgroundJudgeRunner:
    """Owns the judge tasks that outlive their request.

    Composition only (ADR-017): the composition root builds one and injects
    it into each service that judges after the response.
    """

    def __init__(self) -> None:
        # Strong references: the event loop keeps only weak ones, so an
        # unreferenced task can be garbage collected mid-flight.
        self._tasks: set[asyncio.Task[None]] = set()

    def schedule(self, judge: Coroutine[Any, Any, None], *, name: str) -> None:
        """Start ``judge`` in a new task and return at once.

        Must be called from inside the request's call scope, because the
        task copies the ContextVars at this moment. Any exception from
        ``judge`` is logged as a warning with its class and never raised.
        """
        task = asyncio.create_task(self._run(judge, name), name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @property
    def pending(self) -> int:
        """Number of judge tasks that have not finished yet."""
        return len(self._tasks)

    async def drain(self, timeout: float = DRAIN_TIMEOUT_SECONDS) -> None:
        """Wait up to ``timeout`` seconds for running tasks, then cancel the rest."""
        if not self._tasks:
            return
        _, still_running = await asyncio.wait(set(self._tasks), timeout=timeout)
        if still_running:
            logger.warning(
                "Cancelling %d background judge task(s) still running at shutdown",
                len(still_running),
            )
            for task in still_running:
                task.cancel()
            await asyncio.gather(*still_running, return_exceptions=True)

    @staticmethod
    async def _run(judge: Coroutine[Any, Any, None], name: str) -> None:
        try:
            await judge
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Background judge failed: name=%s error_class=%s",
                name,
                type(exc).__name__,
            )
