"""Tests for ``KoboClient``: reading a form, writing back, and retries (ADR-028)."""

import json

import httpx
import pytest
from pydantic import SecretStr

from qfa.adapters.kobo import KoboClient
from qfa.domain.errors import KoboFormError, KoboWriteBackError
from qfa.domain.models import KoboSubmissionTarget

SERVER = "https://kobo.ifrc.org"


def _target() -> KoboSubmissionTarget:
    return KoboSubmissionTarget(
        asset_uid="aBc123",
        submission_id=42,
        api_token=SecretStr("kobo-token"),
        codes_field="qfa_codes",
        explanation_field="qfa_explanation",
    )


def _client(handler, server_url: str = SERVER) -> KoboClient:
    return KoboClient(
        server_url, transport=httpx.MockTransport(handler), retry_delay_seconds=0
    )


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"count": 1, "successes": 1, "failures": 0})


@pytest.mark.asyncio
async def test_write_sends_bulk_patch_with_token() -> None:
    """The edit uses the KPI bulk endpoint, the ``_id`` and ``Token`` auth."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(request)

    await _client(handler, f"{SERVER}/").write_submission_fields(
        _target(), {"qfa_codes": "Water", "qfa_explanation": "1. x"}
    )

    [request] = seen
    assert request.method == "PATCH"
    assert str(request.url) == f"{SERVER}/api/v2/assets/aBc123/data/bulk/"
    assert request.headers["Authorization"] == "Token kobo-token"
    assert json.loads(request.content) == {
        "payload": {
            "submission_ids": [42],
            "data": {"qfa_codes": "Water", "qfa_explanation": "1. x"},
        }
    }


@pytest.mark.asyncio
async def test_write_retries_once_after_5xx() -> None:
    """A short Kobo outage is covered by one retry (Q19)."""
    statuses = iter([503, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        status = next(statuses)
        return httpx.Response(status, json={"failures": 0})

    await _client(handler).write_submission_fields(_target(), {"a": "b"})


@pytest.mark.asyncio
async def test_write_retries_once_after_network_error() -> None:
    """A dropped connection is retried like a 5xx."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("reset", request=request)
        return _ok(request)

    await _client(handler).write_submission_fields(_target(), {"a": "b"})
    assert calls == 2


@pytest.mark.asyncio
async def test_write_fails_after_second_5xx() -> None:
    """There is exactly one retry, then the error is raised."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(502)

    with pytest.raises(KoboWriteBackError, match="HTTP 502"):
        await _client(handler).write_submission_fields(_target(), {"a": "b"})
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 401, 403, 404])
async def test_write_does_not_retry_or_follow_non_5xx(status: int) -> None:
    """A wrong token or a redirect does not fix itself, and redirects are not followed."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, headers={"Location": "https://10.0.0.1/"})

    with pytest.raises(KoboWriteBackError, match=f"HTTP {status}"):
        await _client(handler).write_submission_fields(_target(), {"a": "b"})
    assert calls == 1


@pytest.mark.asyncio
async def test_write_fails_when_kobo_reports_a_failed_submission() -> None:
    """Kobo can answer 200 and still list the submission under ``failures``."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"count": 1, "successes": 0, "failures": 1})

    with pytest.raises(KoboWriteBackError):
        await _client(handler).write_submission_fields(_target(), {"a": "b"})


VERSION = "vAbC123"
ASSET = f"{SERVER}/api/v2/assets/aBc123/"
CONTENT = {
    "survey": [
        {"type": "text", "name": "Feedback_Message", "$xpath": "Feedback_Message"},
        {"type": "begin_group", "name": "grp", "$xpath": "grp"},
        {
            "type": "select_one",
            "$autoname": "Feedback_Type",
            "select_from_list_name": "type",
            "$xpath": "grp/Feedback_Type",
        },
        {
            "type": "select_one",
            "name": "Feedback_Category",
            "select_from_list_name": "category",
            "choice_filter": "level1=${Feedback_Type}",
        },
        {"type": "end_group"},
    ],
    "choices": [
        {"list_name": "type", "name": "report", "label": ["Report", "Rapport"]},
        {
            "list_name": "category",
            "$autovalue": "barriers_to_access",
            "label": ["Barriers to access"],
            "level1": "report",
            "$kuid": "x1",
        },
    ],
}


def _routes(table: dict[str, httpx.Response]):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return table.get(str(request.url), httpx.Response(404))

    return handler, seen


@pytest.mark.asyncio
async def test_fetch_form_reads_the_submission_version() -> None:
    """Questions, group paths, filters and choice columns come from ``content``."""
    handler, seen = _routes(
        {f"{ASSET}versions/{VERSION}/": httpx.Response(200, json={"content": CONTENT})}
    )

    form = await _client(handler).fetch_form(_target(), VERSION)

    assert seen == [f"{ASSET}versions/{VERSION}/"]
    assert [
        (q.path, q.name, q.list_name, q.choice_filter) for q in form.select_questions
    ] == [
        ("grp/Feedback_Type", "Feedback_Type", "type", None),
        (
            "grp/Feedback_Category",
            "Feedback_Category",
            "category",
            "level1=${Feedback_Type}",
        ),
    ]
    assert [(c.list_name, c.name, c.label, c.columns) for c in form.choices] == [
        ("type", "report", "Report", {}),
        ("category", "barriers_to_access", "Barriers to access", {"level1": "report"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, "vOld", "../../other"])
async def test_fetch_form_falls_back_to_the_deployed_version(version) -> None:
    """A missing, unknown (404) or malformed version reads the deployed form."""
    handler, seen = _routes(
        {
            ASSET: httpx.Response(200, json={"deployed_version_id": "vDeployed"}),
            f"{ASSET}versions/vDeployed/": httpx.Response(
                200, json={"content": CONTENT}
            ),
        }
    )

    form = await _client(handler).fetch_form(_target(), version)

    assert len(form.select_questions) == 2
    assert seen[-2:] == [ASSET, f"{ASSET}versions/vDeployed/"]
    assert not any("other" in url for url in seen)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("table", "message"),
    [
        ({f"{ASSET}versions/{VERSION}/": httpx.Response(403)}, "HTTP 403"),
        ({}, "HTTP 404"),
        (
            {ASSET: httpx.Response(200, json={"deployed_version_id": None})},
            "no deployed",
        ),
        (
            {f"{ASSET}versions/{VERSION}/": httpx.Response(200, text="<html>")},
            "without JSON",
        ),
    ],
    ids=["refused", "not-found", "never-deployed", "not-json"],
)
async def test_fetch_form_errors(table, message) -> None:
    handler, _seen = _routes(table)

    with pytest.raises(KoboFormError, match=message):
        await _client(handler).fetch_form(_target(), VERSION)


@pytest.mark.asyncio
async def test_fetch_form_retries_once_after_5xx() -> None:
    statuses = iter([503, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(statuses), json={"content": CONTENT})

    form = await _client(handler).fetch_form(_target(), VERSION)

    assert len(form.choices) == 2
