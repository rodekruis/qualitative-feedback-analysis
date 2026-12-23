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

from qfa.domain.errors import KoboFormError, KoboJobQueueFullError, KoboWriteBackError
from qfa.domain.models import (
    AssignedCodeModel,
    CodingAssignmentRequestModel,
    CodingFramework,
    KoboCodingRequestModel,
    KoboSubmissionTarget,
)
from qfa.domain.ports import KoboPort
from qfa.services.background_judge import BackgroundJudgeRunner
from qfa.services.call_context import current_call_context
from qfa.services.coding import NO_CODING_EMPTY_CONTENT_EXPLANATION, CodingService
from qfa.services.kobo_framework import build_coding_framework

logger = logging.getLogger(__name__)

CODING_DEADLINE_SECONDS = 240
"""Same budget as ``/v1/assign-codes``; counts from when the job gets a slot."""

FRAMEWORK_CACHE_SIZE = 64
"""Frameworks read from Kobo forms, kept per form version, which never changes."""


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


def _error_text(what: str) -> str:
    context = current_call_context.get()
    request_id = context.call_id if context is not None else "unknown"
    return f"QFA ERROR: {what} (request id {request_id}). Contact the QFA team."


class KoboCodingService:
    """Run assign-codes for a Kobo submission and write the result back.

    Composition only (ADR-017): it holds the :class:`CodingService` that does
    the coding, the :class:`KoboPort` that reads the form and writes the
    result, and the runner that owns the background tasks. At most
    ``max_concurrent_jobs`` jobs code at the same time; the others wait in
    memory and are lost on a restart. At most ``max_pending_jobs`` jobs run
    or wait.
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
        self._frameworks: dict[tuple[str, str, tuple[str, ...]], CodingFramework] = {}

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
        if request.feedback_record is None:
            return _field_values(target, [], NO_CODING_EMPTY_CONTENT_EXPLANATION)
        try:
            framework = request.coding_levels or await self._form_framework(request)
        except KoboFormError as exc:
            logger.warning(
                "Kobo form unreadable: asset=%s submission=%s error=%s",
                target.asset_uid,
                target.submission_id,
                exc,
            )
            return _field_values(
                target,
                [],
                _error_text("could not read the coding framework of the form"),
            )
        deadline = datetime.now(UTC) + timedelta(seconds=CODING_DEADLINE_SECONDS)
        try:
            result = await self._coding.assign_codes(
                CodingAssignmentRequestModel(
                    feedback_record=request.feedback_record,
                    coding_levels=framework,
                    max_codes=request.max_codes,
                    confidence_threshold=request.confidence_threshold,
                    tenant_id=request.tenant_id,
                ),
                deadline,
            )
        except Exception as exc:
            logger.warning(
                "Kobo coding failed: asset=%s submission=%s error_class=%s",
                target.asset_uid,
                target.submission_id,
                type(exc).__name__,
            )
            return _field_values(target, [], _error_text("coding failed"))
        codes = result.coded_feedback_records[0].assigned_codes
        return _field_values(target, codes, format_explanations(codes))

    async def _form_framework(self, request: KoboCodingRequestModel) -> CodingFramework:
        """Read the framework from the form; cached when the version is known."""
        target = request.target
        level_paths = tuple(path for path in target.level_fields if path is not None)
        key = (target.asset_uid, request.form_version or "", level_paths)
        if request.form_version is not None and key in self._frameworks:
            return self._frameworks[key]
        form = await self._kobo.fetch_form(target, request.form_version)
        framework = build_coding_framework(form, level_paths)
        if request.form_version is not None:
            if len(self._frameworks) >= FRAMEWORK_CACHE_SIZE:
                del self._frameworks[next(iter(self._frameworks))]
            self._frameworks[key] = framework
        return framework


def _field_values(
    target: KoboSubmissionTarget,
    codes: Sequence[AssignedCodeModel],
    explanation: str,
) -> dict[str, str]:
    """Map the result to the target's fields; a level without a code gets ``""``."""
    applied = [code for code in codes if code.coding_level_1_name is not None]
    best = applied[0] if applied else None
    level_ids = (
        (best.coding_level_1_id, best.coding_level_2_id, best.coding_level_3_id)
        if best is not None
        else (None, None, None)
    )
    values = {
        target.codes_field: format_code_names(codes),
        target.explanation_field: explanation,
    }
    for field, code_id in zip(target.level_fields, level_ids, strict=True):
        values[field] = code_id or ""
    return {field: value for field, value in values.items() if field is not None}
