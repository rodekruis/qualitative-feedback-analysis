"""Tests for ``KoboCodingService`` and its result formatting (ADR-028)."""

import asyncio
from collections.abc import Mapping
from datetime import datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from qfa.domain.errors import (
    KoboJobQueueFullError,
    KoboWriteBackError,
    LLMError,
)
from qfa.domain.models import (
    AssignedCodeModel,
    CodedFeedbackRecordModel,
    CodingAssignmentRequestModel,
    CodingAssignmentResultModel,
    CodingFramework,
    CodingNode,
    FeedbackRecordModel,
    KoboCodingRequestModel,
    KoboSubmissionTarget,
)
from qfa.domain.ports import KoboPort
from qfa.domain.usage_models import Operation
from qfa.services.background_judge import BackgroundJudgeRunner
from qfa.services.call_context import call_scope
from qfa.services.coding import (
    NO_CODING_EMPTY_CONTENT_EXPLANATION,
    NO_CODING_NOTHING_RELEVANT_EXPLANATION,
    CodingService,
)
from qfa.services.kobo_coding import (
    KoboCodingService,
    format_code_names,
    format_explanations,
)

WATER = AssignedCodeModel(
    coding_level_1_id="1",
    coding_level_1_name="Water",
    coding_level_2_id="1.1",
    coding_level_2_name="Distribution",
    coding_level_3_id="1.1.1",
    coding_level_3_name="Waiting times",
    explanation="Long queues.",
)
HEALTH = AssignedCodeModel(
    coding_level_1_id="2",
    coding_level_1_name="Health",
    explanation="Mentions the clinic.",
)
NO_CODE = AssignedCodeModel(explanation=NO_CODING_NOTHING_RELEVANT_EXPLANATION)


class FakeKoboPort(KoboPort):
    """Records writes; can fail the write."""

    def __init__(self, *, write_error: Exception | None = None) -> None:
        self.write_error = write_error
        self.writes: list[tuple[KoboSubmissionTarget, dict[str, str]]] = []

    async def write_submission_fields(
        self, target: KoboSubmissionTarget, values: Mapping[str, str]
    ) -> None:
        if self.write_error is not None:
            raise self.write_error
        self.writes.append((target, dict(values)))


def _target() -> KoboSubmissionTarget:
    return KoboSubmissionTarget(
        asset_uid="aBc123",
        submission_id=42,
        api_token=SecretStr("t"),
        codes_field="qfa_codes",
        explanation_field="qfa_explanation",
    )


def _coding_request() -> CodingAssignmentRequestModel:
    return CodingAssignmentRequestModel(
        feedback_record=FeedbackRecordModel(id="root-uuid", content="Long queue."),
        coding_levels=CodingFramework(root_codes=[CodingNode(id="1", name="Water")]),
        max_codes=3,
        tenant_id="tenant-1",
    )


def _result(*codes: AssignedCodeModel) -> CodingAssignmentResultModel:
    return CodingAssignmentResultModel(
        coded_feedback_records=(
            CodedFeedbackRecordModel(
                feedback_record_id="root-uuid", assigned_codes=codes
            ),
        )
    )


def _coding(*, result=None, error: Exception | None = None) -> AsyncMock:
    coding = AsyncMock(spec=CodingService)
    if error is not None:
        coding.assign_codes.side_effect = error
    else:
        coding.assign_codes.return_value = result or _result(WATER)
    return coding


def _service(
    coding: AsyncMock,
    kobo: FakeKoboPort,
    jobs: BackgroundJudgeRunner,
    slots: int = 4,
    max_pending: int = 100,
):
    return KoboCodingService(
        coding=coding,
        kobo=kobo,
        jobs=jobs,
        max_concurrent_jobs=slots,
        max_pending_jobs=max_pending,
    )


def test_format_code_names_joins_paths() -> None:
    """Each code is its path of names; codes are joined with ``; ``."""
    assert (
        format_code_names([WATER, HEALTH])
        == "Water > Distribution > Waiting times; Health"
    )


def test_format_code_names_is_empty_without_applied_code() -> None:
    """The no-code entry has no names, so the codes field is cleared."""
    assert format_code_names([NO_CODE]) == ""


def test_format_explanations_numbers_in_code_order() -> None:
    """Explanation N belongs to code N in the codes field (Q18)."""
    assert (
        format_explanations([WATER, HEALTH])
        == "1. Long queues.\n2. Mentions the clinic."
    )


def test_format_explanations_keeps_no_coding_text_unnumbered() -> None:
    """The ``NO CODING APPLIED.`` text is written as it is (Q9)."""
    assert format_explanations([NO_CODE]) == NO_CODING_NOTHING_RELEVANT_EXPLANATION


@pytest.mark.asyncio
async def test_accept_returns_before_coding_and_then_writes_results() -> None:
    """The route can answer 202 at once; the write happens in the background."""
    coding, kobo, jobs = (
        _coding(result=_result(WATER, HEALTH)),
        FakeKoboPort(),
        BackgroundJudgeRunner(),
    )
    service = _service(coding, kobo, jobs)

    await service.accept(
        KoboCodingRequestModel(coding_request=_coding_request(), target=_target())
    )
    assert kobo.writes == []
    await jobs.drain()

    coding.assign_codes.assert_awaited_once()
    request, deadline = coding.assign_codes.await_args.args
    assert request == _coding_request()
    assert isinstance(deadline, datetime)
    assert kobo.writes == [
        (
            _target(),
            {
                "qfa_codes": "Water > Distribution > Waiting times; Health",
                "qfa_explanation": "1. Long queues.\n2. Mentions the clinic.",
            },
        )
    ]


@pytest.mark.asyncio
async def test_empty_text_writes_explanation_without_llm_call() -> None:
    """An empty answer is processed too, so the reader sees why there is no code."""
    coding, kobo, jobs = _coding(), FakeKoboPort(), BackgroundJudgeRunner()

    await _service(coding, kobo, jobs).accept(
        KoboCodingRequestModel(coding_request=None, target=_target())
    )
    await jobs.drain()

    coding.assign_codes.assert_not_awaited()
    assert kobo.writes[0][1] == {
        "qfa_codes": "",
        "qfa_explanation": NO_CODING_EMPTY_CONTENT_EXPLANATION,
    }


@pytest.mark.asyncio
async def test_coding_error_writes_generic_error_with_request_id() -> None:
    """After the 202 the only place to report a failure is the form (Q14)."""
    coding, kobo, jobs = (
        _coding(error=LLMError("provider said no")),
        FakeKoboPort(),
        BackgroundJudgeRunner(),
    )
    call_id = uuid4()

    async with call_scope(
        tenant_id="tenant-1", operation=Operation.ASSIGN_CODES, request_id=call_id
    ):
        await _service(coding, kobo, jobs).accept(
            KoboCodingRequestModel(coding_request=_coding_request(), target=_target())
        )
    await jobs.drain()

    values = kobo.writes[0][1]
    assert values["qfa_codes"] == ""
    assert values["qfa_explanation"] == (
        f"QFA ERROR: coding failed (request id {call_id}). Contact the QFA team."
    )
    assert "provider said no" not in values["qfa_explanation"]


@pytest.mark.asyncio
async def test_write_error_is_logged_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed write cannot reach Kobo anymore, so it ends in the logs."""
    kobo = FakeKoboPort(
        write_error=KoboWriteBackError("Kobo refused the edit: HTTP 403")
    )
    jobs = BackgroundJudgeRunner()

    await _service(_coding(), kobo, jobs).accept(
        KoboCodingRequestModel(coding_request=_coding_request(), target=_target())
    )
    await jobs.drain()

    assert "Kobo write-back failed" in caplog.text
    assert "HTTP 403" in caplog.text


@pytest.mark.asyncio
async def test_concurrent_jobs_are_limited() -> None:
    """A burst of submissions codes at most ``max_concurrent_jobs`` at a time (Q17)."""
    running = 0
    peak = 0

    async def slow_coding(request, deadline):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return _result(WATER)

    coding = AsyncMock(spec=CodingService)
    coding.assign_codes.side_effect = slow_coding
    kobo, jobs = FakeKoboPort(), BackgroundJudgeRunner()
    service = _service(coding, kobo, jobs, slots=2)

    for _ in range(6):
        await service.accept(
            KoboCodingRequestModel(coding_request=_coding_request(), target=_target())
        )
    await jobs.drain()

    assert peak == 2
    assert len(kobo.writes) == 6


@pytest.mark.asyncio
async def test_full_queue_raises_and_starts_no_job() -> None:
    """Above ``max_pending_jobs`` the call is refused, so Kobo retries it later."""
    release = asyncio.Event()

    async def blocked_coding(request, deadline):
        await release.wait()
        return _result(WATER)

    coding = AsyncMock(spec=CodingService)
    coding.assign_codes.side_effect = blocked_coding
    kobo, jobs = FakeKoboPort(), BackgroundJudgeRunner()
    service = _service(coding, kobo, jobs, slots=1, max_pending=2)
    request = KoboCodingRequestModel(coding_request=_coding_request(), target=_target())

    await service.accept(request)
    await service.accept(request)
    with pytest.raises(KoboJobQueueFullError):
        await service.accept(request)
    assert jobs.pending == 2

    release.set()
    await jobs.drain()
    await service.accept(request)
    await jobs.drain()
    assert len(kobo.writes) == 3
