"""Code one Kobo submission, then write the result back to it (ADR-028).

Backs ``POST /v1/kobo/assign-codes``. Kobo stops waiting after 30 seconds and
a coding call can take minutes, so :meth:`KoboCodingService.accept` returns
before any LLM call and the work runs in a background task. The task copies
the request's ContextVars, so its LLM calls are recorded under the request's
``call_id``, as for the after-response judges (ADR-027).
"""

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from qfa.domain.errors import KoboJobQueueFullError, KoboWriteBackError
from qfa.domain.models import AssignedCodeModel, KoboCodingRequestModel
from qfa.domain.ports import KoboPort
from qfa.services.background_judge import BackgroundJudgeRunner
from qfa.services.call_context import current_call_context
from qfa.services.coding import NO_CODING_EMPTY_CONTENT_EXPLANATION, CodingService

logger = logging.getLogger(__name__)

CODING_DEADLINE_SECONDS = 240
"""Same budget as ``/v1/assign-codes``; counts from when the job gets a slot."""


def format_code_names(codes: Sequence[AssignedCodeModel]) -> str:
    """Render applied codes as ``"Water > Distribution; Health > Access"``."""
    return "; ".join(
        " > ".join(
            name
            for name in (
                code.coding_level_1_name,
                code.coding_level_2_name,
                code.coding_level_3_name,
            )
            if name is not None
        )
        for code in codes
        if code.coding_level_1_name is not None
    )


def format_explanations(codes: Sequence[AssignedCodeModel]) -> str:
    """Number the explanations in the order of :func:`format_code_names`.

    When no code was applied, the ``NO CODING APPLIED.`` explanation is
    returned without a number.
    """
    applied = [code for code in codes if code.coding_level_1_name is not None]
    if not applied:
        return "\n".join(code.explanation for code in codes)
    return "\n".join(
        f"{position}. {code.explanation}"
        for position, code in enumerate(applied, start=1)
    )


def _coding_failed_text() -> str:
    context = current_call_context.get()
    request_id = context.call_id if context is not None else "unknown"
    return f"QFA ERROR: coding failed (request id {request_id}). Contact the QFA team."


class KoboCodingService:
    """Run assign-codes for a Kobo submission and write the result back.

    Composition only (ADR-017): it holds the :class:`CodingService` that does
    the coding, the :class:`KoboPort` that writes the result, and the runner
    that owns the background tasks. At most ``max_concurrent_jobs`` jobs code
    at the same time; the others wait in memory and are lost on a restart.
    At most ``max_pending_jobs`` jobs run or wait.
    """

    def __init__(
        self,
        coding: CodingService,
        kobo: KoboPort,
        jobs: BackgroundJudgeRunner,
        max_concurrent_jobs: int,
        max_pending_jobs: int,
    ) -> None:
        self._coding = coding
        self._kobo = kobo
        self._jobs = jobs
        self._slots = asyncio.Semaphore(max_concurrent_jobs)
        self._max_pending_jobs = max_pending_jobs

    async def accept(self, request: KoboCodingRequestModel) -> None:
        """Start the job and return at once.

        Must be called inside the request's call scope, because the job
        copies the ContextVars at this moment. Errors after this point are
        written to the explanation field or logged, never raised.

        Raises
        ------
        KoboJobQueueFullError
            If ``max_pending_jobs`` jobs already run or wait.
        """
        if self._jobs.pending >= self._max_pending_jobs:
            raise KoboJobQueueFullError("Too many Kobo jobs run or wait")
        self._jobs.schedule(
            self._run(request),
            name=(
                f"kobo-assign-codes:{request.target.asset_uid}"
                f":{request.target.submission_id}"
            ),
        )

    async def _run(self, request: KoboCodingRequestModel) -> None:
        async with self._slots:
            values = await self._code(request)
        try:
            await self._kobo.write_submission_fields(request.target, values)
        except KoboWriteBackError as exc:
            logger.warning(
                "Kobo write-back failed: asset=%s submission=%s error=%s",
                request.target.asset_uid,
                request.target.submission_id,
                exc,
            )

    async def _code(self, request: KoboCodingRequestModel) -> dict[str, str]:
        target = request.target
        if request.coding_request is None:
            return {
                target.codes_field: "",
                target.explanation_field: NO_CODING_EMPTY_CONTENT_EXPLANATION,
            }
        deadline = datetime.now(UTC) + timedelta(seconds=CODING_DEADLINE_SECONDS)
        try:
            result = await self._coding.assign_codes(request.coding_request, deadline)
        except Exception as exc:
            logger.warning(
                "Kobo coding failed: asset=%s submission=%s error_class=%s",
                target.asset_uid,
                target.submission_id,
                type(exc).__name__,
            )
            return {
                target.codes_field: "",
                target.explanation_field: _coding_failed_text(),
            }
        codes = result.coded_feedback_records[0].assigned_codes
        return {
            target.codes_field: format_code_names(codes),
            target.explanation_field: format_explanations(codes),
        }
