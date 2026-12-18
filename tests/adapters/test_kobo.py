"""Tests for ``KoboClient``: the SSRF check and the write-back request (ADR-028)."""

import json

import httpx
import pytest
from pydantic import SecretStr

from qfa.adapters.kobo import KoboClient
from qfa.domain.errors import KoboServerNotAllowedError, KoboWriteBackError
from qfa.domain.models import KoboSubmissionTarget

SERVER = "https://eu.kobotoolbox.org"


def _resolver(addresses: list[str]):
    async def resolve(host: str, port: int) -> list[str]:
        return addresses

    return resolve


async def _unresolvable(host: str, port: int) -> list[str]:
    raise OSError("no such host")


def _target(server_url: str = SERVER) -> KoboSubmissionTarget:
    return KoboSubmissionTarget(
        server_url=server_url,
        asset_uid="aBc123",
        submission_id=42,
        api_token=SecretStr("kobo-token"),
        codes_field="qfa_codes",
        explanation_field="qfa_explanation",
    )


def _client(handler, addresses=("185.199.108.1",)) -> KoboClient:
    return KoboClient(
        transport=httpx.MockTransport(handler),
        resolver=_resolver(list(addresses)),
        retry_delay_seconds=0,
    )


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"count": 1, "successes": 1, "failures": 0})


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [SERVER, f"{SERVER}/", "https://kobo.example.org:8443"])
async def test_check_server_url_accepts_public_https_origin(url: str) -> None:
    """A bare https origin that resolves to public addresses is accepted."""
    await _client(_ok).check_server_url(url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://eu.kobotoolbox.org",
        "https://user:pw@eu.kobotoolbox.org",
        "https://eu.kobotoolbox.org/api",
        "https://eu.kobotoolbox.org/?x=1",
        "https://",
        "not a url",
    ],
)
async def test_check_server_url_rejects_non_origin_urls(url: str) -> None:
    """Only a bare https origin may carry the Kobo token."""
    with pytest.raises(KoboServerNotAllowedError):
        await _client(_ok).check_server_url(url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["169.254.169.254"],
        ["::1"],
        ["fd00::1"],
        ["185.199.108.1", "192.168.1.10"],
        [],
    ],
)
async def test_check_server_url_rejects_non_public_addresses(
    addresses: list[str],
) -> None:
    """Private, loopback and link-local targets are the SSRF targets (Q20)."""
    with pytest.raises(KoboServerNotAllowedError):
        await _client(_ok, addresses).check_server_url(SERVER)


@pytest.mark.asyncio
async def test_check_server_url_rejects_unresolvable_host() -> None:
    """A host without DNS answer is refused rather than retried later."""
    client = KoboClient(transport=httpx.MockTransport(_ok), resolver=_unresolvable)
    with pytest.raises(KoboServerNotAllowedError):
        await client.check_server_url(SERVER)


@pytest.mark.asyncio
async def test_write_sends_bulk_patch_with_token() -> None:
    """The edit uses the KPI bulk endpoint, the ``_id`` and ``Token`` auth."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(request)

    await _client(handler).write_submission_fields(
        _target(f"{SERVER}/"), {"qfa_codes": "Water", "qfa_explanation": "1. x"}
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


@pytest.mark.asyncio
async def test_write_rechecks_server_url() -> None:
    """The SSRF check runs again at write time, not only when the job starts."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _ok(request)

    with pytest.raises(KoboServerNotAllowedError):
        await _client(handler, ["10.0.0.1"]).write_submission_fields(
            _target(), {"a": "b"}
        )
    assert calls == 0
