"""Port interfaces (protocols) for the feedback analysis backend.

Driven ports declared here use ``typing.Protocol`` for structural
subtyping per ADR-002. Each application service in ``qfa.services`` is
exposed as its own concrete class per ADR-011 and ADR-017 (no driving
port).
"""

import datetime as dt
from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from qfa.domain.models import (
    AuthKeyInfo,
    KeyCreationResponse,
    KoboForm,
    KoboSubmissionTarget,
    LLMResponse,
    PromptRef,
    T_Response,
    TenantApiKey,
    TenantInfo,
)
from qfa.domain.usage_models import (
    LLMCallRecord,
    OperationUsageStats,
    TenantUsageStats,
)


@runtime_checkable
class EvaluationPort(Protocol):
    """Port for recording a named judge-quality score against a live trace.

    Synchronous by design, for the same reason as :class:`EmbeddingPort`:
    every known implementation is a fast, local, non-raising call — the
    Langfuse client queues the score for background delivery and never
    surfaces a delivery failure to the caller (verified against the
    installed ``langfuse`` client: ``create_score`` catches every
    exception itself). If a future adapter needs real I/O, an async
    variant can be added then.
    """

    def record_score(
        self, *, trace_id: str, name: str, value: float, endpoint: str
    ) -> None:
        """Record one named score against ``trace_id``.

        Parameters
        ----------
        trace_id : str
            32-character lowercase hex trace identifier. Callers derive
            this from ``CallContext.call_id`` (``call_id.hex``), so a
            score can be joined to the ``LLMCallRecord`` rows sharing the
            same call.
        name : str
            Score name, e.g. ``"faithfulness"``, ``"coverage"``,
            ``"clarity"``, ``"quality_score"``.
        value : float
            The score value, in ``[0, 1]``.
        endpoint : str
            Operation that produced the score, e.g. ``"summarize"``. Stored
            on the score itself so dashboards can filter scores by endpoint.
        """
        ...


@runtime_checkable
class EmbeddingPort(Protocol):
    """Port for a multilingual text-embedding model.

    Implementations MUST be multilingual: community feedback is
    multilingual, and a monolingual model would cluster by language
    instead of theme. ``embed`` returns one dense vector per input text,
    in input order.

    Synchronous by design: encoding is CPU-bound local computation, not
    an I/O call (contrast :meth:`LLMPort.complete`). If a future
    externalised adapter makes embedding I/O-bound, an async variant can
    be added then.
    """

    def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """Return one dense embedding vector per input text, in order.

        Parameters
        ----------
        texts : tuple[str, ...]
            The texts to embed. May be empty.

        Returns
        -------
        tuple[tuple[float, ...], ...]
            One vector (tuple of floats) per input text, same length and
            order as ``texts``. Every vector has the same dimensionality.
        """
        ...


class LLMPort(Protocol):
    """Port for interacting with a large-language-model provider.

    Implementations must translate provider-specific details into the
    domain ``LLMResponse`` model.
    """

    async def complete(
        self,
        system_message: str,
        user_message: str,
        tenant_id: str,
        response_model: type[T_Response],
        timeout: float = 20.0,
        prompt: PromptRef | None = None,
    ) -> LLMResponse[T_Response]:
        """Send a completion request to the LLM provider.

        Parameters
        ----------
        system_message : str
            The system-level instruction for the model.
        user_message : str
            The user-level message to complete.
        tenant_id : str
            Tenant identifier for tracking and billing.
        response_model : type[T_Response]
            The Pydantic model to parse the response into.
        timeout : float
            Maximum time in seconds to wait for a response.
        prompt : PromptRef | None
            The Langfuse prompt name and version this call's
            ``system_message`` was built from (see
            :mod:`qfa.services.prompt_registry`,
            :func:`qfa.services.prompt_names.prompt_ref`), for trace
            linking (#398). ``None`` (the default) tags the call with no
            prompt reference — Langfuse is unconfigured, or that name's
            push failed.

        Returns
        -------
        LLMResponse
            The model's response including token usage.
        """
        ...

    def record_token_limit_exceeded(self, *, estimated_tokens: int, limit: int) -> None:
        """Trace a request rejected for size before any :meth:`complete` call.

        Called just before ``FeedbackTooLargeError`` is raised, so the
        rejection is visible in Langfuse although no LLM call happens.
        Must not raise. The default does nothing, for test doubles.
        """
        return None


class RequestTracePort(Protocol):
    """Port for tracing a request that the API rejects before any LLM call."""

    def record_rejected_request(
        self, *, reason: str, status_message: str, metadata: Mapping[str, object]
    ) -> None:
        """Trace one rejection in the trace of the active request.

        ``reason`` is the span-name suffix, for example ``validation_error``.
        ``metadata`` must hold no request content. Must not raise.
        """
        ...


class PromptPort(Protocol):
    """Port for mirroring hardcoded system prompts to Langfuse for versioning.

    The repo's hardcoded prompt text (:mod:`qfa.services.prompt_registry`)
    is always the ground truth; this port never feeds text back into a call.
    Synchronous, like :class:`EvaluationPort` and :class:`EmbeddingPort`: a
    real implementation does blocking network I/O (one ``get_prompt``/
    ``create_prompt`` round trip per name), but :meth:`sync` runs once,
    synchronously, during app startup before the server accepts traffic —
    never on the request path — and its adapter keeps each round trip to a
    short, fixed timeout with no retry (see
    :class:`~qfa.adapters.prompts.LangfusePromptAdapter`), so blocking
    startup on it stays bounded.
    """

    def sync(self, prompts: Mapping[str, str]) -> dict[str, int]:
        """Make sure every name in ``prompts`` exists in Langfuse at that exact text.

        For each ``name: text`` pair: when no version exists yet, or the
        current version's text differs from ``text``, create a new Langfuse
        version. Returns ``{name: current_version}`` for every key in
        ``prompts`` whose lookup/create succeeded, whether or not this call
        created a new version — a name whose call failed is left out (never
        raised) so one bad name cannot block the others.
        """
        ...


class UsageRepositoryPort(Protocol):
    """Port for recording and querying LLM usage data."""

    async def record_call(self, record: LLMCallRecord) -> None:
        """Record a single LLM call attempt.

        Parameters
        ----------
        record : LLMCallRecord
            The call record to persist.
        """
        ...

    async def get_usage_stats_for_one_tenant(
        self,
        tenant_id: str,
        from_: dt.datetime | None = None,
        to: dt.datetime | None = None,
    ) -> TenantUsageStats:
        """Get aggregated usage stats for a single tenant.

        Parameters
        ----------
        tenant_id : str
            The tenant to query.
        from_ : datetime | None
            Inclusive lower bound (UTC tz-aware), or None.
        to : datetime | None
            Exclusive upper bound (UTC tz-aware), or None.

        Returns
        -------
        TenantUsageStats
            Stats for the tenant. When no calls match the window, a
            zero-valued ``TenantUsageStats`` is returned (never None).
        """
        ...

    async def get_all_usage_by_tenant(
        self,
        from_: dt.datetime | None = None,
        to: dt.datetime | None = None,
    ) -> list[TenantUsageStats]:
        """Get per-tenant stats plus a grand total entry (tenant_id=None).

        Parameters
        ----------
        from_ : datetime | None
            Inclusive lower bound (UTC tz-aware), or None.
        to : datetime | None
            Exclusive upper bound (UTC tz-aware), or None.

        Returns
        -------
        list[TenantUsageStats]
            Per-tenant stats followed by a grand total entry.
        """
        ...

    async def get_all_usage_by_operation(
        self,
        from_: dt.datetime | None = None,
        to: dt.datetime | None = None,
    ) -> list[OperationUsageStats]:
        """Get per-operation stats with nested per-tenant breakdown plus grand total.

        Inverse hierarchy of :meth:`get_all_usage_by_tenant`: top-level
        aggregation is by orchestrator operation; each operation block
        carries a tuple of per-tenant blocks. The grand-total entry
        (``operation=None``) is always emitted last, matching the
        convention used by :meth:`get_all_usage_by_tenant`.

        Parameters
        ----------
        from_ : datetime | None
            Inclusive lower bound (UTC tz-aware), or None.
        to : datetime | None
            Exclusive upper bound (UTC tz-aware), or None.

        Returns
        -------
        list[OperationUsageStats]
            Per-operation stats followed by a grand total entry.
        """
        ...


class AnonymizationPort(Protocol):
    """Port for anonymising and de-anonymising user-supplied text.

    Implementations replace named entities (people, locations, phone
    numbers, etc.) in ``text`` with stable placeholders, returning the
    redacted text together with a mapping that can be used to restore
    the original values via ``deanonymize``.

    Implementations must be deterministic for a given input within a
    single call (same entity replaced by the same placeholder);
    ``anonymize_batch`` is the multi-text form of that guarantee.
    """

    def anonymize(self, text: str) -> tuple[str, dict[str, str]]:
        """Replace sensitive entities in ``text`` with placeholders.

        Parameters
        ----------
        text : str
            The text to anonymise.

        Returns
        -------
        tuple[str, dict[str, str]]
            The anonymised text and a mapping from placeholder to
            original value, suitable for passing to ``deanonymize``.
        """
        ...

    def anonymize_batch(
        self, texts: tuple[str, ...]
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """Replace sensitive entities in every text, sharing one namespace.

        Each call opens an independent placeholder namespace, so
        **mappings returned by separate calls must never be merged** —
        the same placeholder means different things in each, and merging
        silently substitutes one call's value into the other's text.
        Callers needing one namespace across several texts must pass them
        all to a single ``anonymize_batch`` call.

        Parameters
        ----------
        texts : tuple[str, ...]
            The texts to anonymise. May be empty.

        Returns
        -------
        tuple[tuple[str, ...], dict[str, str]]
            The anonymised texts, same length and order as ``texts``, and
            one placeholder-to-original mapping covering all of them.
            Every placeholder maps to exactly one original value, and a
            value recurring in two texts gets the same placeholder as
            long as it is detected as the same entity type.
        """
        ...

    def deanonymize(self, text: str, mapping: dict[str, str]) -> str:
        """Restore original values in ``text`` using ``mapping``.

        Parameters
        ----------
        text : str
            The anonymised text, possibly containing placeholders.
        mapping : dict[str, str]
            Placeholder-to-original mapping returned by ``anonymize``.

        Returns
        -------
        str
            The text with placeholders replaced by original values.
        """
        ...


class KoboPort(Protocol):
    """Port for reading a KoboToolbox form and writing results back (ADR-028)."""

    async def fetch_form(
        self, target: KoboSubmissionTarget, version: str | None
    ) -> KoboForm:
        """Read the select questions and choices of the target's form.

        ``version`` is the submission's ``__version__``; ``None`` reads the
        deployed version.

        Raises
        ------
        KoboFormError
            If Kobo refuses the request or stays unreachable.
        """
        ...

    async def write_submission_fields(
        self,
        target: KoboSubmissionTarget,
        values: Mapping[str, str],
    ) -> None:
        """Set ``values`` (field name to text) on the target submission.

        Each call is one edit in Kobo: the submission gets a new ``_uuid``,
        and the REST services of the form do not run again.

        Raises
        ------
        KoboWriteBackError
            If Kobo refuses the edit or stays unreachable.
        """
        ...


class AuthLookupPort(Protocol):
    """Port for authenticating users of the application."""

    async def validate_api_key(self, provided_key: str) -> TenantApiKey | None:
        """Validate if a key exists in the implemented adapter.

        Parameters
        ----------
        provided_key : str
            The API key value supplied by the caller.

        Returns
        -------
        TenantApiKey | None
            The matching tenant API key, or None if no match was found.
        """
        ...

    async def get_auth_keys(self, tenant_id: str | None = None) -> list[AuthKeyInfo]:
        """Get all API keys for a tenant, or all keys if tenant_id is None.

        Parameters
        ----------
        tenant_id : str | None
            The tenant to query, or None to get keys for all tenants.

        Returns
        -------
        list[AuthKeyMetadata]
            A list of AuthKeyMetadata objects
        """
        ...


class AuthManagementPort(Protocol):
    """Port for adding/ removing keys and tenants from the application."""

    async def add_tenant(
        self, tenant_name: str, allows_superusers: bool = False
    ) -> str:
        """Add a new tenant to the implemented adapter and return its unique identifier.

        Parameters
        ----------
        tenant_name : str
            The name of the tenant to create.
        allows_superusers : bool
            Whether this tenant allows creation of superuser keys (default False).

        Returns
        -------
        str
            The unique identifier of the created tenant.
        """
        ...

    async def delete_tenant(self, tenant_id: str) -> None:
        """Delete an existing tenant from the implemented adapter.

        Parameters
        ----------
        tenant_id : str
            The unique identifier of the tenant to delete.

        Raises
        ------
        TenantNotFoundError:
            If no tenant with this tenant_id exists
        """
        ...

    async def add_key(
        self,
        key_name: str,
        tenant_id: str,
        is_superuser: bool = False,
    ) -> KeyCreationResponse:
        """Generate and persist a new API key in the implemented adapter.

        Parameters
        ----------
        key_name : str
            A human-friendly name for the key.
        tenant_id : str
            The tenant this key belongs to.
        is_superuser : bool
            Whether this key should have superuser privileges (default False).

        Returns
        -------
        tuple[str, str]
            The created key identifier and plaintext API key as ``(key_id, api_key)``.
            The plaintext key is returned only once at creation time.

        Raises
        ------
        KeyAlreadyExistsError:
            If key with this key_id already exists
        TenantDoesNotAllowSuperUsersError:
            If the tenant does not allow superuser keys and is_superuser is True
        """
        ...

    async def delete_key(self, key_id: str) -> None:
        """Delete an existing API key from the implemented adapter.

        Parameters
        ----------
        key_id : str
            The unique identifier of the API key record to remove.
        """
        ...

    async def get_tenants(self) -> list[TenantInfo]:
        """Return metadata for all tenants in the implemented adapter.

        Returns
        -------
        list[TenantInfo]
            A list of TenantInfo objects with tenant metadata.
        """
        ...
