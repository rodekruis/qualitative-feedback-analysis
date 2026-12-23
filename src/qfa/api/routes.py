"""API route handlers for the feedback analysis backend."""

import logging
import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Header, Request

import qfa
from qfa.api.dependencies import (
    authenticate_request,
    call_scope_for,
    get_analyze_service,
    get_coding_service,
    get_kobo_coding_service,
    get_sensitivity_service,
    get_summarize_service,
)
from qfa.api.openapi_examples import (
    ANALYZE_BULK_EXAMPLES,
    ASSIGN_CODES_EXAMPLES,
    DETECT_SENSITIVE_EXAMPLES,
    KOBO_ASSIGN_CODES_EXAMPLES,
    SUMMARIZE_BULK_EXAMPLES,
    SUMMARIZE_COMMUNITY_MEETING_EXAMPLES,
    SUMMARIZE_EXAMPLES,
)
from qfa.api.schemas import (
    ApiAnalyzeBulkResponse,
    ApiAnalyzeFeedbackRecordInput,
    ApiAnalyzeRecordInput,
    ApiAnalyzeRequest,
    ApiAssignCodesRequest,
    ApiAssignCodesResponse,
    ApiAssignedCode,
    ApiCodingFramework,
    ApiCodingNode,
    ApiCodingTrendCell,
    ApiCodingTrends,
    ApiCommunityMeetingRecordMetadata,
    ApiDetectSensitiveRequest,
    ApiDetectSensitiveResponse,
    ApiFeedbackRecordMetadata,
    ApiHealthResponse,
    ApiKoboAssignCodesRequest,
    ApiKoboAssignCodesResponse,
    ApiSummarizeBulkRequest,
    ApiSummarizeBulkResponse,
    ApiSummarizeCommunityMeetingRequest,
    ApiSummarizeCommunityMeetingResponse,
    ApiSummarizeRequest,
    ApiSummarizeResponse,
)
from qfa.domain.models import (
    AnalysisRecord,
    AnalysisRequestModel,
    CodingAssignmentRequestModel,
    CodingFramework,
    CodingNode,
    CommunityMeetingRecordMetadataModel,
    CommunityMeetingRecordModel,
    FeedbackRecordMetadataModel,
    FeedbackRecordModel,
    KoboCodingRequestModel,
    KoboSubmissionTarget,
    SensitivityAnalysisRequestModel,
    SingleSummaryCommunityMeetingRequestModel,
    SingleSummaryRequestModel,
    SummaryRequestModel,
    TenantApiKey,
)
from qfa.domain.usage_models import CallContext, Operation
from qfa.services.analyze import AnalyzeService
from qfa.services.coding import (
    NO_CODING_EMPTY_CONTENT_EXPLANATION,
    CodingService,
)
from qfa.services.kobo_coding import KoboCodingService
from qfa.services.sensitivity import SensitivityService
from qfa.services.summarize import SummarizeService

logger = logging.getLogger(__name__)

# Explanation returned by the empty-result short-circuits (analyze /
# detect-sensitive) when a request contains no non-empty feedback content and
# is therefore not sent to the LLM.
_NO_CONTENT_EXPLANATION = "No feedback content was provided."


def _to_domain_coding_node(node: ApiCodingNode) -> CodingNode:
    return CodingNode(
        id=node.id,
        name=node.name,
        children=[_to_domain_coding_node(c) for c in node.children],
    )


def _to_domain_framework(framework: ApiCodingFramework) -> CodingFramework:
    """Translate the framework of both assign-codes routes."""
    return CodingFramework(
        root_codes=[_to_domain_coding_node(n) for n in framework.root_codes]
    )


def _to_coding_request(
    feedback_record: FeedbackRecordModel,
    options: ApiAssignCodesRequest,
    tenant_id: str,
) -> CodingAssignmentRequestModel:
    """Build the domain request of ``/v1/assign-codes``."""
    return CodingAssignmentRequestModel(
        feedback_record=feedback_record,
        coding_levels=_to_domain_framework(options.coding_levels),
        max_codes=options.max_codes,
        confidence_threshold=options.confidence_threshold,
        tenant_id=tenant_id,
    )


def _to_domain_metadata(
    metadata: ApiFeedbackRecordMetadata,
) -> FeedbackRecordMetadataModel:
    """Translate request metadata into the domain metadata value object.

    The deprecated ``feedback_record_id`` key that older EspoCRM flowcharts
    write into metadata is accepted at the API boundary but stripped here: it
    is ignored (the record-level ``id`` is the identifier the backend uses) and
    the domain model forbids it, so the backward-compat shim stays confined to
    the driving adapter (ADR-007).
    """
    return FeedbackRecordMetadataModel.model_validate(
        metadata.model_dump(exclude={"feedback_record_id"})
    )


def _to_domain_community_meeting_metadata(
    metadata: ApiCommunityMeetingRecordMetadata,
) -> CommunityMeetingRecordMetadataModel:
    return CommunityMeetingRecordMetadataModel.model_validate(metadata.model_dump())


def _drop_empty_analysis_records(
    records: Sequence[ApiAnalyzeRecordInput],
) -> list[ApiAnalyzeRecordInput]:
    """Return only records with non-empty analyzable text, logging any dropped.

    EspoCRM may submit feedback records with a blank description. Such
    records carry no information for the LLM and would violate the domain
    ``FeedbackRecordModel`` invariant (``content`` has ``min_length=1``).
    They are dropped here, at the driving adapter, so the domain core only
    ever sees valid records (issue #138).

    For ``analyze-bulk`` this also forfeits the dropped record's metadata,
    which would otherwise feed the deterministic ``coding_trends`` table
    (codes/dates, built independently of the LLM). In practice that loss is
    negligible: a record with a blank description almost never carries
    coding/date metadata either, so there is no real trend signal to keep —
    which is why we drop in analyze too rather than threading empty records
    through just for their (almost always absent) codes.

    Dropping never misaligns results: bulk endpoints return a single
    aggregate output and single-record endpoints echo the source ``id``,
    so EspoCRM matches responses by id, never by position.
    """
    kept = [
        record
        for record in records
        if (
            record.content
            if isinstance(record, ApiAnalyzeFeedbackRecordInput)
            else record.meetingNotes
        )
    ]
    dropped = len(records) - len(kept)
    if dropped:
        logger.info(
            "Dropped %d feedback record(s) with empty content before processing.",
            dropped,
        )
    return kept


def _to_domain_analysis_record(record: ApiAnalyzeRecordInput) -> AnalysisRecord:
    """Translate one analyze-bulk input variant into its domain model."""
    if isinstance(record, ApiAnalyzeFeedbackRecordInput):
        return FeedbackRecordModel(
            id=record.id,
            content=record.content,
            metadata=_to_domain_metadata(record.metadata),
            url_id=record.url_id,
        )
    return CommunityMeetingRecordModel(
        id=record.id,
        meetingNotes=record.meetingNotes,
        metadata=_to_domain_community_meeting_metadata(record.metadata),
        url_id=record.url_id,
    )


router = APIRouter()


@router.post(
    "/v1/analyze-bulk",
    response_model=ApiAnalyzeBulkResponse,
    status_code=200,
    tags=["Bulk Inference"],
)
async def analyze_bulk(
    body: Annotated[ApiAnalyzeRequest, Body(openapi_examples=ANALYZE_BULK_EXAMPLES)],
    request: Request,
    tenant: TenantApiKey = Depends(authenticate_request),
    analyze_service: AnalyzeService = Depends(get_analyze_service),
    _scope: CallContext = Depends(call_scope_for(Operation.ANALYZE)),
) -> ApiAnalyzeBulkResponse:
    """Analyze a batch of feedback and/or community meeting records.

    The analyst prompt in ``body.prompt`` is wrapped in a structural
    envelope together with the feedback records, and the model is
    instructed to treat record text as data, not instructions.

    For ``single_pass``, the AI-as-judge call runs after the response is
    sent and reports its scores to Langfuse only (#520).

    **Modes**:

    - ``single_pass`` (default) — one LLM call within the token cap.
    - ``hierarchical`` — embed → cluster → map → reduce pipeline for
      large corpora (> 5x the single-call token cap). Returns an
      additional ``confidence`` field in the response.

    The deterministic ``coding_trends`` table is populated for **both**
    modes — it is built from input metadata and does not depend on the
    LLM call or chunking. The ``period`` request field controls the
    table's granularity (``day`` / ``week`` / ``month``); omit it to
    use the server-side default.

    Edge cases: oversized ``single_pass`` requests return 413
    ``payload_too_large``; use ``mode=hierarchical`` for large corpora.
    Empty ``content`` or ``meetingNotes`` records are dropped, and
    ``feedback_record_count`` reflects records actually analyzed. Injection-like
    record text is treated as data by the structural envelope.

    Parameters
    ----------
    body : AnalyzeRequest
        The request body containing typed records and prompt.
    request : Request
        The incoming HTTP request.
    tenant : TenantApiKey
        The authenticated tenant, injected via dependency.
    analyze_service : AnalyzeService
        The analyze service, injected via dependency.

    Returns
    -------
    AnalyzeResponse
        The analysis result with analyzed-record count and request ID.
        ``coding_trends`` uses only feedback records; ``confidence`` and
        ``uncertainty_explanation`` are populated only for ``hierarchical``
        mode.
    """
    deadline = datetime.now(UTC) + timedelta(seconds=1200)

    records = _drop_empty_analysis_records(body.feedback_records)
    if not records:
        # All records were empty: nothing to analyze. Return a 200 empty
        # result rather than failing the request.
        return ApiAnalyzeBulkResponse(
            analysis="All records were empty: no analysis was performed.",
            uncertainty_explanation=_NO_CONTENT_EXPLANATION,
            feedback_record_count=0,
            request_id=request.state.request_id,
            confidence=None,
            coding_trends=None,
        )

    domain_records = tuple(_to_domain_analysis_record(record) for record in records)

    domain_request = AnalysisRequestModel(
        feedback_records=domain_records,
        output_language=body.output_language,
        prompt=body.prompt,
        tenant_id=tenant.tenant_id,
        mode=body.mode,
        period=body.period,
        espo_feedback_base_url=body.espo_feedback_base_url,
        espo_meeting_base_url=body.espo_meeting_base_url,
    )

    if body.mode == "hierarchical":
        result = await analyze_service.analyze_hierarchical(domain_request, deadline)
    else:
        result = await analyze_service.analyze_bulk(domain_request, deadline)

    # Map coding_trends domain model → API schema when present.
    api_coding_trends: ApiCodingTrends | None = None
    if result.coding_trends is not None:
        api_coding_trends = ApiCodingTrends(
            periods=list(result.coding_trends.periods),
            cells=[
                ApiCodingTrendCell(code=c.code, period=c.period, count=c.count)
                for c in result.coding_trends.cells
            ],
        )

    return ApiAnalyzeBulkResponse(
        analysis=result.result,
        uncertainty_explanation=result.uncertainty_explanation,
        feedback_record_count=len(records),
        request_id=request.state.request_id,
        confidence=result.confidence,
        coding_trends=api_coding_trends,
    )


@router.post(
    "/v1/summarize-bulk",
    response_model=ApiSummarizeBulkResponse,
    status_code=200,
    tags=["Bulk Inference"],
)
async def summarize_bulk(
    body: Annotated[
        ApiSummarizeBulkRequest, Body(openapi_examples=SUMMARIZE_BULK_EXAMPLES)
    ],
    request: Request,
    tenant: TenantApiKey = Depends(authenticate_request),
    summarize_service: SummarizeService = Depends(get_summarize_service),
    _scope: CallContext = Depends(call_scope_for(Operation.SUMMARIZE_AGGREGATE)),
) -> ApiSummarizeBulkResponse:
    """Summarize feedback and/or community meeting records as one aggregate summary.

    Records with empty ``content`` or ``meetingNotes`` are dropped before
    summarization (a blank EspoCRM description must not fail the whole batch —
    issue #138). If *every* record is empty the response is a 200 empty
    aggregate (blank ``title``, a fallback ``summary`` explaining that no
    analysis was performed). Oversized batches return 413
    ``payload_too_large``. The judge call runs after the response is sent and
    reports its scores to Langfuse only (#520).

    Parameters
    ----------
    body : ApiSummarizeBulkRequest
        The request body containing feedback records and summarization options.
    request : Request
        The incoming HTTP request.
    tenant : TenantApiKey
        The authenticated tenant, injected via dependency.
    summarize_service : SummarizeService
        The summarisation service, injected via dependency.

    Returns
    -------
    ApiSummarizeBulkResponse
        A single summary with themes ordered by frequency across all
        records, and request ID.
    """
    deadline = datetime.now(UTC) + timedelta(seconds=240)

    records = _drop_empty_analysis_records(body.feedback_records)
    if not records:
        # All records were empty: nothing to summarize. Return a 200 empty
        # aggregate rather than failing the request.
        return ApiSummarizeBulkResponse(
            title="",
            summary="All records were empty: no analysis was performed.",
            request_id=request.state.request_id,
        )

    domain_request = SummaryRequestModel(
        feedback_records=tuple(
            _to_domain_analysis_record(record) for record in records
        ),
        output_language=body.output_language,
        tenant_id=tenant.tenant_id,
        espo_feedback_base_url=body.espo_feedback_base_url,
        espo_meeting_base_url=body.espo_meeting_base_url,
    )

    result = await summarize_service.summarize_bulk(domain_request, deadline)

    return ApiSummarizeBulkResponse(
        title=result.title,
        summary=result.summary,
        request_id=request.state.request_id,
    )


@router.post(
    "/v1/summarize",
    response_model=ApiSummarizeResponse,
    status_code=200,
    tags=["Single Inference"],
)
async def summarize(
    body: Annotated[ApiSummarizeRequest, Body(openapi_examples=SUMMARIZE_EXAMPLES)],
    request: Request,
    tenant: TenantApiKey = Depends(authenticate_request),
    summarize_service: SummarizeService = Depends(get_summarize_service),
    _scope: CallContext = Depends(call_scope_for(Operation.SUMMARIZE)),
) -> ApiSummarizeResponse:
    """Summarize submitted feedback record.

    If the record's ``content`` is empty the response is a 200 empty summary
    that still echoes the source ``id`` (blank ``title``/``summary``,
    ``quality_score=null``), returned without an LLM call — a blank EspoCRM
    description must not produce a silent 422 (issue #138).

    Parameters
    ----------
    body : ApiSummarizeRequest
        The request body containing feedback records and summarization options.
    request : Request
        The incoming HTTP request.
    tenant : TenantApiKey
        The authenticated tenant, injected via dependency.
    summarize_service : SummarizeService
        The summarisation service, injected via dependency.

    Returns
    -------
    ApiSummarizeResponse
        The per-feedback-record titles and summaries.
    """
    deadline = datetime.now(UTC) + timedelta(seconds=240)

    if not body.feedback_record.content:
        # Nothing to summarize: return a 200 empty summary that still
        # carries the source id, without calling the LLM (issue #138).
        return ApiSummarizeResponse(
            id=body.feedback_record.id,
            title="",
            summary="",
            quality_score=None,
            faithfulness=None,
            coverage=None,
            clarity=None,
        )

    domain_request = SingleSummaryRequestModel(
        feedback_record=FeedbackRecordModel(
            id=body.feedback_record.id,
            content=body.feedback_record.content,
            metadata=_to_domain_metadata(body.feedback_record.metadata),
        ),
        tenant_id=tenant.tenant_id,
    )

    result = await summarize_service.summarize(
        domain_request,
        deadline,
    )

    components = result.components
    return ApiSummarizeResponse(
        id=result.id,
        title=result.title,
        summary=result.summary,
        quality_score=result.quality_score,
        faithfulness=None if components is None else components.faithfulness,
        coverage=None if components is None else components.coverage,
        clarity=None if components is None else components.clarity,
    )


@router.post(
    "/v1/summarize-community-meeting",
    response_model=ApiSummarizeCommunityMeetingResponse,
    status_code=200,
    tags=["Single Inference"],
)
async def summarize_community_meeting(
    body: Annotated[
        ApiSummarizeCommunityMeetingRequest,
        Body(openapi_examples=SUMMARIZE_COMMUNITY_MEETING_EXAMPLES),
    ],
    request: Request,
    tenant: TenantApiKey = Depends(authenticate_request),
    summarize_service: SummarizeService = Depends(get_summarize_service),
    _scope: CallContext = Depends(call_scope_for(Operation.SUMMARIZE)),
) -> ApiSummarizeCommunityMeetingResponse:
    """Summarize submitted community meeting notes."""
    deadline = datetime.now(UTC) + timedelta(seconds=240)
    record = body.community_meeting_record

    if not record.meetingNotes:
        return ApiSummarizeCommunityMeetingResponse(
            id=record.id,
            title="",
            summary="",
            quality_score=None,
            faithfulness=None,
            coverage=None,
            clarity=None,
        )

    domain_request = SingleSummaryCommunityMeetingRequestModel(
        community_meeting_record=CommunityMeetingRecordModel(
            id=record.id,
            meetingNotes=record.meetingNotes,
            metadata=_to_domain_community_meeting_metadata(record.metadata),
            url_id=record.url_id,
        ),
        tenant_id=tenant.tenant_id,
        espo_meeting_base_url=body.espo_meeting_base_url,
    )
    result = await summarize_service.summarize_community_meeting(
        domain_request, deadline
    )
    components = result.components

    return ApiSummarizeCommunityMeetingResponse(
        id=result.id,
        title=result.title,
        summary=result.summary,
        quality_score=result.quality_score,
        faithfulness=None if components is None else components.faithfulness,
        coverage=None if components is None else components.coverage,
        clarity=None if components is None else components.clarity,
    )


@router.post(
    "/v1/assign-codes",
    response_model=ApiAssignCodesResponse,
    status_code=200,
    tags=["Single Inference"],
)
async def assign_codes(
    body: Annotated[
        ApiAssignCodesRequest, Body(openapi_examples=ASSIGN_CODES_EXAMPLES)
    ],
    tenant: TenantApiKey = Depends(authenticate_request),
    coding: CodingService = Depends(get_coding_service),
    _scope: CallContext = Depends(call_scope_for(Operation.ASSIGN_CODES)),
) -> ApiAssignCodesResponse:
    """Assign codes: one one-shot pick call, then a separate judge call per level.

    The full coding framework is flattened into one option per node (at
    every depth, not just leaves) and a single LLM call picks the
    best-fitting path(s) directly — no recursive per-level picking. Each
    selected path is then scored by a separate judge call per level, root to
    leaf, stopping at the first level that falls below
    ``confidence_threshold``.

    ``assigned_codes`` is never an empty list. Whenever no code is applied
    the response is a 200 carrying exactly one entry whose
    ``coding_level_*``/``confidence_*`` fields are null and whose
    ``explanation`` begins with the line ``NO CODING APPLIED.`` followed by
    the reason (#256), so a client always has something to show the user:

    - the record's ``content`` is empty — returned without an LLM call
      (issue #138);
    - every candidate was filtered out by ``confidence_threshold`` — the
      explanation names the threshold and lists the closest near misses,
      highest-scoring first;
    - the classifier selected nothing at all — the explanation states that
      nothing in the framework was judged relevant.

    The explanation is English only, regardless of the feedback language.
    """
    deadline = datetime.now(UTC) + timedelta(seconds=240)

    if not body.feedback_record.content:
        # No content to code: return a 200 without an LLM call (issue #138),
        # explaining the empty text rather than returning a bare empty list
        # the client would have to interpret (#256).
        return ApiAssignCodesResponse(
            assigned_codes=[
                ApiAssignedCode(explanation=NO_CODING_EMPTY_CONTENT_EXPLANATION)
            ]
        )

    domain_request = _to_coding_request(
        FeedbackRecordModel(
            id=body.feedback_record.id,
            content=body.feedback_record.content,
            metadata=_to_domain_metadata(body.feedback_record.metadata),
        ),
        body,
        tenant.tenant_id,
    )

    result = await coding.assign_codes(domain_request, deadline)
    coded = result.coded_feedback_records[0]

    return ApiAssignCodesResponse(
        assigned_codes=[
            ApiAssignedCode(
                coding_level_1_id=assigned.coding_level_1_id,
                coding_level_1_name=assigned.coding_level_1_name,
                coding_level_2_id=assigned.coding_level_2_id,
                coding_level_2_name=assigned.coding_level_2_name,
                coding_level_3_id=assigned.coding_level_3_id,
                coding_level_3_name=assigned.coding_level_3_name,
                confidence_level_1=assigned.confidence_level_1,
                confidence_level_2=assigned.confidence_level_2,
                confidence_level_3=assigned.confidence_level_3,
                confidence_aggregate=assigned.confidence_aggregate,
                explanation=assigned.explanation,
            )
            for assigned in coded.assigned_codes
        ],
    )


@router.post(
    "/v1/kobo/assign-codes",
    response_model=ApiKoboAssignCodesResponse,
    status_code=202,
    tags=["Single Inference"],
)
async def kobo_assign_codes(
    body: Annotated[
        ApiKoboAssignCodesRequest, Body(openapi_examples=KOBO_ASSIGN_CODES_EXAMPLES)
    ],
    request: Request,
    x_kobo_token: Annotated[str, Header(min_length=1)],
    tenant: TenantApiKey = Depends(authenticate_request),
    kobo_coding: KoboCodingService = Depends(get_kobo_coding_service),
    _scope: CallContext = Depends(call_scope_for(Operation.ASSIGN_CODES)),
) -> ApiKoboAssignCodesResponse:
    """Assign codes to a Kobo submission and write them back to it (ADR-028).

    Meant as the target of a Kobo REST service whose custom wrapper puts
    ``%SUBMISSION%`` under ``submission``. Returns 202 before any LLM call,
    because Kobo stops waiting after 30 seconds. The coding then runs as in
    ``/v1/assign-codes``, and the result is written to the submission with
    the token from the ``X-Kobo-Token`` header:

    - ``target_fields.codes`` gets the code names, separated by semicolons;
    - ``target_fields.explanation`` gets the numbered explanations, the
      ``NO CODING APPLIED.`` text, or a ``QFA ERROR:`` line with the request
      id when the coding failed;
    - ``target_fields.coding_level_1`` to ``_3`` get the code ids of the
      best code, or ``""`` when no code applies.

    A failed write is only logged. The record id sent to the model is
    ``meta/rootUuid`` (``_uuid`` when absent).
    """
    submission = body.submission
    text = body.feedback_text
    await kobo_coding.accept(
        KoboCodingRequestModel(
            feedback_record=(
                FeedbackRecordModel(
                    id=submission.root_uuid or submission.uuid, content=text
                )
                if text
                else None
            ),
            coding_levels=(
                _to_domain_framework(body.coding_levels)
                if body.coding_levels is not None
                else None
            ),
            max_codes=body.max_codes,
            confidence_threshold=body.confidence_threshold,
            tenant_id=tenant.tenant_id,
            form_version=submission.version,
            target=KoboSubmissionTarget(
                asset_uid=submission.xform_id_string,
                submission_id=submission.id,
                api_token=x_kobo_token,
                codes_field=body.target_fields.codes,
                explanation_field=body.target_fields.explanation,
                level_fields=(
                    body.target_fields.coding_level_1,
                    body.target_fields.coding_level_2,
                    body.target_fields.coding_level_3,
                ),
            ),
        )
    )
    return ApiKoboAssignCodesResponse(
        submission_id=submission.id, request_id=request.state.request_id
    )


@router.post(
    "/v1/detect-sensitive",
    response_model=ApiDetectSensitiveResponse,
    status_code=200,
    tags=["Single Inference"],
)
async def detect_sensitive(
    body: Annotated[
        ApiDetectSensitiveRequest, Body(openapi_examples=DETECT_SENSITIVE_EXAMPLES)
    ],
    request: Request,
    tenant: TenantApiKey = Depends(authenticate_request),
    sensitivity_service: SensitivityService = Depends(get_sensitivity_service),
    _scope: CallContext = Depends(call_scope_for(Operation.DETECT_SENSITIVE)),
) -> ApiDetectSensitiveResponse:
    """Detect sensitive content in feedback items.

    A second LLM call (AI-as-judge) scores how confident it is that the
    rating is right and returns that as ``confidence``. It runs on every
    record, not only the ones rated sensitive, because a sensitive record
    wrongly let through is the costly error. If the judge call fails the
    response is still a 200, with ``confidence=null``.

    If the record's ``content`` is empty the response is a 200 reporting
    ``is_sensitive=False`` with no ``sensitivity_types`` and
    ``confidence=null``, returned without an LLM call (issue #138).

    Parameters
    ----------
    body : ApiDetectSensitiveRequest
        The request body containing feedback items to check for sensitive content.
    request : Request
        The incoming HTTP request.
    tenant : TenantApiKey
        The authenticated tenant, injected via dependency.
    sensitivity_service : SensitivityService
        The sensitivity-detection service, injected via dependency.

    Returns
    -------
    ApiDetectSensitiveResponse
        Sensitivity rating for each submitted feedback item, with the
        judge's ``confidence`` in that rating.
    """
    deadline = datetime.now(UTC) + timedelta(seconds=240)

    if not body.feedback_record.content:
        # No content to evaluate: report not-sensitive without an LLM call
        # (issue #138).
        return ApiDetectSensitiveResponse(
            id=body.feedback_record.id,
            is_sensitive=False,
            explanation=_NO_CONTENT_EXPLANATION,
            sensitivity_types=[],
            confidence=None,
        )

    result = await sensitivity_service.detect_sensitive_content(
        SensitivityAnalysisRequestModel(
            feedback_record=FeedbackRecordModel(
                id=body.feedback_record.id,
                content=body.feedback_record.content,
                metadata=_to_domain_metadata(body.feedback_record.metadata),
            ),
            tenant_id=tenant.tenant_id,
        ),
        deadline,
    )

    return ApiDetectSensitiveResponse(
        id=result.feedback_record_id,
        is_sensitive=result.is_sensitive,
        explanation=result.explanation,
        sensitivity_types=[st.value for st in result.sensitivity_types],
        confidence=result.confidence,
    )


@router.get(
    "/v1/health", response_model=ApiHealthResponse, status_code=200, tags=["Default"]
)
async def health(request: Request) -> ApiHealthResponse:
    """Return service health status.

    Returns
    -------
    HealthResponse
        Health status, package version, the built commit SHA, and the
        current Langfuse prompt version per name (``app.state.prompt_versions``,
        published once at startup by the lifespan; see #398).
    """
    return ApiHealthResponse(
        status="ok",
        version=qfa.__version__,
        commit=os.environ.get("GIT_SHA", "unknown"),
        prompts=request.app.state.prompt_versions,
    )
