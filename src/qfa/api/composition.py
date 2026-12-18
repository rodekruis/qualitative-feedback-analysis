"""Composition helpers for constructing the application services.

This module is the *domain-graph* half of the composition root. The
FastAPI lifespan in :mod:`qfa.api.app` still owns *infrastructure*
wiring (database engine, usage repository, ``TrackingLLMAdapter``,
``app.state`` attachment, logging setup) but delegates the construction
of the application services themselves — together with their driven
adapters that don't require the database — to this module.

:func:`build_services` returns every application service as a
:class:`ServiceGraph`; :func:`build_analyze_service` is the narrower entry
point for callers (scripts, notebooks) that only want the analyze use case.

Why it lives here rather than at package root:

- ``qfa.api`` already has import-linter permission to import both
  ``qfa.services`` and ``qfa.adapters``; placing the factory here
  keeps the existing contracts untouched.
- ``AGENTS.md`` designates ``qfa.api.app`` as the composition root,
  and this module is a sibling extraction — the architectural role
  hasn't moved, just the construction code.

The factories are intentionally **pure** with respect to the API server's
runtime concerns. They do not construct a database engine, do not
wrap the LLM in :class:`~qfa.adapters.tracking_llm.TrackingLLMAdapter`,
and do not read API keys. Callers that need those concerns
(notably the FastAPI lifespan) build them and pass the wrapped LLM in
via the ``llm`` keyword argument. Callers that don't (scripts,
notebooks, ad-hoc evaluation harnesses) call ``build_services`` (or one
of its single-service wrappers) with no overrides and get services over
a plain LiteLLM client.

Besides the driven adapters, this module also builds the
:class:`~qfa.services.llm_call_executor.LLMCallExecutor` the services
delegate their LLM-call scaffolding to. Per ADR-017 that collaborator is
*injected*, not self-constructed, so the composition root stays the one
place where the object graph is assembled — and there is exactly **one**
executor instance, shared by every service.

The services may hold *two* LLM connections: the primary one used for
generation, and an optional second one used only for judge calls, configured
via ``JUDGE_LLM_*``. :func:`resolve_judge_llm_settings` applies the
judge/primary inheritance rule here, once, before either client is built.
"""

from __future__ import annotations

import base64
import importlib.resources
import logging
from dataclasses import dataclass

import litellm
import yaml
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Tracer

from qfa.adapters.embedding import build_onnx_embedder
from qfa.adapters.evaluation import LangfuseEvaluationAdapter, NoOpEvaluationAdapter
from qfa.adapters.kobo import KoboClient
from qfa.adapters.presidio_anonymizer import PresidioAnonymizer
from qfa.adapters.prompts import LangfusePromptAdapter, NoOpPromptAdapter
from qfa.domain.ports import EmbeddingPort, EvaluationPort, KoboPort, LLMPort
from qfa.services.analyze import AnalyzeService
from qfa.services.background_judge import BackgroundJudgeRunner
from qfa.services.coding import CodingService
from qfa.services.kobo_coding import KoboCodingService
from qfa.services.llm_call_executor import LLMCallExecutor
from qfa.services.prompt_registry import SYSTEM_PROMPTS
from qfa.services.sensitivity import SensitivityService
from qfa.services.summarize import SummarizeService
from qfa.settings import (
    AppSettings,
    EmbeddingSettings,
    JudgeLLMSettings,
    LangfuseSettings,
    LLMSettings,
)

#: Path Langfuse's self-hosted OTLP/HTTP ingestion listens on, appended to
#: ``LangfuseSettings.host``. Explicit rather than the bare ``/api/public/otel``
#: base, so this exporter's behaviour does not depend on whether the installed
#: ``opentelemetry-exporter-otlp-proto-http`` version auto-appends the signal
#: suffix.
_LANGFUSE_OTLP_TRACES_PATH = "/api/public/otel/v1/traces"

#: Enables Langfuse v4's real-time ingestion path. Without it, spans sent over
#: OTLP still work but can take up to 10 minutes to appear in the UI (Langfuse
#: OpenTelemetry docs). Hardcoded, not a setting: it names the ingestion
#: protocol version this integration was built against, not a deployment knob.
_LANGFUSE_INGESTION_VERSION_HEADER = {"x-langfuse-ingestion-version": "4"}

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ServiceGraph:
    """The application services the API publishes on ``app.state``.

    Epic #112 split the one-time ``Orchestrator`` god class into one
    service per use case (#267 removed the emptied-out class itself), so
    the composition root returns more than one object. Grouping them keeps
    the shared parts of the graph — notably the single
    :class:`~qfa.services.llm_call_executor.LLMCallExecutor` — built once,
    and gives the lifespan one thing to construct and unpack.

    Attributes
    ----------
    sensitivity : SensitivityService
        The detect-sensitive use case, extracted in #263.
    coding : CodingService
        The assign-codes use case, backing ``POST /v1/assign-codes``.
    analyze : AnalyzeService
        The analyze use case (analyze_bulk, analyze_hierarchical),
        extracted in #266.
    summarize : SummarizeService
        The summarize / summarize_bulk use cases, extracted in #264.
    prompt_versions : dict[str, int]
        Current Langfuse prompt version per name in
        :data:`~qfa.services.prompt_registry.SYSTEM_PROMPTS`, from the one
        :func:`build_prompt_versions` call this graph's construction makes.
        The lifespan reads this once and republishes it as
        ``app.state.prompt_versions`` (#398).
    background_judges : BackgroundJudgeRunner
        The one runner the analyze-bulk and summarize-bulk judges run on after
        the response (#520). The lifespan drains it on shutdown.
    kobo_coding : KoboCodingService
        Backs ``POST /v1/kobo/assign-codes`` over the same ``coding``.
    kobo_jobs : BackgroundJudgeRunner
        A separate runner for the Kobo jobs (ADR-028), drained on shutdown.
    """

    sensitivity: SensitivityService
    coding: CodingService
    analyze: AnalyzeService
    summarize: SummarizeService
    prompt_versions: dict[str, int]
    background_judges: BackgroundJudgeRunner
    kobo_coding: KoboCodingService
    kobo_jobs: BackgroundJudgeRunner


def resolve_judge_llm_settings(
    primary: LLMSettings, judge: JudgeLLMSettings
) -> LLMSettings | None:
    """Resolve the judge connection settings against the primary ones.

    This is the *single* place the judge/primary inheritance rule is applied,
    so no ``judge.x or primary.x`` fallback has to be repeated at any call
    site. It runs before either client is built.

    The rule is per field: an explicitly set ``JUDGE_LLM_*`` field overrides
    only itself, every unset field (``None``) keeps the primary's value —
    including ``api_key``, which is why enabling a judge model needs no new
    secret. ``api_version`` is the exception: it depends on the model's
    provider, so an unset one is left empty for the client to derive from
    the judge model (see ``default_api_version``, ADR-026), never inherited.
    ``timeout_seconds``, ``max_total_tokens`` and ``chars_per_token``
    have no judge-side override and always come from ``primary``.

    Parameters
    ----------
    primary : LLMSettings
        The primary (generation) LLM connection settings, i.e. ``LLM_*``.
    judge : JudgeLLMSettings
        The judge overrides, i.e. ``JUDGE_LLM_*``.

    Returns
    -------
    LLMSettings | None
        ``None`` when ``judge.model`` is unset or empty — meaning no separate
        judge connection is configured and judge calls should keep using the
        primary client. Otherwise a complete :class:`LLMSettings` describing
        the judge connection, ready to hand to ``build_llm_client``.
    """
    if not judge.model:
        return None

    # Only fields the operator actually set appear in the update, so an unset
    # field falls through to the primary's value untouched.
    overrides = {
        field: value
        for field, value in (
            ("model", judge.model),
            ("api_key", judge.api_key),
            ("api_base", judge.api_base),
        )
        if value is not None
    }
    overrides["api_version"] = judge.api_version or ""
    return primary.model_copy(update=overrides)


def build_embedder(settings: EmbeddingSettings) -> EmbeddingPort | None:
    """Build the self-hosted embedding adapter, or return None when unconfigured.

    The embedder is optional: when ``EMBEDDING_MODEL_PATH`` is not set this
    returns ``None``, and a ``mode=hierarchical`` request then fails with
    502 ``analysis_unavailable`` (:class:`~qfa.services.analyze.AnalyzeService`
    raises ``AnalysisError`` when its embedder is ``None``); ``single_pass``
    is unaffected.
    Production deployments set the path variables; local / CI runs omit them
    so the normal test suite never downloads a multi-GB model.

    Parameters
    ----------
    settings : EmbeddingSettings
        Embedding configuration loaded from environment variables.

    Returns
    -------
    EmbeddingPort | None
        A fully-constructed ``OnnxEmbedder`` (for the configured
        ``EMBEDDING_MODEL_KIND``), or ``None`` when ``model_path`` is empty.
    """
    if not settings.model_path:
        logger.info(
            "EMBEDDING_MODEL_PATH not set — hierarchical mode requires it at runtime"
        )
        return None
    return build_onnx_embedder(
        model_kind=settings.model_kind,
        model_path=settings.model_path,
        tokenizer_path=settings.tokenizer_path or settings.model_path,
        revision_hash=settings.revision_hash,
        dense_dim=settings.dense_dim,
        max_tokens=settings.max_tokens,
        intra_op_num_threads=settings.intra_op_num_threads,
        batch_size=settings.batch_size,
    )


def build_evaluator(settings: LangfuseSettings) -> EvaluationPort:
    """Build the live judge-score adapter, or a no-op one when unconfigured.

    Mirrors :func:`build_langfuse_tracer`'s own gate on the same settings:
    while ``LANGFUSE_PUBLIC_KEY``/``LANGFUSE_SECRET_KEY`` are unset, judge
    scores are dropped rather than sent, and every call site still holds a
    real :class:`~qfa.domain.ports.EvaluationPort` (#354).

    Parameters
    ----------
    settings : LangfuseSettings
        Langfuse configuration loaded from environment variables.

    Returns
    -------
    EvaluationPort
        A :class:`~qfa.adapters.evaluation.LangfuseEvaluationAdapter` when
        configured, else a
        :class:`~qfa.adapters.evaluation.NoOpEvaluationAdapter`.
    """
    if settings.public_key is None or settings.secret_key is None:
        logger.debug(
            "LANGFUSE_PUBLIC_KEY/LANGFUSE_SECRET_KEY unset; judge score delivery disabled"
        )
        return NoOpEvaluationAdapter()
    logger.info("Langfuse judge-score delivery configured (host=%s)", settings.host)
    return LangfuseEvaluationAdapter(settings)


def build_prompt_versions(settings: LangfuseSettings) -> dict[str, int]:
    """Push every hardcoded system prompt to Langfuse; return its current version per name.

    Mirrors :func:`build_evaluator`'s own gate on the same settings: while
    ``LANGFUSE_PUBLIC_KEY``/``LANGFUSE_SECRET_KEY`` are unset, no push
    happens and every name is simply absent from ``GET /v1/health``'s
    ``prompts`` field. Runs once, at startup, before the server accepts
    traffic — never on the request path (#398). Synchronous and blocking:
    :class:`~qfa.adapters.prompts.LangfusePromptAdapter` keeps each round
    trip to a short, fixed timeout with no retry, so the worst case across
    all 12 prompts stays well inside gunicorn's worker startup deadline.

    Parameters
    ----------
    settings : LangfuseSettings
        Langfuse configuration loaded from environment variables.

    Returns
    -------
    dict[str, int]
        Current Langfuse version for each name in
        :data:`~qfa.services.prompt_registry.SYSTEM_PROMPTS` whose push
        succeeded. Empty when Langfuse is unconfigured, or when every push
        failed.
    """
    if settings.public_key is None or settings.secret_key is None:
        logger.debug(
            "LANGFUSE_PUBLIC_KEY/LANGFUSE_SECRET_KEY unset; prompt sync disabled"
        )
        return NoOpPromptAdapter().sync(SYSTEM_PROMPTS)
    logger.info("Langfuse prompt sync configured (host=%s)", settings.host)
    return LangfusePromptAdapter(settings).sync(SYSTEM_PROMPTS)


def register_custom_model_prices() -> None:
    """Load custom model pricing from the bundled YAML resource.

    Registers models with LiteLLM so that ``completion_cost()`` works
    for models not in the built-in cost map. Idempotent: LiteLLM's
    ``register_model`` overwrites existing entries with the same key,
    so repeated calls (e.g. once per ``build_services`` in a notebook)
    are safe.
    """
    prices_path = importlib.resources.files("qfa.resources").joinpath(
        "model_prices.yaml"
    )
    with importlib.resources.as_file(prices_path) as f:
        custom_prices = yaml.safe_load(f.read_text())
    if custom_prices and custom_prices.get("models"):
        litellm.register_model(custom_prices["models"])
        logger.info(
            "Registered %d custom model price(s) for %s",
            len(custom_prices["models"]),
            list(custom_prices["models"].keys()),
        )


def build_langfuse_tracer(settings: LangfuseSettings) -> Tracer:
    """Build the tracer used to emit one Langfuse span per completion.

    :class:`~qfa.adapters.llm_client.LiteLLMClient` uses this to emit one
    span per call, for browsing individual calls in Langfuse. Always returns
    a tracer bound to its **own**, independent
    ``TracerProvider`` — never the process-global one
    :func:`qfa.telemetry.configure_telemetry` may install for Application
    Insights. Mixing the two would ship Langfuse-shaped span attributes into
    App Insights (and vice versa) regardless of whether either integration is
    actually configured, since a global provider is shared by every caller of
    ``opentelemetry.trace.get_tracer``.

    While ``LANGFUSE_PUBLIC_KEY``/``LANGFUSE_SECRET_KEY`` are unset — the
    local-dev case, mirroring :func:`qfa.telemetry.configure_telemetry` — the
    returned tracer has no span processor attached, so every span it creates
    is simply dropped and nothing is exported; callers do not need to know
    whether Langfuse is configured. Otherwise attaches an OTLP/HTTP exporter
    authenticated with HTTP Basic Auth (``public_key:secret_key``), per
    Langfuse's self-hosted OpenTelemetry ingestion contract. Postgres
    (``GET /v1/usage``) stays the source of truth for cost/token totals;
    this is for browsing individual traces, not accounting.
    """
    provider = TracerProvider()
    if settings.public_key is None or settings.secret_key is None:
        logger.debug(
            "LANGFUSE_PUBLIC_KEY/LANGFUSE_SECRET_KEY unset; Langfuse tracing disabled"
        )
    else:
        credentials = f"{settings.public_key}:{settings.secret_key.get_secret_value()}"
        auth_header = base64.b64encode(credentials.encode()).decode()
        exporter = OTLPSpanExporter(
            endpoint=f"{(settings.host or '').rstrip('/')}{_LANGFUSE_OTLP_TRACES_PATH}",
            headers={
                "Authorization": f"Basic {auth_header}",
                **_LANGFUSE_INGESTION_VERSION_HEADER,
            },
        )
        provider.add_span_processor(BatchSpanProcessor(exporter))
        logger.info("Langfuse call tracing configured (host=%s)", settings.host)
    return provider.get_tracer("qfa.adapters.llm_client")


def build_services(
    settings: AppSettings,
    *,
    llm: LLMPort | None = None,
    judge_llm: LLMPort | None = None,
    embedder: EmbeddingPort | None = None,
    evaluator: EvaluationPort | None = None,
    prompt_versions: dict[str, int] | None = None,
    kobo: KoboPort | None = None,
) -> ServiceGraph:
    """Construct every application service from application settings.

    Makes one Langfuse prompt-sync round trip (via
    :func:`build_prompt_versions`) when Langfuse is configured — the only
    I/O this factory itself performs; everything else it builds is
    constructed, not called. Every other network-facing dependency
    (the LLM client, the tracer, the evaluator) is either injected already
    built or does its I/O lazily, on the request path.

    This is the shared composition point used by both the FastAPI
    lifespan and out-of-process callers (scripts, notebooks). It owns
    the construction of the services' driven dependencies that do
    not require a database connection: the anonymiser, the LLM client
    (when not overridden), and the optional embedder — plus the one
    :class:`LLMCallExecutor` every service shares.

    Every service is built over the *same*
    :class:`~qfa.services.llm_call_executor.LLMCallExecutor`, so the
    per-call timeout, the token ceiling and the anonymiser are configured
    once for the whole graph rather than per use case.

    Parameters
    ----------
    settings : AppSettings
        Loaded application settings. Sub-settings consulted:
        ``llm`` (for the default LLM client), ``embedding`` (for the
        default embedder), ``orchestrator``, and ``analyze``.
    llm : LLMPort | None, optional
        Pre-built LLM port to use instead of constructing one from
        ``settings.llm``. The FastAPI lifespan passes a
        :class:`~qfa.adapters.tracking_llm.TrackingLLMAdapter` here so
        usage is recorded; scripts can pass a logging wrapper or a fake
        for offline runs. ``None`` (the default) builds a plain
        ``LiteLLMClient`` — suitable for one-shot scripts that don't
        need DB-backed tracking.
    judge_llm : LLMPort | None, optional
        Pre-built LLM port for judge calls, mirroring ``llm``. The FastAPI
        lifespan passes a second ``TrackingLLMAdapter`` here so judge usage
        and cost are recorded too. ``None`` (the default) builds one from
        ``settings.judge_llm`` resolved against ``settings.llm`` — and stays
        ``None`` when ``JUDGE_LLM_MODEL`` is unset, in which case the
        services run judge calls on the primary client, exactly as they
        did before the judge connection existed. Note this is resolved
        independently of ``llm``: a caller that injects a fake primary and
        has ``JUDGE_LLM_MODEL`` set in the environment should inject a judge
        fake too, or it will get a real judge client alongside the fake.
    embedder : EmbeddingPort | None, optional
        Pre-built embedder to use instead of constructing one from
        ``settings.embedding``. Pass an explicit value when the caller
        has already constructed one (e.g. the lifespan, which logs its
        construction before delegating). ``None`` (the default) builds
        one via :func:`build_embedder` and may legitimately remain
        ``None`` when the embedding model path is unset — in that case
        hierarchical analysis will fail at runtime with ``AnalysisError``
        (single-pass remains usable). Only :class:`AnalyzeService` takes
        it; no other use case needs an embedder.
    evaluator : EvaluationPort | None, optional
        Pre-built live judge-score adapter to use instead of constructing
        one from ``settings.langfuse``. ``None`` (the default) builds one
        via :func:`build_evaluator`, which never itself returns ``None`` —
        it is a :class:`~qfa.adapters.evaluation.NoOpEvaluationAdapter`
        when Langfuse is unconfigured, so :class:`AnalyzeService`,
        :class:`SummarizeService`, and :class:`CodingService` always hold
        a real :class:`~qfa.domain.ports.EvaluationPort` (#354).
    prompt_versions : dict[str, int] | None, optional
        Pre-built ``{name: version}`` map to use instead of pushing
        :data:`~qfa.services.prompt_registry.SYSTEM_PROMPTS` to Langfuse.
        ``None`` (the default) builds one via :func:`build_prompt_versions`,
        which blocks on one Langfuse round trip per name but never raises —
        an unconfigured or failing push simply leaves a name's version
        absent (#398).
    kobo : KoboPort | None, optional
        Pre-built Kobo adapter; ``None`` (the default) builds a
        :class:`~qfa.adapters.kobo.KoboClient`, which does no I/O until a
        Kobo job runs.

    Returns
    -------
    ServiceGraph
        The fully wired services, sharing one executor and one anonymiser,
        ready to be published on ``app.state``.
    """
    register_custom_model_prices()

    if llm is None:
        # Local import keeps the module free of the FastAPI-specific
        # LLM factory at import time and avoids a circular dependency
        # with qfa.api.app (which imports this module).
        from qfa.api.app import build_llm_client

        llm = build_llm_client(settings.llm)

    if judge_llm is None:
        judge_settings = resolve_judge_llm_settings(settings.llm, settings.judge_llm)
        # None here means no judge model is configured; the services then
        # route judge calls to the primary client.
        if judge_settings is not None:
            from qfa.api.app import build_llm_client  # local import, as above

            judge_llm = build_llm_client(judge_settings)

    if embedder is None:
        embedder = build_embedder(settings.embedding)

    if evaluator is None:
        evaluator = build_evaluator(settings.langfuse)

    if prompt_versions is None:
        prompt_versions = build_prompt_versions(settings.langfuse)

    anonymizer = PresidioAnonymizer(
        max_workers=settings.anonymization.max_workers,
        batch_size=settings.anonymization.batch_size,
    )
    # The shared LLM-call scaffolding is an injected collaborator, not a base
    # class (ADR-017), so the composition root builds it here and hands the
    # same instance to every service rather than letting each construct its
    # own. It is built over the *primary* LLM connection; judge calls override
    # the client per call.
    executor = LLMCallExecutor(
        llm=llm,
        anonymizer=anonymizer,
        settings=settings.orchestrator,
        llm_timeout_seconds=settings.llm.timeout_seconds,
        max_total_tokens=settings.llm.max_total_tokens,
    )

    background_judges = BackgroundJudgeRunner()

    # The one-shot pick stays on the primary connection; only the
    # per-level judge follows judge_llm (#310).
    coding = CodingService(
        llm=llm,
        judge_llm=judge_llm,
        anonymizer=anonymizer,
        executor=executor,
        evaluator=evaluator,
        prompt_versions=prompt_versions,
        coding_settings=settings.coding,
    )
    kobo_jobs = BackgroundJudgeRunner()

    analyze = AnalyzeService(
        executor=executor,
        llm=llm,
        judge_llm=judge_llm,
        anonymizer=anonymizer,
        settings=settings.orchestrator,
        analyze_settings=settings.analyze,
        max_total_tokens=settings.llm.max_total_tokens,
        embedder=embedder,
        evaluator=evaluator,
        prompt_versions=prompt_versions,
        background_judges=background_judges,
    )

    return ServiceGraph(
        # The classification stays on the primary connection; only the
        # judge follows judge_llm, as in coding and analyse.
        sensitivity=SensitivityService(
            executor=executor,
            judge_llm=judge_llm,
            evaluator=evaluator,
            prompt_versions=prompt_versions,
        ),
        coding=coding,
        analyze=analyze,
        # Neither summarisation path runs the token-budget guard or needs an
        # embedder, so the service asks for neither — the constructor is the
        # use cases' real dependency surface (ADR-017, option A).
        summarize=SummarizeService(
            llm=llm,
            judge_llm=judge_llm,
            anonymizer=anonymizer,
            executor=executor,
            evaluator=evaluator,
            prompt_versions=prompt_versions,
            background_judges=background_judges,
        ),
        prompt_versions=prompt_versions,
        background_judges=background_judges,
        kobo_coding=KoboCodingService(
            coding=coding,
            kobo=kobo if kobo is not None else KoboClient(settings.kobo.server_url),
            jobs=kobo_jobs,
            max_concurrent_jobs=settings.kobo.max_concurrent_jobs,
            max_pending_jobs=settings.kobo.max_pending_jobs,
        ),
        kobo_jobs=kobo_jobs,
    )


def build_analyze_service(
    settings: AppSettings,
    *,
    llm: LLMPort | None = None,
    judge_llm: LLMPort | None = None,
    embedder: EmbeddingPort | None = None,
) -> AnalyzeService:
    """Build only the :class:`AnalyzeService` half of :func:`build_services`.

    Convenience wrapper for scripts and notebooks that drive
    ``analyze_bulk`` / ``analyze_hierarchical`` in-process. Pass
    ``embedder`` (or configure ``EMBEDDING_MODEL_PATH``) for the
    hierarchical mode; without one it raises ``AnalysisError`` at request
    time and ``single_pass`` still works.
    """
    services = build_services(settings, llm=llm, judge_llm=judge_llm, embedder=embedder)
    return services.analyze
