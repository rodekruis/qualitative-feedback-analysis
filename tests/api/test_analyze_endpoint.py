"""Tests for POST /v1/analyze-bulk — mode field validation and new response fields.

These tests are focused on the spec-117 additions (mode,
uncertainty_explanation).  Pre-existing per-endpoint contract tests
(request_id, feedback_record_count, error handling) live in
test_routes.py::TestAnalyzeSuccess.
"""

import pytest

from qfa.domain.models import (
    AnalysisResultModel,
    CommunityMeetingRecordModel,
    FeedbackRecordModel,
)

from .conftest import FAKE_API_KEY, FakeService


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


class TestModeField:
    @pytest.mark.asyncio
    async def test_no_mode_field_defaults_to_single_pass_and_returns_200(self, client):
        """Omitting ``mode`` defaults to ``single_pass`` and the request succeeds.

        Backwards-compatibility guard: existing clients that do not send
        ``mode`` must not break after this change.
        """
        resp = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(),
            headers=_auth_header(),
        )
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_explicit_single_pass_mode_returns_200(self, client):
        """Explicitly sending ``"mode": "single_pass"`` is valid and returns 200.

        Confirms the only currently-supported mode is accepted without error.
        """
        resp = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(mode="single_pass"),
            headers=_auth_header(),
        )
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_hierarchical_mode_returns_200(self, client):
        """Sending ``"mode": "hierarchical"`` is valid and returns 200.

        Why: #124 adds hierarchical as a supported mode; the route must
        dispatch to ``analyze_hierarchical`` without a schema rejection.
        """
        resp = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(mode="hierarchical"),
            headers=_auth_header(),
        )
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_unsupported_mode_returns_422(self, client):
        """Sending an unsupported ``mode`` value must return 422.

        Pydantic's ``Literal["single_pass", "hierarchical"]`` enforcement is
        the gate; this confirms the schema is wired into FastAPI validation.
        Only values outside the allowlist are rejected.
        """
        resp = await client.post(
            "/v1/analyze-bulk",
            json=_valid_body(mode="batch"),
            headers=_auth_header(),
        )
        assert resp.status_code == 422


class TestResponseShape:
    @pytest.mark.asyncio
    async def test_single_pass_response_has_no_judge_fields(self, client):
        """The single_pass judge runs after the response (#520): no score fields."""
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
        ):
            assert name not in data
        assert data["uncertainty_explanation"] is None

    @pytest.mark.asyncio
    async def test_hierarchical_keeps_confidence_and_explanation(self, test_app):
        """The hierarchical leaf judges still run in the request."""
        import httpx

        test_app.state.analyze_service = FakeService(
            analyze_result=AnalysisResultModel(
                result="Some analysis.",
                confidence=0.8,
                uncertainty_explanation="leaf scores aggregated",
            )
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app),
            base_url="http://test",
        ) as c:
            resp = await c.post(
                "/v1/analyze-bulk",
                json=_valid_body(mode="hierarchical"),
                headers=_auth_header(),
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["confidence"] == pytest.approx(0.8)
        assert data["uncertainty_explanation"] == "leaf scores aggregated"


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
