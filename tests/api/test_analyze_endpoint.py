"""Tests for the request and response contract of POST /v1/analyze-bulk.

The per-endpoint basics (request_id, feedback_record_count, error handling)
live in test_routes.py::TestAnalyzeSuccess.
"""

import pytest

from qfa.domain.models import (
    CommunityMeetingRecordModel,
    FeedbackRecordModel,
)

from .conftest import FAKE_API_KEY


def _auth_header(key=FAKE_API_KEY):
    return {"Authorization": f"Bearer {key}"}


def _valid_body(**overrides):
    """Return a minimal valid /v1/analyze-bulk request body."""
    body = {
        "feedback_records": [{"id": "r1", "content": "Water access was limited."}],
        "prompt": "What are the main themes?",
    }
    body.update(overrides)
    return body


class TestRemovedHierarchicalMode:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["single_pass", "hierarchical"])
    async def test_mode_from_an_old_client_is_ignored(self, client, mode):
        """A client that still sends ``mode`` gets the normal analysis, not a 422."""
        resp = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(mode=mode),
            headers=_auth_header(),
        )
        assert resp.status_code == 200


class TestResponseShape:
    @pytest.mark.asyncio
    async def test_response_has_no_judge_fields(self, client):
        """The judge runs after the response (#520): no score fields."""
        resp = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(),
            headers=_auth_header(),
        )
        assert resp.status_code == 200
        data = resp.json()
        for name in (
            "quality_score",
            "quality_text",
            "faithfulness",
            "coverage",
            "clarity",
            "confidence",
            "uncertainty_explanation",
        ):
            assert name not in data


class TestMixedRecordInputs:
    @pytest.mark.asyncio
    async def test_legacy_feedback_ignores_unknown_record_fields(
        self, client, fake_service
    ):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[
                    {
                        "id": "feedback-1",
                        "content": "Water access improved.",
                        "source": "legacy-client-field",
                    }
                ]
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 200
        record = fake_service.last_analyze_request.feedback_records[0]
        assert isinstance(record, FeedbackRecordModel)
        assert not hasattr(record, "source")

    @pytest.mark.asyncio
    async def test_meeting_without_record_type_has_clear_validation_error(self, client):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[{"id": "meeting-1", "meetingNotes": "Notes."}]
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 422
        fields = response.json()["error"]["fields"]
        assert len(fields) == 1
        assert fields[0]["field"].endswith("feedback_records.0.feedback.content")
        assert fields[0]["issue"] == "Field required"

    @pytest.mark.asyncio
    async def test_unknown_record_type_has_clear_validation_error(self, client):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[
                    {
                        "record_type": "unknown",
                        "id": "record-1",
                        "content": "Text.",
                    }
                ]
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 422
        fields = response.json()["error"]["fields"]
        assert len(fields) == 1
        assert fields[0]["field"].endswith("feedback_records.0")
        assert "expected tags" in fields[0]["issue"]

    @pytest.mark.asyncio
    async def test_meeting_only_batch_is_forwarded_as_domain_meeting_record(
        self, client, fake_service
    ):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[
                    {
                        "record_type": "community_meeting",
                        "id": "meeting-1",
                        "meetingNotes": "<p>Participants requested safer water points.</p>",
                    }
                ]
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 200
        assert response.json()["feedback_record_count"] == 1
        record = fake_service.last_analyze_request.feedback_records[0]
        assert isinstance(record, CommunityMeetingRecordModel)
        assert record.meetingNotes == "Participants requested safer water points."

    @pytest.mark.asyncio
    async def test_explicit_mixed_batch_preserves_order_and_types(
        self, client, fake_service
    ):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[
                    {
                        "record_type": "feedback",
                        "id": "feedback-1",
                        "content": "Water access improved.",
                    },
                    {
                        "record_type": "community_meeting",
                        "id": "meeting-1",
                        "meetingNotes": "Participants requested safer water points.",
                    },
                ]
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 200
        assert response.json()["feedback_record_count"] == 2
        records = fake_service.last_analyze_request.feedback_records
        assert isinstance(records[0], FeedbackRecordModel)
        assert isinstance(records[1], CommunityMeetingRecordModel)

    @pytest.mark.asyncio
    async def test_separate_record_base_urls_are_forwarded(self, client, fake_service):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[
                    {
                        "record_type": "feedback",
                        "id": "feedback-1",
                        "content": "Feedback.",
                    },
                    {
                        "record_type": "community_meeting",
                        "id": "meeting-1",
                        "meetingNotes": "Meeting notes.",
                    },
                ],
                espo_feedback_base_url="https://example/#CFeedbackData/view",
                espo_meeting_base_url="https://example/#CCommunityMeetingData/view",
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 200
        assert (
            fake_service.last_analyze_request.espo_feedback_base_url
            == "https://example/#CFeedbackData/view"
        )
        assert (
            fake_service.last_analyze_request.espo_meeting_base_url
            == "https://example/#CCommunityMeetingData/view"
        )

    @pytest.mark.asyncio
    async def test_legacy_feedback_cannot_be_mixed_with_meeting_record(self, client):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[
                    {"id": "feedback-1", "content": "Water access improved."},
                    {
                        "record_type": "community_meeting",
                        "id": "meeting-1",
                        "meetingNotes": "Meeting notes.",
                    },
                ]
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_duplicate_ids_are_rejected_across_record_types(self, client):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[
                    {
                        "record_type": "feedback",
                        "id": "same-id",
                        "content": "Feedback.",
                    },
                    {
                        "record_type": "community_meeting",
                        "id": "same-id",
                        "meetingNotes": "Meeting notes.",
                    },
                ]
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_repeated_empty_ids_are_accepted(self, client, fake_service):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[
                    {"id": "", "content": "First feedback."},
                    {"id": "", "content": "Second feedback."},
                ]
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 200
        assert response.json()["feedback_record_count"] == 2
        assert len(fake_service.last_analyze_request.feedback_records) == 2

    @pytest.mark.asyncio
    async def test_blank_meeting_notes_are_dropped(self, client, fake_service):
        response = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(
                feedback_records=[
                    {
                        "record_type": "feedback",
                        "id": "feedback-1",
                        "content": "Water access improved.",
                    },
                    {
                        "record_type": "community_meeting",
                        "id": "meeting-1",
                        "meetingNotes": "<p></p>",
                    },
                ]
            ),
            headers=_auth_header(),
        )

        assert response.status_code == 200
        assert response.json()["feedback_record_count"] == 1
        assert len(fake_service.last_analyze_request.feedback_records) == 1


class TestOutputLanguage:
    @pytest.mark.asyncio
    async def test_output_language_forwarded_to_analyze_service(
        self, client, fake_service
    ):
        """``output_language`` in the body reaches the domain ``AnalysisRequestModel``.

        Why: #154 — the analyse-bulk route previously accepted ``output_language``
        but never forwarded it, so the field was silently inert.
        """
        resp = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(output_language="Dutch"),
            headers=_auth_header(),
        )
        assert resp.status_code == 200
        assert fake_service.last_analyze_request.output_language == "Dutch"

    @pytest.mark.asyncio
    async def test_output_language_defaults_to_none_when_omitted(
        self, client, fake_service
    ):
        """Omitting ``output_language`` forwards ``None`` to the domain request.

        Why: confirms the passthrough does not invent a default and stays
        backwards-compatible with clients that never send the field.
        """
        resp = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(),
            headers=_auth_header(),
        )
        assert resp.status_code == 200
        assert fake_service.last_analyze_request.output_language is None
