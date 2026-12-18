"""KoboToolbox adapter: write coding results back to a submission (ADR-028).

Uses the KPI bulk-edit endpoint, the only JSON endpoint that edits submission
data: ``PATCH {server}/api/v2/assets/{asset_uid}/data/bulk/``.
"""

import asyncio
from collections.abc import Mapping

import httpx

from qfa.domain.errors import KoboWriteBackError
from qfa.domain.models import KoboSubmissionTarget
from qfa.domain.ports import KoboPort

WRITE_TIMEOUT_SECONDS = 15.0
"""Per attempt. Kobo saves one submission per bulk edit, so this is generous."""

RETRY_DELAY_SECONDS = 3.0


class KoboClient(KoboPort):
    """Write submission fields through the Kobo API, with one retry.

    Calls only ``server_url`` from the configuration (``KOBO_SERVER_URL``),
    never a URL from the request, so a caller cannot send the Kobo token or
    a request to another host (ADR-028). Redirects are not followed.

    A network error or a 5xx status is tried once more after
    ``retry_delay_seconds``. Any other non-200 status fails at once, because
    a wrong token or a missing permission does not fix itself.
    """

    def __init__(
        self,
        server_url: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_delay_seconds: float = RETRY_DELAY_SECONDS,
    ) -> None:
        self._server_url = server_url.rstrip("/")
        self._transport = transport
        self._retry_delay_seconds = retry_delay_seconds

    async def write_submission_fields(
        self,
        target: KoboSubmissionTarget,
        values: Mapping[str, str],
    ) -> None:
        """See :meth:`KoboPort.write_submission_fields`."""
        url = f"{self._server_url}/api/v2/assets/{target.asset_uid}/data/bulk/"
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
