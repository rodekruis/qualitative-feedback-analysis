"""Tests for the Langfuse span of a 422 response on an LLM route."""

import json
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import StatusCode

from qfa.adapters.langfuse_events import LangfuseRequestTracer
from qfa.domain.usage_models import Operation

from .conftest import FAKE_API_KEY, FAKE_TENANT_ID

SENTINEL = "LEAK-CANARY-422"
AUTH = {"Authorization": f"Bearer {FAKE_API_KEY}"}


@pytest.fixture
def exporter(test_app):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    test_app.state.request_tracer = LangfuseRequestTracer(provider.get_tracer("test"))
    return exporter


@pytest_asyncio.fixture
async def traced_client(test_app, exporter):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://test"
    ) as c:
        yield c


def _invalid_body():
    """A body with a missing record ``content`` and a bad ``mode`` holding the sentinel."""
    return {"feedback_records": [{"id": "r1"}], "prompt": "x", "mode": SENTINEL}


@pytest.mark.asyncio
async def test_422_emits_one_span_in_the_request_trace(traced_client, exporter):
    resp = await traced_client.post(
        "/v1/analyze-bulk", json=_invalid_body(), headers=AUTH
    )

    assert resp.status_code == 422
    [span] = exporter.get_finished_spans()
    assert span.name == "analyze:validation_error"
    assert span.context.trace_id == UUID(resp.headers["X-Request-ID"]).int
    assert span.status.status_code == StatusCode.ERROR
    attrs = span.attributes or {}
    assert attrs["langfuse.observation.type"] == "event"
    assert attrs["langfuse.observation.level"] == "ERROR"
    assert attrs["langfuse.observation.status_message"] == "Request validation failed"
    assert attrs["langfuse.user.id"] == FAKE_TENANT_ID
    assert json.loads(attrs["langfuse.trace.tags"]) == [Operation.ANALYZE]
    metadata = json.loads(attrs["langfuse.observation.metadata"])
    assert metadata["error_count"] == 2
    assert {
        "field": "body.feedback_records.0.feedback.content",
        "type": "missing",
    } in metadata["errors"]
    assert {"field": "body.mode", "type": "literal_error"} in metadata["errors"]


@pytest.mark.asyncio
async def test_422_span_carries_no_input_value(traced_client, exporter):
    await traced_client.post("/v1/analyze-bulk", json=_invalid_body(), headers=AUTH)

    [span] = exporter.get_finished_spans()
    for value in (span.attributes or {}).values():
        assert SENTINEL not in str(value)


@pytest.mark.asyncio
async def test_invalid_json_emits_no_span(traced_client, exporter):
    """FastAPI parses JSON before any dependency, so no tenant or scope exists."""
    resp = await traced_client.post(
        "/v1/analyze-bulk",
        content=b'{"prompt": ' + SENTINEL.encode(),
        headers={**AUTH, "Content-Type": "application/json"},
    )

    assert resp.status_code == 422
    assert exporter.get_finished_spans() == ()


@pytest.mark.asyncio
async def test_error_list_is_capped(traced_client, exporter):
    body = {"feedback_records": [{"id": f"r{i}"} for i in range(30)], "prompt": "x"}

    await traced_client.post("/v1/analyze-bulk", json=body, headers=AUTH)

    [span] = exporter.get_finished_spans()
    metadata = json.loads(span.attributes["langfuse.observation.metadata"])
    assert metadata["error_count"] == 30
    assert len(metadata["errors"]) == 20


@pytest.mark.asyncio
async def test_valid_and_unauthenticated_requests_emit_no_span(traced_client, exporter):
    valid = {"feedback_records": [{"id": "r1", "content": "ok"}], "prompt": "x"}
    assert (
        await traced_client.post("/v1/analyze-bulk", json=valid, headers=AUTH)
    ).status_code == 200
    assert (
        await traced_client.post("/v1/analyze-bulk", json=_invalid_body())
    ).status_code == 401

    assert exporter.get_finished_spans() == ()


@pytest.mark.asyncio
async def test_422_without_a_request_tracer_still_returns_422(client):
    resp = await client.post("/v1/analyze-bulk", json=_invalid_body(), headers=AUTH)

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_422_span_carries_the_espo_references(traced_client, exporter):
    """The X-Espo-* headers reach the trace metadata; a malformed one is dropped."""
    headers = {
        **AUTH,
        "X-Espo-Instance": "CRM.Example.org",
        "X-Espo-Process-Id": "69e1fd8d40608eaa5",
        "X-Espo-Insight-Id": "68f111c7226a2c5e3",
        "X-Espo-Feedback-Id": SENTINEL,
    }

    resp = await traced_client.post(
        "/v1/analyze-bulk", json=_invalid_body(), headers=headers
    )

    assert resp.status_code == 422
    [span] = exporter.get_finished_spans()
    metadata = json.loads(span.attributes["langfuse.trace.metadata"])
    assert metadata["espo_instance"] == "crm.example.org"
    assert metadata["espo_process_id"] == "69e1fd8d40608eaa5"
    assert metadata["espo_insight_id"] == "68f111c7226a2c5e3"
    assert "espo_feedback_id" not in metadata
    assert "espo_meeting_id" not in metadata
