"""KoboToolbox adapter: write coding results back to a submission (ADR-028).

Uses the KPI bulk-edit endpoint, the only JSON endpoint that edits submission
data: ``PATCH {server}/api/v2/assets/{asset_uid}/data/bulk/``.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Mapping
from urllib.parse import urlsplit

import httpx

from qfa.domain.errors import KoboServerNotAllowedError, KoboWriteBackError
from qfa.domain.models import KoboSubmissionTarget
from qfa.domain.ports import KoboPort

WRITE_TIMEOUT_SECONDS = 15.0
"""Per attempt. Kobo saves one submission per bulk edit, so this is generous."""

RETRY_DELAY_SECONDS = 3.0

Resolver = Callable[[str, int], Awaitable[list[str]]]
"""Return every IP address that a host name resolves to."""


async def _resolve_host(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return [str(info[4][0]) for info in infos]


class KoboClient(KoboPort):
    """Write submission fields through the Kobo API, with one retry.

    A network error or a 5xx status is tried once more after
    ``retry_delay_seconds``. Any other non-200 status fails at once, because
    a wrong token or a missing permission does not fix itself. Redirects are
    not followed, so a Kobo server cannot send the request to another host.
    """

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = _resolve_host,
        retry_delay_seconds: float = RETRY_DELAY_SECONDS,
    ) -> None:
        self._transport = transport
        self._resolve = resolver
        self._retry_delay_seconds = retry_delay_seconds

    async def check_server_url(self, server_url: str) -> None:
        """Accept only a bare ``https`` origin whose host resolves to public addresses.

        Does not protect against DNS rebinding between this check and the
        request (ADR-028).
        """
        parts = urlsplit(server_url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or parts.path not in ("", "/")
        ):
            raise KoboServerNotAllowedError(
                "kobo_server_url must be an https origin such as "
                "https://eu.kobotoolbox.org"
            )
        try:
            addresses = await self._resolve(parts.hostname, parts.port or 443)
        except OSError as exc:
            raise KoboServerNotAllowedError(
                "kobo_server_url host could not be resolved"
            ) from exc
        if not addresses or not all(
            ipaddress.ip_address(address).is_global for address in addresses
        ):
            raise KoboServerNotAllowedError(
                "kobo_server_url host must resolve to public addresses only"
            )

    async def write_submission_fields(
        self,
        target: KoboSubmissionTarget,
        values: Mapping[str, str],
    ) -> None:
        """See :meth:`KoboPort.write_submission_fields`."""
        await self.check_server_url(target.server_url)
        url = (
            f"{target.server_url.rstrip('/')}"
            f"/api/v2/assets/{target.asset_uid}/data/bulk/"
        )
        body = {
            "payload": {
                "submission_ids": [target.submission_id],
                "data": dict(values),
            }
        }
        headers = {"Authorization": f"Token {target.api_token.get_secret_value()}"}

        error = KoboWriteBackError("Kobo write-back was not attempted")
        for attempt in (1, 2):
            if attempt == 2:
                await asyncio.sleep(self._retry_delay_seconds)
            try:
                async with httpx.AsyncClient(
                    transport=self._transport,
                    timeout=WRITE_TIMEOUT_SECONDS,
                    follow_redirects=False,
                ) as client:
                    response = await client.patch(url, json=body, headers=headers)
            except httpx.TransportError as exc:
                error = KoboWriteBackError(f"Kobo unreachable: {type(exc).__name__}")
                continue
            if response.status_code >= 500:
                error = KoboWriteBackError(f"Kobo returned HTTP {response.status_code}")
                continue
            if response.status_code != 200:
                raise KoboWriteBackError(
                    f"Kobo refused the edit: HTTP {response.status_code}"
                )
            _raise_on_failed_submission(response)
            return
        raise error


def _raise_on_failed_submission(response: httpx.Response) -> None:
    """Kobo answers 200 when at least one listed submission was saved."""
    try:
        failures = response.json().get("failures", 0)
    except (ValueError, AttributeError):
        return
    if failures:
        raise KoboWriteBackError("Kobo did not save the submission edit")
