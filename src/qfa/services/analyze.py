"""Application service for the ``POST /v1/analyze-bulk`` use case.

Per ADR-017 this class has **no base class**: the shared LLM-call scaffolding
arrives as the injected
:class:`~qfa.services.llm_call_executor.LLMCallExecutor` collaborator.
"""

import asyncio
import logging
import re
from datetime import datetime
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

from qfa.domain.errors import AnalysisError
from qfa.domain.models import (
    AnalysisRequestModel,
    AnalysisResultModel,
    JudgeComponents,
)
from qfa.domain.ports import AnonymizationPort, EvaluationPort, LLMPort
from qfa.services.background_judge import BackgroundJudgeRunner
from qfa.services.call_context import judge_call
from qfa.services.coding_trends import build_coding_trend_table
from qfa.services.judge_scoring import (
    log_judge_components,
    parse_judge_components,
    record_judge_scores,
)
from qfa.services.llm_call_executor import LLMCallExecutor
from qfa.services.prompt_names import (
    ANALYZE_JUDGE,
    ANALYZE_SINGLE_PASS_SYSTEM,
    prompt_ref,
)
from qfa.services.prompts import (
    JUDGE_USER_MESSAGE,
    build_analyze_judge_system_message,
    build_analyze_user_message,
    build_single_pass_system_message,
    includes_both_sources,
)
from qfa.services.record_links import (
    annotate_source_citation_checks,
    format_record_citations,
)
from qfa.settings import AnalyzeSettings
from qfa.utils import timed

logger = logging.getLogger(__name__)


class AnalyzeJudgeResult(BaseModel):
    """Components + explanation for one analyse-judge call.

    Populated by parsing the judge LLM's free-text reply (see
    ``ANALYZE_JUDGE_PROMPT``'s output-format instruction and
    ``_parse_analyze_judge_response``) rather than schema-enforced
    structured output: the judge connection can point at a model/deployment
    that rejects a ``json_schema`` response format outright regardless of
    its contents (confirmed against ``azure_ai/mistral-medium-3-5`` — its
    serving backend has grammar-constrained decoding disabled), so the
    judge call cannot rely on the provider to enforce the shape. Out-of-range components are caught in
    :func:`~qfa.services.judge_scoring.parse_judge_components` and
    re-raised as ``AnalysisError``.
    """

    model_config = ConfigDict(frozen=True)

    components: JudgeComponents
    uncertainty_explanation: str = Field(min_length=1)

    @property
    def quality_score(self) -> float:
        """Passthrough to ``components.quality_score``; keeps existing readers unchanged."""
        return self.components.quality_score


_ANALYZE_JUDGE_EXPLANATION_PATTERN = re.compile(
    r"uncertainty_explanation:\s*(?P<explanation>.+)",
    re.IGNORECASE | re.DOTALL,
)


def _parse_analyze_judge_response(raw: str) -> AnalyzeJudgeResult:
    """Parse the analyse judge's reply: problem lists, then FAITHFULNESS/COVERAGE/CLARITY/EXPLANATION.

    Components are extracted by
    :func:`~qfa.services.judge_scoring.parse_judge_components`;
    the explanation is matched by a separate pattern so a missing component
    raises ``AnalysisError`` independently of whether the explanation is
    present. Mirrors ``coding._parse_judge_response``'s pattern (see
    :class:`AnalyzeJudgeResult`'s docstring for why this call site cannot
    rely on the provider to enforce a response schema).
    """
    components = parse_judge_components(raw)
    match = _ANALYZE_JUDGE_EXPLANATION_PATTERN.search(raw)
    if match is None:
        raise AnalysisError("LLM judge returned an unparsable response")
    return AnalyzeJudgeResult(
        components=components,
        uncertainty_explanation=match.group("explanation").strip(),
    )


class AnalyzeService:
    """Free-text analysis of a batch of feedback records.

    Assembles prompts from feedback records, calls the LLM through the
    ``LLMPort``, and grades the result with an LLM-as-judge call. Deadline
    arithmetic, the token-budget guard and batch anonymisation are delegated
    to the injected :class:`~qfa.services.llm_call_executor.LLMCallExecutor`
    (``executor`` below), so this class holds use-case logic rather than call scaffolding.

    Parameters
    ----------
    executor : LLMCallExecutor
        The shared LLM-call scaffolding (anonymise-records, deadline→timeout
        derivation, token-budget guard) this service delegates to, per
        ADR-017. It is an injected collaborator,
        not a base class: the composition root
        (:func:`qfa.api.composition.build_services`) constructs one and
        shares it with every use-case service.
    llm : LLMPort
        The LLM provider adapter used for the generation call.
    anonymizer : AnonymizationPort
        The anonymisation adapter used to redact PII before LLM calls.
    analyze_settings : AnalyzeSettings | None
        Configuration for the ``POST /v1/analyze-bulk`` endpoint (coding-trend
        table inputs, default period). ``None`` loads it from the environment.
    judge_llm : LLMPort | None
        Optional separate adapter for the LLM-as-judge quality-score calls,
        so judging can run on a different model than generation. ``None``
        (the default) routes judge calls to ``llm``, which is the behaviour
        when no ``JUDGE_LLM_MODEL`` is configured. Configured via
        ``JUDGE_LLM_*`` and resolved in
        :func:`qfa.api.composition.resolve_judge_llm_settings`.
    evaluator : EvaluationPort | None
        Where judge components are sent as live Langfuse scores (#354).
        ``None`` (the default) means every judge call's scores are simply
        not sent — the composition root
        (:func:`qfa.api.composition.build_services`) always injects a
        real port, a no-op one when Langfuse is unconfigured, so ``None``
        here is only ever a test/script default, never production
        behaviour.
    prompt_versions : dict[str, int] | None
        Current Langfuse version per name in
        :data:`~qfa.services.prompt_registry.SYSTEM_PROMPTS` (#398). ``None``
        (the default) is treated as ``{}``, so every generation and judge
        call this service makes simply carries no prompt-version span
        attribute — the same as a name absent because Langfuse is
        unconfigured or its push failed.
    background_judges : BackgroundJudgeRunner | None
        Runs the judge after the response (#520). ``None`` (the default, for
        tests and scripts) skips it.
    """

    # Entity types whose placeholders are NOT restored in `analyze` output.
    # Defense in depth for the "do not identify individuals" guardrail in
    # `ANALYZE_GUARDRAILS_PROMPT`. NRP is included because per-language NER
    # models can label given names as NRP; ORGANIZATION stays restored so
    # findings keep useful context. Scoped to `analyze` only —
    # `summarize`/`assign_codes` still restore everything.
    _ANALYZE_RETAINED_PLACEHOLDER_TYPES: ClassVar[frozenset[str]] = frozenset(
        {"PERSON", "NRP"}
    )

    def __init__(
        self,
        executor: LLMCallExecutor,
        llm: LLMPort,
        anonymizer: AnonymizationPort,
        analyze_settings: AnalyzeSettings | None = None,
        judge_llm: LLMPort | None = None,
        evaluator: EvaluationPort | None = None,
        prompt_versions: dict[str, int] | None = None,
        background_judges: BackgroundJudgeRunner | None = None,
    ) -> None:
        self._executor = executor
        self._llm = llm
        self._evaluator = evaluator
        self._background_judges = background_judges
        # {} (never None) so every call site can .get(name) unconditionally;
        # a name absent here (Langfuse unconfigured, or its push failed) just
        # means that flow's LLM call carries no prompt-version span attribute
        # (#398).
        self._prompt_versions: dict[str, int] = prompt_versions or {}
        # Judge calls run on their own connection when one is configured, so
        # the generator does not grade its own output. Falling back to the
        # primary client keeps the default (no JUDGE_LLM_MODEL) behaviour
        # identical to before the judge connection existed, and means call
        # sites never branch — they just use _judge_llm.
        self._judge_llm = judge_llm if judge_llm is not None else llm
        self._anonymizer: AnonymizationPort = anonymizer
        # AnalyzeSettings is endpoint-scoped; default-construct when callers
        # (mostly tests) don't supply one so environment-driven knobs still
        # apply without forcing every construction site to thread the extra
        # argument.
        self._analyze_settings = analyze_settings or AnalyzeSettings()

    @classmethod
    def _is_retained_analyze_placeholder(cls, placeholder: str) -> bool:
        """Return True when ``placeholder`` belongs to a retained entity type.

        Placeholders use the form ``<ENTITY_TYPE_N>`` (e.g. ``<PERSON_0>``,
        ``<LOCATION_3>``), so a prefix match on ``<TYPE_`` correctly handles
        any index Presidio chooses.
        """
        return any(
            placeholder.startswith(f"<{entity_type}_")
            for entity_type in cls._ANALYZE_RETAINED_PLACEHOLDER_TYPES
        )

    async def analyze_bulk(
        self,
        request: AnalysisRequestModel,
        deadline: datetime,
        anonymize: bool = True,
    ) -> AnalysisResultModel:
        """Analyze a batch of feedback records.

        Returns after the analysis call. The judge call is handed to
        ``background_judges`` and runs after the response, sending its scores
        to Langfuse only (#520, ADR-027).

        Also computes the deterministic ``coding_trends`` table from
        record metadata (no LLM) and returns it. When metadata is
        absent the field comes back as ``None`` rather than failing.

        The token-budget guard runs on the *un-anonymised* message, before
        anonymisation, so an over-cap request is rejected without paying
        Presidio's cost (#325). Anonymisation itself runs per record
        (bounding each Presidio call's entity count to one record, instead
        of one quadratic-in-entities call over the whole concatenated
        corpus) and off the event loop thread via ``asyncio.to_thread``, so
        a large batch cannot stall gunicorn's asgi-worker heartbeat.

        Edge cases
        ----------
        - A judge failure is logged by the runner and never reaches the caller.
        - Estimated tokens above the cap → 413 ``payload_too_large``;
          reduce the batch size.
        - Existing regex prompt-injection tripwire still applies and
          returns 422 ``prompt_injection_detected``.
        """
        system_message = build_single_pass_system_message(
            request.output_language,
            compare_sources=includes_both_sources(request.feedback_records),
        )
        user_message = build_analyze_user_message(
            request.prompt, request.feedback_records
        )
        self._executor.check_token_limit(system_message, user_message)

        anonymized_user_message = user_message
        anonymization_mapping: dict[str, str] = {}
        anonymized_prompt = request.prompt
        if anonymize:
            # Anonymise per record, not the one concatenated message:
            # Presidio's within-call entity dedup is quadratic in entity
            # count, so redacting the whole corpus in a single call is
            # superlinear in corpus size. anonymize_records_and_prompt
            # chunks to one Presidio call per record while keeping every
            # record and the prompt in one shared placeholder namespace
            # (#324). Offloaded via to_thread because it is synchronous,
            # CPU-bound work that would otherwise starve gunicorn's
            # heartbeat coroutine (#325) — asyncio.to_thread copies the
            # current contextvars context, so CallContext still propagates.
            with timed() as anonymize_sw:
                (
                    anonymized_records,
                    anonymized_prompt,
                    anonymization_mapping,
                ) = await asyncio.to_thread(
                    self._executor.anonymize_records_and_prompt,
                    request.feedback_records,
                    request.prompt,
                    anonymize,
                )
            logger.info(
                "anonymisation: %d record(s) in %.2fs",
                len(request.feedback_records),
                anonymize_sw.elapsed_seconds,
            )
            anonymized_user_message = build_analyze_user_message(
                anonymized_prompt, anonymized_records
            )

        analyse_timeout = self._executor.check_deadline_and_get_timeout(deadline)
        analyse_response = await self._llm.complete(
            system_message=system_message,
            user_message=anonymized_user_message,
            tenant_id=request.tenant_id,
            response_model=str,
            timeout=analyse_timeout,
            prompt=prompt_ref(self._prompt_versions, ANALYZE_SINGLE_PASS_SYSTEM),
        )
        analysis_text: str = analyse_response.structured

        if anonymize:
            restorable_mapping = {
                placeholder: original
                for placeholder, original in anonymization_mapping.items()
                if not self._is_retained_analyze_placeholder(placeholder)
            }
            analysis_text = self._anonymizer.deanonymize(
                analysis_text, restorable_mapping
            )

        analysis_text = annotate_source_citation_checks(
            analysis_text, request.feedback_records
        )
        analysis_text = format_record_citations(
            analysis_text,
            request.feedback_records,
            request.espo_feedback_base_url,
            request.espo_meeting_base_url,
        )

        if self._background_judges is not None:
            self._background_judges.schedule(
                self._judge_single_pass(
                    source_text=anonymized_user_message,
                    analyst_prompt=anonymized_prompt,
                    analysis=analyse_response.structured,
                    output_language=request.output_language,
                    tenant_id=request.tenant_id,
                ),
                name="analyze_bulk:judge",
            )

        # Deterministic, non-LLM coding-trend table from ORIGINAL metadata
        # (metadata is not anonymised; codes/dates are not PII).
        trend_table = build_coding_trend_table(
            request.feedback_records,
            code_fields=self._analyze_settings.coding_trend_code_fields,
            period=(
                request.period or self._analyze_settings.default_coding_trend_period
            ),
        )

        return AnalysisResultModel(result=analysis_text, coding_trends=trend_table)

    async def _judge_single_pass(
        self,
        *,
        source_text: str,
        analyst_prompt: str,
        analysis: str,
        output_language: str | None,
        tenant_id: str,
    ) -> None:
        """Judge an analysis and send its scores to Langfuse.

        Runs in a background task, after the response is sent, so it has no
        request deadline: ``LLM_TIMEOUT_SECONDS`` bounds each attempt. The
        prompt is built here too, so no judge step can fail the request.
        """
        judge_system = build_analyze_judge_system_message(
            source_text=source_text,
            analyst_prompt=analyst_prompt,
            analysis=analysis,
            output_language=output_language,
        )
        with judge_call():
            judge_response = await self._judge_llm.complete(
                system_message=judge_system,
                user_message=JUDGE_USER_MESSAGE,
                tenant_id=tenant_id,
                response_model=str,
                timeout=self._executor.llm_timeout_seconds,
                prompt=prompt_ref(self._prompt_versions, ANALYZE_JUDGE),
            )
        judged = _parse_analyze_judge_response(judge_response.structured)
        log_judge_components(logger, judged.components)
        record_judge_scores(self._evaluator, judged.components)
