"""FastAPI dependency functions for authentication and service injection."""

import logging
import re
from collections.abc import AsyncIterator
from typing import Annotated, Callable
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, Header, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from qfa.domain.errors import AuthenticationError, AuthorizationError
from qfa.domain.models import TenantApiKey
from qfa.domain.ports import RequestTracePort, UsageRepositoryPort
from qfa.domain.usage_models import CallContext, Operation
from qfa.services.analyze import AnalyzeService
from qfa.services.auth_orchestrator import AuthOrchestrator
from qfa.services.call_context import call_scope
from qfa.services.coding import CodingService
from qfa.services.kobo_coding import KoboCodingService
from qfa.services.sensitivity import SensitivityService
from qfa.services.summarize import SummarizeService


def get_sensitivity_service(request: Request) -> SensitivityService:
    """Return the sensitivity-detection service from app state.

    One provider per use-case service (ADR-017): the detect-sensitive
    handler depends on this service alone, not on the type that reaches
    every use case.

    Parameters
    ----------
    request : Request
        The incoming HTTP request.

    Returns
    -------
    SensitivityService
        The sensitivity-detection service instance.
    """
    return request.app.state.sensitivity_service


def get_kobo_coding_service(request: Request) -> KoboCodingService:
    """Return the Kobo coding service from app state (ADR-028)."""
    return request.app.state.kobo_coding_service


def get_coding_service(request: Request) -> CodingService:
    """Return the coding service from app state.

    One provider per use-case service, per ADR-017: the assign-codes route
    annotates against :class:`~qfa.services.coding.CodingService` alone, so
    its dependency surface is readable from the handler signature.

    Parameters
    ----------
    request : Request
        The incoming HTTP request.

    Returns
    -------
    CodingService
        The coding service instance.
    """
    return request.app.state.coding_service


def get_analyze_service(request: Request) -> AnalyzeService:
    """Return the analyze service from app state.

    One provider per use-case service (ADR-017): the analyze route
    depends on this rather than on a shared service, so its type
    signature names exactly the service it uses.

    Parameters
    ----------
    request : Request
        The incoming HTTP request.

    Returns
    -------
    AnalyzeService
        The analyze service instance.
    """
    return request.app.state.analyze_service


def get_summarize_service(request: Request) -> SummarizeService:
    """Return the summarisation service from app state.

    One provider per use-case service, so each route handler annotates
    against the single service it actually uses (ADR-017).

    Parameters
    ----------
    request : Request
        The incoming HTTP request.

    Returns
    -------
    SummarizeService
        The summarisation service instance.
    """
    return request.app.state.summarize_service


def get_auth_orchestrator(request: Request) -> AuthOrchestrator:
    """Return the auth orchestrator from app state.

    Parameters
    ----------
    request : Request
        The incoming HTTP request.

    Returns
    -------
    AuthOrchestrator
        The auth orchestrator service instance.
    """
    return request.app.state.auth_orchestrator


def get_usage_repo(request: Request) -> UsageRepositoryPort:
    """Return the usage repository from app state.

    Parameters
    ----------
    request : Request
        The incoming HTTP request.

    Returns
    -------
    UsageRepositoryPort
        The usage repository instance.
    """
    return request.app.state.usage_repo


async def authenticate_request(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Security(HTTPBearer(auto_error=False)),
) -> TenantApiKey:
    """Validate a Bearer token from the Authorization header.

    Parameters
    ----------
    request : Request
        The incoming HTTP request.
    credentials : HTTPAuthorizationCredentials
        The parsed Authorization header credentials.

    Returns
    -------
    TenantApiKey
        The authenticated tenant API key.

    Raises
    ------
    AuthenticationError
        If the credentials are missing or invalid.
    """
    error_message = (
        "A valid API key is required. Provide it as: Authorization: Bearer <key>"
    )
    if credentials is None:
        raise AuthenticationError(error_message)

    try:
        return await request.app.state.auth_orchestrator.validate_api_key(
            credentials.credentials
        )
    except AuthenticationError:
        raise AuthenticationError(error_message)


logger = logging.getLogger(__name__)

_EspoHeader = Annotated[
    str | None,
    Header(
        description=(
            "Optional EspoCRM reference for the Langfuse trace metadata. "
            "A value with the wrong format is dropped; the request still runs."
        ),
    ),
]

#: EspoCRM record and process IDs: the default 17-hex-character ID, or a UUID.
_ESPO_ID = re.compile(
    r"[0-9a-f]{17}|[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
    re.IGNORECASE,
)
_HOSTNAME = re.compile(
    r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
)
"""A fully qualified hostname: at least one dot, so a bare word never passes."""


def espo_trace_references(values: dict[str, str | None]) -> dict[str, str]:
    """Keep the EspoCRM references that are safe to send to Langfuse (#573).

    ``espo_instance`` must be a hostname, or a URL of which only the
    hostname is kept; every other key must be an EspoCRM ID. So free text
    (names, contact details) never reaches Langfuse. A missing
    value is skipped; a malformed one is dropped with a warning that names
    the key, never the value.
    """
    references: dict[str, str] = {}
    for key, value in values.items():
        if not value:
            continue
        value = value.strip()
        if key == "espo_instance":
            if "://" in value:
                value = urlsplit(value).hostname or ""
            value, pattern = value.lower(), _HOSTNAME
        else:
            pattern = _ESPO_ID
        if pattern.fullmatch(value):
            references[key] = value
        else:
            logger.warning("Dropped malformed %s trace reference", key)
    return references


def call_scope_for(
    operation: Operation,
) -> Callable[..., AsyncIterator[CallContext]]:
    """Build a FastAPI dependency that enters ``call_scope`` for ``operation``.

    The returned dependency reads the authenticated tenant from
    :func:`authenticate_request`, enters ``call_scope`` for the duration
    of the request, and yields the resulting ``CallContext``. It is the
    *driving adapter*'s contribution to the cross-adapter correlation
    bridge: the route declares which operation it represents, and the
    dependency arranges for ``current_call_context`` to be set before
    the route body (and the application service beneath it) runs.

    This is then used for anything that requires the call context, such at usage
    tracking in :class:`~TrackingLLMAdapter`. A body ``RequestValidationError``
    is also traced to Langfuse here, while the scope is still active.
    The optional ``X-Espo-*`` headers become the scope's ``trace_metadata``
    (see :func:`espo_trace_references`).

    Use inline at the route, e.g.
    ``Depends(call_scope_for(Operation.ANALYZE))``. FastAPI evaluates the
    default value once at module-load time (when the route function is
    defined), so there's no per-request cost to inlining.

    Parameters
    ----------
    operation : Operation
        The public use-case operation this dependency represents.

    Returns
    -------
    Callable[..., AsyncIterator[CallContext]]
        A FastAPI dependency suitable for ``Depends(...)``.
    """

    async def _scope(
        request: Request,
        x_espo_instance: _EspoHeader = None,
        x_espo_process_id: _EspoHeader = None,
        x_espo_feedback_id: _EspoHeader = None,
        x_espo_insight_id: _EspoHeader = None,
        x_espo_meeting_id: _EspoHeader = None,
        tenant: TenantApiKey = Depends(authenticate_request),
    ) -> AsyncIterator[CallContext]:
        async with call_scope(
            tenant_id=tenant.tenant_id,
            operation=operation,
            request_id=UUID(request.state.request_id),
            trace_metadata=espo_trace_references(
                {
                    "espo_instance": x_espo_instance,
                    "espo_process_id": x_espo_process_id,
                    "espo_feedback_id": x_espo_feedback_id,
                    "espo_insight_id": x_espo_insight_id,
                    "espo_meeting_id": x_espo_meeting_id,
                }
            ),
        ) as ctx:
            try:
                yield ctx
            except RequestValidationError as exc:
                _trace_validation_error(request, exc)
                raise

    return _scope


#: Most validation errors one 422 span lists; ``error_count`` has the total.
_MAX_TRACED_VALIDATION_ERRORS = 20


def _trace_validation_error(request: Request, exc: RequestValidationError) -> None:
    """Send the field paths and error types of a 422 to Langfuse.

    Only ``loc`` and ``type`` leave the service: ``input``, ``msg``, ``ctx``
    and ``exc.body`` can all carry feedback text. No-op when
    ``app.state.request_tracer`` is unset.
    """
    tracer: RequestTracePort | None = getattr(request.app.state, "request_tracer", None)
    if tracer is None:
        return
    errors = exc.errors()
    tracer.record_rejected_request(
        reason="validation_error",
        status_message="Request validation failed",
        metadata={
            "error_count": len(errors),
            "errors": [
                {
                    "field": ".".join(str(part) for part in err.get("loc", ()))
                    or "unknown",
                    "type": err.get("type", "unknown"),
                }
                for err in errors[:_MAX_TRACED_VALIDATION_ERRORS]
            ],
        },
    )


def require_superuser(
    tenant: TenantApiKey = Depends(authenticate_request),
) -> TenantApiKey:
    """FastAPI dependency that authenticates and checks superuser status.

    Parameters
    ----------
    tenant : TenantApiKey
        The authenticated tenant (injected by ``authenticate_request``).

    Returns
    -------
    TenantApiKey
        The authenticated superuser tenant.

    Raises
    ------
    AuthorizationError
        If the tenant is not a superuser.
    """
    if not tenant.is_superuser:
        raise AuthorizationError("Superuser access required")
    return tenant
