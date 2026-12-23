"""Tests for ``POST /v1/kobo/assign-codes`` (ADR-028)."""

import pytest

from qfa.domain.errors import KoboJobQueueFullError

from .conftest import FAKE_API_KEY, FAKE_TENANT_ID, FakeKoboCodingService

PATH = "/v1/kobo/assign-codes"


def _headers(kobo_token: str | None = "kobo-token") -> dict[str, str]:
    headers = {"Authorization": f"Bearer {FAKE_API_KEY}"}
    if kobo_token is not None:
        headers["X-Kobo-Token"] = kobo_token
    return headers


def _submission(**answers) -> dict:
    return {
        "_id": 42,
        "_uuid": "edited-uuid",
        "_xform_id_string": "aBc123",
        "meta/rootUuid": "uuid:root",
        "__version__": "vVersion1",
        "meta/instanceID": "uuid:edited",
        "_submission_time": "2026-12-18T10:00:00",
        **answers,
    }


def _body(**overrides) -> dict:
    body = {
        "submission": _submission(content="The queue was three hours long."),
        "coding_levels": {
            "root_codes": [
                {
                    "id": "1",
                    "name": "Water",
                    "children": [
                        {
                            "id": "1.1",
                            "name": "Distribution",
                            "children": [{"id": "1.1.1", "name": "Waiting times"}],
                        }
                    ],
                }
            ]
        },
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_accepts_and_returns_202(client, fake_kobo_coding_service) -> None:
    """Kobo stops waiting after 30 s, so the route answers before coding."""
    resp = await client.post(PATH, json=_body(), headers=_headers())

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "accepted"
    assert body["submission_id"] == 42
    assert body["request_id"] == resp.headers["X-Request-ID"]
    assert len(fake_kobo_coding_service.accepted) == 1


@pytest.mark.asyncio
async def test_maps_submission_to_coding_request(
    client, fake_kobo_coding_service
) -> None:
    """Record id is the edit-stable rootUuid; the target uses ``_id`` and the form uid."""
    await client.post(
        PATH,
        json=_body(max_codes=3, confidence_threshold=0.5),
        headers=_headers(),
    )

    [accepted] = fake_kobo_coding_service.accepted
    assert accepted.feedback_record is not None
    assert accepted.feedback_record.id == "uuid:root"
    assert accepted.feedback_record.content == "The queue was three hours long."
    assert accepted.coding_levels is not None
    assert accepted.coding_levels.root_codes[0].children[0].children[0].id == "1.1.1"
    assert accepted.max_codes == 3
    assert accepted.confidence_threshold == 0.5
    assert accepted.tenant_id == FAKE_TENANT_ID
    assert accepted.form_version == "vVersion1"
    target = accepted.target
    assert target.asset_uid == "aBc123"
    assert target.submission_id == 42
    assert target.api_token.get_secret_value() == "kobo-token"
    assert (target.codes_field, target.explanation_field) == (
        "qfa_codes",
        "qfa_explanation",
    )


@pytest.mark.asyncio
async def test_content_field_and_target_fields_can_be_group_paths(
    client, fake_kobo_coding_service
) -> None:
    """Forms keep questions in groups; their keys are ``group/question`` paths."""
    body = _body(
        submission=_submission(**{"grp/feedback": "No soap at the clinic."}),
        content_field="grp/feedback",
        target_fields={"codes": "grp/codes", "explanation": "grp/why"},
    )
    await client.post(PATH, json=body, headers=_headers())

    [accepted] = fake_kobo_coding_service.accepted
    assert accepted.feedback_record is not None
    assert accepted.feedback_record.content == "No soap at the clinic."
    assert accepted.target.codes_field == "grp/codes"
    assert accepted.target.explanation_field == "grp/why"


@pytest.mark.asyncio
async def test_falls_back_to_uuid_without_root_uuid(
    client, fake_kobo_coding_service
) -> None:
    """Older submissions can lack ``meta/rootUuid``."""
    submission = _submission(content="text")
    del submission["meta/rootUuid"]
    await client.post(PATH, json=_body(submission=submission), headers=_headers())

    [accepted] = fake_kobo_coding_service.accepted
    assert accepted.feedback_record is not None
    assert accepted.feedback_record.id == "edited-uuid"


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", [{}, {"content": ""}])
async def test_missing_or_empty_text_is_accepted_without_coding(
    client, fake_kobo_coding_service, answers
) -> None:
    """An empty answer still gets the empty-text explanation written back (Q9)."""
    resp = await client.post(
        PATH, json=_body(submission=_submission(**answers)), headers=_headers()
    )

    assert resp.status_code == 202
    [accepted] = fake_kobo_coding_service.accepted
    assert accepted.feedback_record is None


@pytest.mark.asyncio
async def test_non_text_answer_is_422(client, fake_kobo_coding_service) -> None:
    """A select-multiple or number question cannot be coded as feedback text."""
    resp = await client.post(
        PATH, json=_body(submission=_submission(content=["a", "b"])), headers=_headers()
    )

    assert resp.status_code == 422
    assert fake_kobo_coding_service.accepted == []


@pytest.mark.asyncio
async def test_missing_kobo_token_is_422(client, fake_kobo_coding_service) -> None:
    """Without a token the result could never be written back."""
    resp = await client.post(PATH, json=_body(), headers=_headers(kobo_token=None))

    assert resp.status_code == 422
    assert fake_kobo_coding_service.accepted == []


@pytest.mark.asyncio
async def test_asset_uid_outside_pattern_is_422(client) -> None:
    """The form uid goes into the Kobo API path, so only letters and digits pass."""
    submission = _submission(content="text", _xform_id_string="../admin")
    resp = await client.post(
        PATH, json=_body(submission=submission), headers=_headers()
    )

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_missing_qfa_key_is_401(client) -> None:
    """The Kobo route uses the same API-key authentication as every other route."""
    resp = await client.post(PATH, json=_body(), headers={"X-Kobo-Token": "kobo-token"})

    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_full_queue_is_503(test_app, client) -> None:
    """A full Kobo job queue gives 503, which Kobo retries."""
    test_app.state.kobo_coding_service = FakeKoboCodingService(
        error=KoboJobQueueFullError("Too many Kobo jobs run or wait")
    )

    resp = await client.post(PATH, json=_body(), headers=_headers())

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "kobo_queue_full"


@pytest.mark.asyncio
async def test_level_target_fields_map_to_the_target(
    client, fake_kobo_coding_service
) -> None:
    """Select questions in a group receive the code ids; ``null`` skips a field."""
    resp = await client.post(
        PATH,
        json=_body(
            target_fields={
                "codes": None,
                "explanation": None,
                "coding_level_1": "grp/Feedback_Type",
                "coding_level_2": "grp/Feedback_Category",
                "coding_level_3": "grp/Feedback_Code",
            }
        ),
        headers=_headers(),
    )

    assert resp.status_code == 202
    [accepted] = fake_kobo_coding_service.accepted
    assert accepted.target.codes_field is None
    assert accepted.target.explanation_field is None
    assert accepted.target.level_fields == (
        "grp/Feedback_Type",
        "grp/Feedback_Category",
        "grp/Feedback_Code",
    )


@pytest.mark.asyncio
async def test_target_fields_without_any_field_is_422(client) -> None:
    """A request that writes nothing is refused before the 202."""
    resp = await client.post(
        PATH,
        json=_body(target_fields={"codes": None, "explanation": None}),
        headers=_headers(),
    )

    assert resp.status_code == 422


LEVELS = {
    "codes": None,
    "coding_level_1": "grp/Feedback_Type",
    "coding_level_2": "grp/Feedback_Category",
    "coding_level_3": "grp/Feedback_Code",
}


@pytest.mark.asyncio
async def test_without_coding_levels_the_framework_comes_from_the_form(
    client, fake_kobo_coding_service
) -> None:
    """Without ``coding_levels`` the service reads the framework from the form."""
    body = _body(target_fields=LEVELS)
    del body["coding_levels"]

    resp = await client.post(PATH, json=body, headers=_headers())

    assert resp.status_code == 202
    [accepted] = fake_kobo_coding_service.accepted
    assert accepted.coding_levels is None
    assert accepted.form_version == "vVersion1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target_fields",
    [
        {},
        {"coding_level_2": "grp/Feedback_Category"},
        {"coding_level_1": "grp/Feedback_Type", "coding_level_3": "grp/Feedback_Code"},
    ],
    ids=["no-levels", "no-level-1", "skips-level-2"],
)
async def test_without_coding_levels_the_level_fields_must_be_complete(
    client, target_fields
) -> None:
    """The framework is read from levels 1 to N, so a gap cannot be placed."""
    body = _body(target_fields=target_fields)
    del body["coding_levels"]

    resp = await client.post(PATH, json=body, headers=_headers())

    assert resp.status_code == 422
