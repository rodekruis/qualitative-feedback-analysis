import logging
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from qfa.domain.coding_trend_models import TrendPeriod
from qfa.domain.models import TenantApiKey

#: Worst-case retry budget of a single ``LLMPort.complete`` call, expressed as a
#: multiple of the per-attempt ``timeout``. The LLM adapter retries transient
#: failures (timeout, rate-limit) up to ``LLM_RETRY_BUDGET_MULTIPLIER * timeout``
#: of wall-clock; ``LLMCallExecutor`` divides the deadline-derived budget by the
#: same factor when sizing a per-attempt timeout, so even the worst-case retry
#: sequence of the last call in a phase still finishes before the request
#: deadline. The adapter and the executor MUST read this one constant so the two
#: stay in lock-step — they live in different layers and cannot share code.
LLM_RETRY_BUDGET_MULTIPLIER: float = 3.0

DEFAULT_ANONYMIZATION_MAX_WORKERS = 4
"""Default thread count for Presidio's parallel entity-detection pass.

Single source of truth shared by ``AnonymizationSettings.max_workers`` and
the ``PresidioAnonymizer`` constructor default. A literal, not
``os.cpu_count()``: an Azure App Service container reports the host's core
count, not the plan's vCPU allocation, and 4 was the measured optimum on
the B3 plan (4 vCPU) — 6 regressed.
"""

DEFAULT_ANONYMIZATION_BATCH_SIZE = 64
"""Default ``nlp.pipe`` batch size for Presidio's entity-detection pass.

Single source of truth shared by ``AnonymizationSettings.batch_size`` and
the ``PresidioAnonymizer`` constructor default. ``batch_size=1`` (spaCy's
own default) makes ``nlp.pipe`` exactly as slow as calling ``nlp()`` per
document — this constant is the whole point of batching through
``nlp.pipe`` in the first place.
"""


class LogSettings(BaseSettings):
    """Define settings for the logger."""

    loglevel: int = logging.DEBUG  # loglevel for "our" packages
    loglevel_3rdparty: int = logging.WARNING  # loglevel for 3rdparty packages
    our_packages: list[str] = [
        # list of "our" packages
        "__main__",
        "qfa",
    ]
    basicConfig: dict[str, Any] = {
        # "basicConfig" of the logging module.
        # Do not include the level parameter here since it's being controlled
        # by the loglevel... parameters above.
        "format": "%(asctime)s:%(levelname)s:%(name)s:%(message)s",
    }

    @field_validator("loglevel", "loglevel_3rdparty", mode="before")
    @classmethod
    def string_to_loglevel(cls, v: str) -> int:
        """Convert a string to a loglevel."""
        try:
            return int(v)
        except (TypeError, ValueError):
            v = v.lower()
            if v == "debug":
                return logging.DEBUG
            elif v == "info":
                return logging.INFO
            elif v == "warning":
                return logging.WARNING
            elif v == "error":
                return logging.ERROR
            elif v == "critical":
                return logging.CRITICAL
            else:
                raise ValueError(f"invalid loglevel {v}")


class LLMSettings(BaseSettings):
    """Configuration for the LLM provider connection.

    The provider is inferred from the model string prefix by LiteLLM
    (e.g. ``"azure/gpt-4"`` for Azure OpenAI, ``"azure_ai/mistral-large"``
    for Azure AI serverless endpoints).
    """

    model_config = SettingsConfigDict(env_prefix="LLM_")

    model: str = "azure/gpt-6.1-sol"
    api_key: SecretStr = Field(default=...)  # required, no default
    api_base: str = ""
    api_version: str = ""
    timeout_seconds: float = 230.0
    max_total_tokens: int = 250_000
    chars_per_token: int = 4


class JudgeLLMSettings(BaseSettings):
    """Optional per-field overrides for the LLM connection used by judge calls.

    Judge calls (the LLM-as-judge quality scores attached to analyse,
    summarise and coding results) can run on a different model than
    generation, so the generator does not grade its own homework. This block
    configures that second connection.

    **Every field is optional and defaults to ``None``, which means "inherit
    the corresponding value from the primary** :class:`LLMSettings` **"**,
    except ``api_version``: unset, it is derived from the judge model's
    provider rather than inherited (ADR-026).
    Deliberately *not* a subclass of :class:`LLMSettings`: that would inherit
    ``api_key``'s required-ness and force a second credential — and therefore a
    new Key Vault secret in every environment — before a judge model could be
    tried at all. Here the credential is inherited by default, so enabling a
    judge on the same Azure resource needs one non-secret variable::

        JUDGE_LLM_MODEL=azure_ai/mistral-medium-3-5
        JUDGE_LLM_API_BASE=https://<resource>.services.ai.azure.com/models

    ``model`` is the switch: while it is unset (or empty) no judge client is
    built at all and judge calls keep using the primary client, so the default
    configuration behaves exactly as it did before this block existed. The
    remaining overrides only take effect once ``model`` is set.

    Note that ``None`` (unset) and ``""`` (explicitly set to empty) differ for
    the string fields: the former inherits the primary's value, the latter
    overrides it to empty. ``timeout_seconds``, ``max_total_tokens`` and
    ``chars_per_token`` are always taken from the primary settings and have no
    judge-side override.

    Resolution against the primary settings happens once at composition, in
    :func:`qfa.api.composition.resolve_judge_llm_settings`.
    """

    model_config = SettingsConfigDict(env_prefix="JUDGE_LLM_")

    model: str | None = None
    api_key: SecretStr | None = None
    api_base: str | None = None
    api_version: str | None = None


class OrchestratorSettings(BaseSettings):
    """Cross-cutting configuration shared by every orchestrator use case.

    Per-endpoint tuning lives in its own settings class (e.g.
    :class:`AnalyzeSettings`) so the eventual split into
    one-use-case-per-module (per ADR-011) doesn't require renaming
    env-vars in production. Only knobs that genuinely apply to *every*
    use case, such as token-budget estimation, stay here.
    """

    model_config = SettingsConfigDict(env_prefix="ORCHESTRATOR_")

    chars_per_token: int = 4


class AnalyzeSettings(BaseSettings):
    """Configuration specific to the ``POST /v1/analyze-bulk`` endpoint."""

    model_config = SettingsConfigDict(env_prefix="ANALYZE_")

    coding_trend_code_fields: list[str] = Field(
        default_factory=lambda: ["coding_level_1", "coding_level_2", "coding_level_3"],
        description="Metadata keys holding coding labels (comma-separated strings).",
    )
    default_coding_trend_period: TrendPeriod = Field(
        default="week",
        description=(
            "Server-side default granularity for the coding-trend table."
            " Callers can override per-request via the analyze request"
            " body's ``period`` field. ``week`` is usually right; ``month``"
            " suits multi-year corpora; ``day`` short-window deep-dives."
        ),
    )


class CodingSettings(BaseSettings):
    """Configuration specific to the ``POST /v1/assign-codes`` endpoint.

    Endpoint-scoped for the same reason as :class:`AnalyzeSettings`: only
    knobs that apply to *every* use case live in
    :class:`OrchestratorSettings`, so a coding-only knob never has to be
    renamed in production when it turns out not to generalise.
    """

    model_config = SettingsConfigDict(env_prefix="CODING_")

    max_concurrent_judges: int = Field(
        default=8,
        ge=1,
        description=(
            "Maximum per-level judge calls running concurrently within one"
            " assign-codes request, across all selected paths. The fan-out is"
            " len(selected) x hierarchy levels and the pick response has no"
            " maximum length, so a large coding framework (or a pick that"
            " selects many paths) would otherwise burst past the provider's"
            " request/token rate limit. Set to 1 for fully sequential"
            " judging."
        ),
    )


class KoboSettings(BaseSettings):
    """Configuration for ``POST /v1/kobo/assign-codes`` (ADR-028)."""

    model_config = SettingsConfigDict(env_prefix="KOBO_")

    server_url: str = Field(
        default="https://kobo.ifrc.org",
        pattern=r"^https://[^/?#@\s]+/?$",
        description=(
            "Origin of the Kobo server that receives the write-backs. The"
            " only host that gets the Kobo token, so callers cannot choose"
            " it (ADR-028)."
        ),
    )
    max_concurrent_jobs: int = Field(
        default=4,
        ge=1,
        description=(
            "Kobo coding jobs that run at the same time in one process."
            " Kobo calls the endpoint once per new submission, so a sync of"
            " many offline submissions arrives as a burst; the other jobs"
            " wait in memory, and a restart loses them."
        ),
    )
    max_pending_jobs: int = Field(
        default=100,
        ge=1,
        description=(
            "Kobo coding jobs that run or wait in one process. Above this"
            " number the endpoint returns 503 and Kobo retries the call later."
        ),
    )


class AnonymizationSettings(BaseSettings):
    """Configuration for the Presidio-based anonymisation adapter.

    Both knobs are pure throughput tuning: neither changes which entities
    get detected or how they are redacted, only how the detection pass is
    batched and parallelised (see ADR-003's amendment).
    """

    model_config = SettingsConfigDict(env_prefix="ANONYMIZATION_")

    max_workers: int = Field(
        default=DEFAULT_ANONYMIZATION_MAX_WORKERS,
        ge=1,
        description=(
            "Threads used to parallelise Presidio's entity-detection pass"
            " across a batch. Allocation from the shared placeholder"
            " namespace stays serial regardless of this value, so output is"
            " identical at every setting. Set to 1 to restore fully serial"
            " detection — the kill switch if shared-engine concurrency ever"
            " misbehaves in production."
        ),
    )
    batch_size: int = Field(
        default=DEFAULT_ANONYMIZATION_BATCH_SIZE,
        ge=1,
        description="spaCy `nlp.pipe` batch size for the detection pass.",
    )


class AuthSettings(BaseSettings):
    """Configuration for API-key based authentication."""

    model_config = SettingsConfigDict(env_prefix="AUTH_")

    api_keys: list[TenantApiKey] = Field(default=...)  # required, no default


class DatabaseSettings(BaseSettings):
    """Configuration for the PostgreSQL database connection.

    Attributes
    ----------
    url : str
        Database connection URL (asyncpg dialect).
    """

    model_config = SettingsConfigDict(env_prefix="DB_")

    url: str = ""
    host: str = ""
    port: int = 5432
    name: str = ""
    user: str = ""
    password: SecretStr | None = None
    auth_mode: Literal["password", "entra"] = "password"
    aad_scope: str = "https://ossrdbms-aad.database.windows.net/.default"

    @model_validator(mode="after")
    def _require_url_or_parts(self) -> "DatabaseSettings":
        if self.url:
            return self

        if not self.host:
            raise ValueError("DB_HOST must be set when DB_URL is not provided")
        if not self.user:
            raise ValueError("DB_USER must be set when DB_URL is not provided")
        if not self.name:
            raise ValueError("DB_NAME must be set when DB_URL is not provided")
        if self.port <= 0:
            raise ValueError("DB_PORT must be greater than 0")
        if self.auth_mode == "password" and self.password is None:
            raise ValueError(
                "DB_PASSWORD must be set when DB_AUTH_MODE=password "
                "and DB_URL is not provided"
            )
        return self


class NetworkSettings(BaseSettings):
    """Configuration for network settings."""

    model_config = SettingsConfigDict(env_prefix="NETWORK_")
    host: str = "0.0.0.0"  # noqa: S104 (hardcoded-bind-all-interfaces)
    port: int = 8000


class TelemetrySettings(BaseSettings):
    """Azure Monitor / Application Insights telemetry configuration.

    Kept as its own group with no required fields so it can be constructed
    standalone at import time (``qfa.main`` reads it before building the full
    application graph) without tripping the required env-vars of the other
    settings groups.
    """

    # No env_prefix: the Azure App Service injects the fixed variable name
    # APPLICATIONINSIGHTS_CONNECTION_STRING, which maps to the field below.
    model_config = SettingsConfigDict()

    applicationinsights_connection_string: SecretStr | None = None
    """Azure Application Insights connection string.

    Read from ``APPLICATIONINSIGHTS_CONNECTION_STRING`` (set on the App Service
    by ``infra/app_service.tf``). When present, ``qfa.main`` initialises the
    Azure Monitor OpenTelemetry SDK with it; unset in local dev, which leaves
    telemetry export disabled. Held as ``SecretStr`` — it embeds an ingestion
    key — so it is masked in logs and ``model_dump`` output.
    """


class LangfuseSettings(BaseSettings):
    """Configuration for Langfuse call tracing (self-hosted instance).

    No required fields, so it constructs cleanly with tracing disabled —
    the local-dev case, exactly like :class:`TelemetrySettings`.
    :func:`qfa.api.composition.configure_langfuse_tracking` is a no-op while
    ``public_key``/``secret_key`` are unset.

    ``host`` has no cloud default: this deployment always points at a
    self-hosted instance, so leaving it unset while the keys are set would
    otherwise send call metadata to Langfuse's public cloud by LiteLLM's own
    default — the validator below rejects that combination instead.
    """

    model_config = SettingsConfigDict(env_prefix="LANGFUSE_")

    public_key: str | None = None
    secret_key: SecretStr | None = None
    host: str | None = None

    @model_validator(mode="after")
    def _require_host_when_configured(self) -> "LangfuseSettings":
        if (self.public_key or self.secret_key) and not self.host:
            raise ValueError(
                "LANGFUSE_HOST must be set when LANGFUSE_PUBLIC_KEY or "
                "LANGFUSE_SECRET_KEY is set — this deployment self-hosts "
                "Langfuse and never falls back to Langfuse Cloud"
            )
        return self


class AppSettings(BaseSettings):
    """Root configuration composing all sub-settings groups."""

    llm: LLMSettings = Field(default_factory=LLMSettings)
    judge_llm: JudgeLLMSettings = Field(default_factory=JudgeLLMSettings)
    orchestrator: OrchestratorSettings = Field(default_factory=OrchestratorSettings)
    analyze: AnalyzeSettings = Field(default_factory=AnalyzeSettings)
    coding: CodingSettings = Field(default_factory=CodingSettings)
    kobo: KoboSettings = Field(default_factory=KoboSettings)
    anonymization: AnonymizationSettings = Field(default_factory=AnonymizationSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    log: LogSettings = Field(default_factory=LogSettings)
    db: DatabaseSettings = Field(default_factory=DatabaseSettings)
    network: NetworkSettings = Field(default_factory=NetworkSettings)
    telemetry: TelemetrySettings = Field(default_factory=TelemetrySettings)
    langfuse: LangfuseSettings = Field(default_factory=LangfuseSettings)
    debug: bool = False
    """Whether to enable debug mode.

    This will, e.g., enable code reloading for the uvicorn server.
    """
