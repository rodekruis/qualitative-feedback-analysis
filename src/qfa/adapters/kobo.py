"""KoboToolbox adapter: read a form and write coding results back (ADR-028).

Writes with the KPI bulk-edit endpoint, the only JSON endpoint that edits
submission data: ``PATCH {server}/api/v2/assets/{asset_uid}/data/bulk/``.
Reads a form version with ``GET {server}/api/v2/assets/{uid}/versions/{v}/``,
which needs ``view_asset``; ``change_submissions`` implies it.
"""

import asyncio
import re
from collections.abc import Mapping
from typing import Any

import httpx

from qfa.domain.errors import KoboFormError, KoboWriteBackError
from qfa.domain.models import (
    KoboForm,
    KoboFormChoice,
    KoboFormSelectQuestion,
    KoboSubmissionTarget,
)
from qfa.domain.ports import KoboPort

WRITE_TIMEOUT_SECONDS = 15.0
"""Per attempt, for reads and writes. One submission or one form, so generous."""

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
        response = await self._send(
            "PATCH",
            f"/api/v2/assets/{target.asset_uid}/data/bulk/",
            target,
            KoboWriteBackError,
            json={
                "payload": {
                    "submission_ids": [target.submission_id],
                    "data": dict(values),
                }
            },
        )
        if response.status_code != 200:
            raise KoboWriteBackError(
                f"Kobo refused the edit: HTTP {response.status_code}"
            )
        _raise_on_failed_submission(response)

    async def fetch_form(
        self, target: KoboSubmissionTarget, version: str | None
    ) -> KoboForm:
        """See :meth:`KoboPort.fetch_form`.

        Falls back to the deployed version when ``version`` is missing,
        malformed or unknown, for example an alias in an old submission.
        """
        asset = f"/api/v2/assets/{target.asset_uid}/"
        if version is not None and _VERSION_UID.fullmatch(version):
            response = await self._send(
                "GET", f"{asset}versions/{version}/", target, KoboFormError
            )
            if response.status_code == 200:
                return _parse_form(_json(response))
            if response.status_code != 404:
                raise KoboFormError(
                    f"Kobo refused the form: HTTP {response.status_code}"
                )
        response = await self._send("GET", asset, target, KoboFormError)
        if response.status_code != 200:
            raise KoboFormError(
                f"Kobo refused the form: HTTP {response.status_code}; a 404 also "
                "means that the token cannot view the form"
            )
        deployed = _json(response).get("deployed_version_id")
        if not isinstance(deployed, str) or not _VERSION_UID.fullmatch(deployed):
            raise KoboFormError("the Kobo form has no deployed version")
        response = await self._send(
            "GET", f"{asset}versions/{deployed}/", target, KoboFormError
        )
        if response.status_code != 200:
            raise KoboFormError(f"Kobo refused the form: HTTP {response.status_code}")
        return _parse_form(_json(response))

    async def _send(
        self,
        method: str,
        path: str,
        target: KoboSubmissionTarget,
        error_type: type[KoboWriteBackError] | type[KoboFormError],
        json: object = None,
    ) -> httpx.Response:
        """Send once, and once more after a network error or a 5xx status."""
        headers = {
            "Authorization": f"Token {target.api_token.get_secret_value()}",
            "Accept": "application/json",
        }
        error = error_type("Kobo was not called")
        for attempt in (1, 2):
            if attempt == 2:
                await asyncio.sleep(self._retry_delay_seconds)
            try:
                async with httpx.AsyncClient(
                    transport=self._transport,
                    timeout=WRITE_TIMEOUT_SECONDS,
                    follow_redirects=False,
                ) as client:
                    response = await client.request(
                        method, f"{self._server_url}{path}", json=json, headers=headers
                    )
            except httpx.TransportError as exc:
                error = error_type(f"Kobo unreachable: {type(exc).__name__}")
                continue
            if response.status_code >= 500:
                error = error_type(f"Kobo returned HTTP {response.status_code}")
                continue
            return response
        raise error


_VERSION_UID = re.compile(r"[A-Za-z0-9]{1,64}")
"""Kobo version uids are ``v`` plus letters and digits; anything else is not sent."""

_GROUP_START = {
    "begin_group",
    "begin_repeat",
    "begin_score",
    "begin group",
    "begin repeat",
}
_GROUP_END = {"end_group", "end_repeat", "end_score", "end group", "end repeat"}


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise KoboFormError("Kobo answered without JSON") from exc
    if not isinstance(body, dict):
        raise KoboFormError("Kobo answered with unexpected JSON")
    return body


def _parse_form(version: dict[str, Any]) -> KoboForm:
    """Read select questions and choices from a version's KPI ``content``.

    Uses ``$autoname`` and ``$autovalue`` first, because Kobo deploys those
    as the question and choice names. Rebuilds the group path when an old
    version has no ``$xpath``.
    """
    content = version.get("content")
    if not isinstance(content, dict):
        raise KoboFormError("the Kobo form version has no content")
    questions: list[KoboFormSelectQuestion] = []
    groups: list[str] = []
    for row in _rows(content.get("survey")):
        kind = str(row.get("type", ""))
        name = _text(row.get("$autoname")) or _text(row.get("name"))
        if kind in _GROUP_START:
            groups.append(name)
        elif kind in _GROUP_END:
            if groups:
                groups.pop()
        elif kind == "select_one" and name and _text(row.get("select_from_list_name")):
            questions.append(
                KoboFormSelectQuestion(
                    path=_text(row.get("$xpath")) or "/".join([*groups, name]),
                    name=name,
                    list_name=_text(row.get("select_from_list_name")),
                    choice_filter=_text(row.get("choice_filter")) or None,
                )
            )
    choices = [
        KoboFormChoice(
            list_name=_text(row.get("list_name")),
            name=name,
            label=_label(row.get("label")) or name,
            columns={
                key: _text(value)
                for key, value in row.items()
                if not key.startswith("$")
                and key not in ("list_name", "name", "label")
                and isinstance(value, str | int | float)
            },
        )
        for row in _rows(content.get("choices"))
        if (name := _text(row.get("$autovalue")) or _text(row.get("name")))
    ]
    return KoboForm(select_questions=tuple(questions), choices=tuple(choices))


def _rows(value: object) -> list[dict[str, Any]]:
    return (
        [row for row in value if isinstance(row, dict)]
        if isinstance(value, list)
        else []
    )


def _text(value: object) -> str:
    return str(value) if isinstance(value, str | int | float) else ""


def _label(value: object) -> str:
    """The first non-empty translation; Kobo stores labels as a list."""
    if isinstance(value, list):
        return next((_text(item) for item in value if _text(item)), "")
    return _text(value)


def _raise_on_failed_submission(response: httpx.Response) -> None:
    """Kobo answers 200 when at least one listed submission was saved."""
    try:
        failures = response.json().get("failures", 0)
    except (ValueError, AttributeError):
        return
    if failures:
        raise KoboWriteBackError("Kobo did not save the submission edit")
