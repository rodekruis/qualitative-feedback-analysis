"""Langfuse spans for requests that fail without a failed LLM call.

A failed LLM call is already traced by the span of
``LiteLLMClient.complete``. These spans trace the rejections that happen
outside it, in the trace of the request (see ``qfa.services.call_context``).
"""

import json
import os
from collections.abc import Mapping, Sequence

from opentelemetry.trace import Span, Status, StatusCode, Tracer

import qfa
from qfa.domain.ports import RequestTracePort
from qfa.services.call_context import current_call_context, otel_context_for


def set_trace_attributes(
    span: Span, tags: Sequence[str], references: Mapping[str, str]
) -> None:
    """Set the trace tags and the trace metadata.

    The metadata holds the deployed version/commit plus ``references``,
    the request's ``CallContext.trace_metadata``.
    """
    span.set_attribute("langfuse.trace.tags", json.dumps(tags))
    span.set_attribute(
        "langfuse.trace.metadata",
        json.dumps(
            {
                "deployed_version": qfa.__version__,
                "deployed_commit": os.environ.get("GIT_SHA", "unknown"),
                **references,
            }
        ),
    )


def emit_error_event(
    tracer: Tracer,
    *,
    reason: str,
    status_message: str,
    metadata: Mapping[str, object],
) -> None:
    """Emit one ERROR event span named ``<operation>:<reason>``.

    Inside a ``call_scope`` the span joins the request's trace, with the
    same tenant and tags as an LLM-call span. Outside one, ``<operation>``
    is ``llm_call`` and the span has no tenant or tags.
    """
    ctx = current_call_context.get()
    operation = ctx.operation if ctx is not None else "llm_call"
    parent_context = otel_context_for(ctx.call_id) if ctx is not None else None
    with tracer.start_as_current_span(
        f"{operation}:{reason}", context=parent_context
    ) as span:
        span.set_attribute("langfuse.observation.type", "event")
        span.set_attribute("langfuse.observation.level", "ERROR")
        span.set_attribute("langfuse.observation.status_message", status_message)
        span.set_attribute("langfuse.observation.metadata", json.dumps(metadata))
        if ctx is not None:
            span.set_attribute("langfuse.user.id", ctx.tenant_id)
            set_trace_attributes(span, [ctx.operation], ctx.trace_metadata)
        span.set_status(Status(StatusCode.ERROR, status_message))


class LangfuseRequestTracer(RequestTracePort):
    """Sends rejected-request spans to Langfuse through ``tracer``.

    With the no-op tracer of :func:`qfa.api.composition.build_langfuse_tracer`
    (Langfuse unconfigured), every span is dropped.
    """

    def __init__(self, tracer: Tracer) -> None:
        self._tracer = tracer

    def record_rejected_request(
        self, *, reason: str, status_message: str, metadata: Mapping[str, object]
    ) -> None:
        """Emit one ERROR event span; see :func:`emit_error_event`."""
        emit_error_event(
            self._tracer,
            reason=reason,
            status_message=status_message,
            metadata=metadata,
        )
