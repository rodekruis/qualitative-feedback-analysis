"""Domain models for the feedback analysis backend.

All models are immutable (frozen) Pydantic models per ADR-001.
"""

import hashlib
import secrets
from typing import Any, Generic, Literal, NamedTuple, TypeVar, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    model_validator,
)

from qfa.domain.clustering_models import CodingTrendTable, TrendPeriod
from qfa.domain.sensitivity_types import SensitivityType


class FeedbackRecordMetadataModel(BaseModel):
    """Metadata associated with a feedback record.

    Named fields (`created`, `coding_level_1`, `coding_level_2`,
    `coding_level_3`) match the EspoCRM pipeline convention (see
    `scripts/espo_crm/`). Only these fields are accepted; any other key is
    rejected rather than silently dropped, matching the API-level
    `ApiFeedbackRecordMetadata` (`qfa.api.schemas`), which enforces the same
    restriction at the HTTP boundary. Test/benchmark fixtures that carry
    richer metadata (e.g. `fixtures/analyze_corpus.yaml`'s `theme`,
    `language`, `codes`) must project down to these four fields before
    constructing a `FeedbackRecordModel`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    created: str = Field(
        default="",
        description="ISO 8601 timestamp string for the feedback record.",
    )

    coding_level_1: str | None = Field(
        default=None,
        description="Code level 1 label assigned to the feedback record.",
    )

    coding_level_2: str | None = Field(
        default=None,
        description="Code level 2 label assigned to the feedback record.",
    )

    coding_level_3: str | None = Field(
        default=None,
        description="Code level 3 label assigned to the feedback record.",
    )


class FeedbackRecordModel(BaseModel):
    """A single feedback record submitted for analysis."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(description="Unique identifier for the feedback record.")
    content: str = Field(
        min_length=1,
        max_length=100_000,
        description="Feedback text content.",
    )
    metadata: FeedbackRecordMetadataModel = Field(
        default_factory=FeedbackRecordMetadataModel,
        description="Metadata key-value pairs associated with the feedback record.",
    )
    url_id: str = Field(
        default="",
        description=(
            "EspoCRM URL path segment for this record, used to build a "
            "hyperlink back to it — see AnalysisRequestModel/"
            "SummaryRequestModel.espo_feedback_base_url. Empty when the "
            "caller doesn't need hyperlinking for this request."
        ),
    )


class CommunityMeetingRecordMetadataModel(BaseModel):
    """Metadata associated with a community meeting record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    created: str = Field(
        default="",
        description="ISO 8601 timestamp string for the community meeting record when documented in the database.",
    )
    dateOfMeeting: str | None = Field(
        default=None,
        description="ISO 8601 timestamp string for the community meeting record when the meeting actually took place.",
    )
    methodOfCollection: str | None = Field(
        default=None,
        description="Method by which the community meeting record was collected.",
    )
    format: str | None = Field(
        default=None,
        description="Format in which the community meeting record was collected.",
    )
    project: str | None = Field(
        default=None,
        description="Project associated with the community meeting record.",
    )
    location: str | None = Field(
        default=None,
        description="Location where the community meeting took place.",
    )
    ageGroup: str | None = Field(
        default=None,
        description="Age group of the participants in the community meeting.",
    )
    gender: str | None = Field(
        default=None,
        description="Gender majority of the participants in the community meeting.",
    )
    groupSize: str | None = Field(
        default=None,
        description="Size of the group participating in the community meeting.",
    )


class CommunityMeetingRecordModel(BaseModel):
    """A single community meeting record submitted for analysis."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(description="Unique identifier for the community meeting record.")
    meetingNotes: str = Field(
        min_length=1,
        max_length=100_000,
        description="Community meeting text content.",
    )
    metadata: CommunityMeetingRecordMetadataModel = Field(
        default_factory=CommunityMeetingRecordMetadataModel,
        description="Metadata key-value pairs associated with the community meeting record.",
    )
    url_id: str = Field(
        default="",
        description=(
            "EspoCRM URL path segment for this record, used to build a "
            "hyperlink back to it — see AnalysisRequestModel/"
            "SummaryRequestModel.espo_feedback_base_url. Empty when the "
            "caller doesn't need hyperlinking for this request."
        ),
    )


AnalysisRecord = FeedbackRecordModel | CommunityMeetingRecordModel


def record_text(record: AnalysisRecord) -> str:
    """Return the analyzable text from either supported record type."""
    if isinstance(record, FeedbackRecordModel):
        return record.content
    return record.meetingNotes


def record_date(record: AnalysisRecord) -> str:
    """Return the date used to place a record in chronological order."""
    if isinstance(record, CommunityMeetingRecordModel):
        return record.metadata.dateOfMeeting or record.metadata.created
    return record.metadata.created


def with_record_text(record: AnalysisRecord, text: str) -> AnalysisRecord:
    """Return a copy of ``record`` with its analyzable text replaced."""
    if isinstance(record, FeedbackRecordModel):
        return record.model_copy(update={"content": text})
    return record.model_copy(update={"meetingNotes": text})


class CodingNode(BaseModel):
    """A node in a hierarchical coding framework."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(
        description="Stable identifier for this node from the source system."
    )
    name: str = Field(
        description=(
            "Label for this node, including any description. Sent to the model "
            "unchanged; must not contain personal data."
        )
    )
    children: list["CodingNode"] = Field(
        default_factory=list,
        description="Child nodes. Empty for leaf-level codes.",
    )


class CodingFramework(BaseModel):
    """A tree of coding nodes defining the full hierarchical coding framework."""

    model_config = ConfigDict(frozen=True)

    root_codes: list[CodingNode] = Field(
        min_length=1,
        description="Top-level nodes of the coding hierarchy.",
    )


class AnalysisRequestModel(BaseModel):
    """A request to analyze one or more feedback records."""

    model_config = ConfigDict(frozen=True)

    feedback_records: tuple[AnalysisRecord, ...] = Field(
        min_length=1,
        description="Non-empty tuple of feedback and/or community meeting records to analyze.",
    )
    output_language: str | None = Field(
        default=None,
        description="Optional target language for all summaries.",
    )
    prompt: str = Field(
        min_length=1,
        max_length=4000,
        description="Analysis instruction for the model.",
    )
    output_language: str | None = Field(
        default=None,
        description="Optional target language for the analysis output.",
    )
    tenant_id: str = Field(description="Tenant identifier injected by the auth layer.")
    mode: Literal["single_pass", "hierarchical"] = Field(
        default="single_pass",
        description=(
            "Analysis mode. ``single_pass`` (default) runs one LLM call under"
            " the token cap. ``hierarchical`` runs embed → cluster → map →"
            " reduce over corpora larger than the single-call cap (#124)."
        ),
    )
    period: TrendPeriod | None = Field(
        default=None,
        description=(
            "Granularity for the deterministic coding-trend table"
            " (``day`` / ``week`` / ``month``). ``None`` falls back to"
            " the server-side default in ``AnalyzeSettings``"
            " (currently ``week``)."
        ),
    )
    espo_feedback_base_url: str | None = Field(
        default=None,
        description=(
            "Base URL for the EspoCRM feedback record detail view. When"
            " set, mentions of a feedback record's `id` in the analysis"
            " output are rewritten as a markdown hyperlink"
            " `[id](espo_feedback_base_url/url_id)`, using that record's"
            " `url_id`. Records with no `url_id` are left as plain text."
        ),
    )
    espo_meeting_base_url: str | None = Field(
        default=None,
        description=(
            "Base URL for community meeting detail links in the analysis output."
            " Used only for community meeting records; feedback records use"
            " ``espo_feedback_base_url``."
        ),
    )


class _QualityScoreWeights(NamedTuple):
    faithfulness: float
    coverage: float
    clarity: float


QUALITY_SCORE_WEIGHTS = _QualityScoreWeights(
    faithfulness=0.6,
    coverage=0.3,
    clarity=0.1,
)
"""Single authoritative copy of the judge scoring weights.

Formula: ``quality_score = 0.6 * faithfulness + 0.3 * coverage + 0.1 * clarity``.
Used by :class:`JudgeComponents` and must not be duplicated elsewhere in ``src/``.
"""


class JudgeComponents(BaseModel):
    """Quality-score components from one judge call.

    A value object — the three floats are all-or-nothing: use
    ``JudgeComponents | None`` instead of three ``float | None`` fields
    so the impossible partial states cannot be constructed.
    """

    model_config = ConfigDict(frozen=True)

    faithfulness: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "How well the analysis is supported by the source records "
            "(1.0 = fully supported, 0.0 = major inaccuracies)."
        ),
    )
    coverage: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "How thoroughly the analysis answers the analyst question "
            "(1.0 = all key themes captured, 0.0 = misses the question)."
        ),
    )
    clarity: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "How clear and well-structured the analysis is "
            "(1.0 = clear, 0.0 = confusing or poorly written)."
        ),
    )

    @property
    def quality_score(self) -> float:
        """Weighted composite: ``0.6*faithfulness + 0.3*coverage + 0.1*clarity``, rounded to 2 dp."""
        return round(
            QUALITY_SCORE_WEIGHTS.faithfulness * self.faithfulness
            + QUALITY_SCORE_WEIGHTS.coverage * self.coverage
            + QUALITY_SCORE_WEIGHTS.clarity * self.clarity,
            2,
        )


class AnalysisResultModel(BaseModel):
    """The result of a feedback analysis."""

    model_config = ConfigDict(frozen=True)

    result: str = Field(description="Analysis output text.")
    uncertainty_explanation: str | None = Field(
        default=None,
        description=(
            "Explanation built from the leaf-judge scores for the hierarchical"
            " path; ``None`` for single_pass, whose judge runs after the"
            " response (#520)."
        ),
    )
    confidence: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Coverage-weighted mean of per-chunk judge faithfulness for the"
            " hierarchical path; ``None`` for single_pass."
        ),
    )
    coding_trends: CodingTrendTable | None = Field(
        default=None,
        description=(
            "Deterministic code-by-period table; ``None`` for single_pass or when"
            " metadata is absent."
        ),
    )


class SummaryRequestModel(BaseModel):
    """A request to summarize multiple feedback and/or community meeting records (bulk path)."""

    model_config = ConfigDict(frozen=True)

    feedback_records: tuple[AnalysisRecord, ...] = Field(
        min_length=1,
        description="Non-empty tuple of feedback and/or community meeting records to summarize.",
    )
    output_language: str | None = Field(
        default=None,
        description="Optional target language for all summaries.",
    )
    prompt: str | None = Field(
        default=None,
        max_length=4000,
        description="Optional extra instruction appended to the default summarize prompt.",
    )
    tenant_id: str = Field(description="Tenant identifier injected by the auth layer.")
    espo_feedback_base_url: str | None = Field(
        default=None,
        description=(
            "Base URL for the EspoCRM feedback record detail view. When"
            " set, mentions of a feedback record's `id` in the aggregate"
            " summary are rewritten as a markdown hyperlink"
            " `[id](espo_feedback_base_url/url_id)`, using that record's"
            " `url_id`. Records with no `url_id` are left as plain text."
        ),
    )
    espo_meeting_base_url: str | None = Field(
        default=None,
        description=(
            "Base URL for community meeting detail links in the aggregate summary."
            " Used only for community meeting records; feedback records use"
            " ``espo_feedback_base_url``."
        ),
    )


class SingleSummaryRequestModel(BaseModel):
    """A request to summarize a single feedback record."""

    model_config = ConfigDict(frozen=True)

    feedback_record: FeedbackRecordModel = Field(
        description="The feedback record to summarize.",
    )
    tenant_id: str = Field(description="Tenant identifier injected by the auth layer.")


class SingleSummaryCommunityMeetingRequestModel(BaseModel):
    """A request to summarize a single community meeting record."""

    model_config = ConfigDict(frozen=True)

    community_meeting_record: CommunityMeetingRecordModel = Field(
        description="The community meeting record to summarize.",
    )
    tenant_id: str = Field(description="Tenant identifier injected by the auth layer.")
    espo_meeting_base_url: str | None = Field(
        default=None,
        description=(
            "Base URL for the community meeting record detail view. Mentions"
            " of the record id in the summary use the record's url_id."
        ),
    )


class FeedbackRecordSummaryModel(BaseModel):
    """Summary output for a single feedback record."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(description="Identifier of the source feedback record.")
    title: str = Field(description="Generated short title for the feedback record.")
    summary: str = Field(
        description="Generated bullet-point summary for the feedback record."
    )
    quality_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Judge model score for summary quality in the range 0.0-1.0.",
    )
    components: JudgeComponents | None = Field(
        default=None,
        description="Judge faithfulness/coverage/clarity; ``None`` when the judge call failed.",
    )


class CommunityMeetingRecordSummaryModel(BaseModel):
    """Summary output for a single community meeting record."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(description="Identifier of the source community meeting record.")
    title: str = Field(
        description="Generated short title for the community meeting record."
    )
    summary: str = Field(
        description="Generated bullet-point summary for the community meeting record."
    )
    quality_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Judge model score for summary quality in the range 0.0-1.0.",
    )
    components: JudgeComponents | None = Field(
        default=None,
        description="Judge faithfulness/coverage/clarity; ``None`` when the judge call failed.",
    )


class SummaryResultModel(BaseModel):
    """The result of summarizing multiple feedback records individually."""

    model_config = ConfigDict(frozen=True)

    feedback_record_summaries: tuple[FeedbackRecordSummaryModel, ...] = Field(
        description="Per-feedback-record summaries returned by the summarize flow.",
    )


class SummaryCommunityMeetingResultModel(BaseModel):
    """The result of summarizing multiple community meeting records individually."""

    model_config = ConfigDict(frozen=True)

    community_meeting_record_summaries: tuple[
        CommunityMeetingRecordSummaryModel, ...
    ] = Field(
        description="Per-community-meeting-record summaries returned by the summarize flow.",
    )


class AggregateSummaryResultModel(BaseModel):
    """The result of summarizing multiple feedback records as a single aggregate.

    Also the generation call's ``response_model``, so every field here is one
    the LLM must fill. The judge scores go to Langfuse only (#520).
    """

    model_config = ConfigDict(frozen=True)

    title: str = Field(description="Generated short title for the aggregate summary.")
    summary: str = Field(
        description="Generated markdown summary ordered by theme frequency."
    )


class CodingAssignmentRequestModel(BaseModel):
    """A request to assign hierarchical codes to a single feedback record."""

    model_config = ConfigDict(frozen=True)

    feedback_record: FeedbackRecordModel = Field(
        description="The feedback record to assign codes to.",
    )
    coding_levels: CodingFramework = Field(
        description="Hierarchical coding framework defining the assignable codes.",
    )
    max_codes: int = Field(
        ge=1,
        le=50,
        description="Maximum number of leaf codes to retain per feedback record.",
    )
    confidence_threshold: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Minimum confidence required at each hierarchy level to retain an assignment.",
    )
    tenant_id: str = Field(description="Tenant identifier injected by the auth layer.")


class AssignedCodeModel(BaseModel):
    """A single leaf code assigned to a feedback record with its hierarchical path."""

    model_config = ConfigDict(frozen=True)

    coding_level_1_id: str | None = Field(
        default=None,
        description=(
            "ID of the selected level 1 code; null when no code cleared the "
            "confidence threshold (see explanation)."
        ),
    )
    coding_level_1_name: str | None = Field(
        default=None,
        description=(
            "Name of the selected level 1 code; null when no code cleared the "
            "confidence threshold (see explanation)."
        ),
    )
    coding_level_2_id: str | None = Field(
        default=None,
        description="ID of the selected level 2 code; null when depth < 2.",
    )
    coding_level_2_name: str | None = Field(
        default=None,
        description="Name of the selected level 2 code; null when depth < 2.",
    )
    coding_level_3_id: str | None = Field(
        default=None,
        description="ID of the selected level 3 code; null when depth < 3.",
    )
    coding_level_3_name: str | None = Field(
        default=None,
        description="Name of the selected level 3 code; null when depth < 3.",
    )
    confidence_level_1: float | None = Field(
        default=None,
        description=(
            "Judge confidence that the level 1 code fits the feedback record "
            "(0-1); null when no code cleared the confidence threshold."
        ),
    )
    confidence_level_2: float | None = Field(
        default=None,
        description="Judge confidence that the level 2 code fits the feedback record (0-1); null when depth < 2.",
    )
    confidence_level_3: float | None = Field(
        default=None,
        description="Judge confidence that the level 3 code fits the feedback record (0-1); null when depth < 3.",
    )
    confidence_aggregate: float | None = Field(
        default=None,
        description=(
            "Overall confidence, computed as min of per-level confidences; "
            "null when no code cleared the confidence threshold."
        ),
    )
    explanation: str = Field(
        description=(
            "Judge explanation combining scores from all hierarchy levels. "
            "When no code cleared the confidence threshold, this combines "
            "every rejected candidate's explanation instead, highest-scoring "
            "first."
        )
    )


class CodedFeedbackRecordModel(BaseModel):
    """Coding output for one feedback record."""

    model_config = ConfigDict(frozen=True)

    feedback_record_id: str = Field(
        description="Identifier of the source feedback record.",
    )
    assigned_codes: tuple[AssignedCodeModel, ...] = Field(
        description="Leaf codes selected for this feedback record.",
    )


class CodingAssignmentResultModel(BaseModel):
    """The result of assigning codes to multiple feedback records."""

    model_config = ConfigDict(frozen=True)

    coded_feedback_records: tuple[CodedFeedbackRecordModel, ...] = Field(
        description="Per-feedback-record coding results aligned with the request order.",
    )


class KoboSubmissionTarget(BaseModel):
    """The Kobo submission that receives the coding results (ADR-028)."""

    model_config = ConfigDict(frozen=True)

    asset_uid: str = Field(
        pattern=r"^[A-Za-z0-9]+$",
        description="Kobo form uid (``_xform_id_string``); goes into the API path.",
    )
    submission_id: int = Field(
        description="Kobo ``_id``; unlike ``_uuid`` it survives an edit."
    )
    api_token: SecretStr = Field(
        description="Kobo API token of a user with ``change_submissions`` on the form."
    )
    codes_field: str | None = Field(
        description="Form field that receives the code names; ``None`` skips it."
    )
    explanation_field: str | None = Field(
        description="Form field that receives the explanations; ``None`` skips it."
    )
    level_fields: tuple[str | None, str | None, str | None] = Field(
        default=(None, None, None),
        description=(
            "Form fields that receive the level 1, 2 and 3 code ids of the "
            "best code, for select questions whose choice names are the ids."
        ),
    )


class KoboFormChoice(BaseModel):
    """One choice of a choice list in a Kobo form."""

    model_config = ConfigDict(frozen=True)

    list_name: str
    name: str = Field(description="Stored in the submission when chosen.")
    label: str = Field(description="First translation of the label.")
    columns: dict[str, str] = Field(
        default_factory=dict,
        description="Extra choice columns that choice filters use, e.g. ``level1``.",
    )


class KoboFormSelectQuestion(BaseModel):
    """A select question of a Kobo form."""

    model_config = ConfigDict(frozen=True)

    path: str = Field(description="Key in the submission, e.g. ``group/question``.")
    name: str = Field(description="Name that ``${...}`` in a choice filter uses.")
    list_name: str
    choice_filter: str | None = Field(
        default=None, description="As written in the form, e.g. ``level1=${type}``."
    )


class KoboForm(BaseModel):
    """The parts of a Kobo form that a coding framework is read from."""

    model_config = ConfigDict(frozen=True)

    select_questions: tuple[KoboFormSelectQuestion, ...]
    choices: tuple[KoboFormChoice, ...]


class KoboCodingRequestModel(BaseModel):
    """A request to code one Kobo submission and write the result back to it."""

    model_config = ConfigDict(frozen=True)

    feedback_record: FeedbackRecordModel | None = Field(
        description=(
            "``None`` when the submission's feedback text is empty: no LLM "
            "call is made and only the empty-text explanation is written."
        ),
    )
    coding_levels: CodingFramework | None = Field(
        description=(
            "``None`` to read the framework from the select questions in "
            "``target.level_fields`` of the submission's form version."
        ),
    )
    max_codes: int = Field(ge=1, le=50)
    confidence_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    tenant_id: str
    form_version: str | None = Field(
        default=None,
        description="Kobo ``__version__`` of the submission; ``None`` reads the deployed form.",
    )
    target: KoboSubmissionTarget


class SensitivityAnalysisRequestModel(BaseModel):
    """A request to analyze a single feedback record for sensitivity."""

    model_config = ConfigDict(frozen=True)

    feedback_record: FeedbackRecordModel = Field(
        description="The feedback record to analyze for sensitivity.",
    )
    tenant_id: str = Field(description="Tenant identifier injected by the auth layer.")


class SensitivityClassificationModel(BaseModel):
    """One record's sensitivity classification, as the classifier returns it.

    Doubles as the classifier call's response schema, so every field here is
    a field the LLM is asked to produce. The judge's ``confidence`` therefore
    lives on :class:`SensitivityAnalysisResultModel` instead — asking the
    classifier to score its own answer is what the judge exists to avoid.
    """

    model_config = ConfigDict(frozen=True)

    feedback_record_id: str = Field(
        description="Identifier of the source feedback record.",
    )
    sensitivity_types: tuple[SensitivityType, ...] = Field(
        description="Sensitivity types identified in the feedback record.",
    )
    explanation: str = Field(
        description="Natural-language explanation for why the record was classified this way."
    )

    @property
    def is_sensitive(self) -> bool:
        """Convenience property indicating whether any sensitivity types were detected."""
        return len(self.sensitivity_types) > 0


class SensitivityClassificationModelList(BaseModel):
    """The classifier's reply: one classification per submitted record."""

    model_config = ConfigDict(frozen=True)

    results: tuple[SensitivityClassificationModel, ...] = Field(
        description="Sensitivity analysis results for each feedback record.",
    )


class SensitivityAnalysisResultModel(SensitivityClassificationModel):
    """A classification plus the judge's confidence in it.

    What :class:`~qfa.services.sensitivity.SensitivityService` returns.
    """

    confidence: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Judge confidence that this classification is correct (0-1); "
            "null when the judge call failed or was not run."
        ),
    )


# Define a TypeVar that must be a Pydantic BaseModel
T_Response = TypeVar("T_Response", bound=Union[BaseModel, str])


class LLMResponse(BaseModel, Generic[T_Response]):
    """Raw response from an LLM provider."""

    model_config = ConfigDict(frozen=True)

    structured: T_Response = Field(
        description="Parsed response conforming to the expected schema, either a string or Pydantic model.",
    )
    model: str = Field(description="LLM model that produced the response.")
    prompt_tokens: int = Field(description="Number of tokens in the prompt.")
    completion_tokens: int = Field(
        description="Number of tokens in the completion.",
    )
    cost: float = Field(description="Estimated request cost in USD.")


class PromptRef(BaseModel):
    """Identifies the exact Langfuse prompt version an LLM call's system message came from.

    Always both fields or neither: ``LLMPort.complete``'s ``prompt: PromptRef
    | None`` keyword can tag a call with a name and a version together, or
    tag it with neither — there is no longer a way to pass one without the
    other (#398).
    """

    model_config = ConfigDict(frozen=True)

    name: str = Field(description="Langfuse prompt name, e.g. 'analyze-judge'.")
    version: int = Field(description="Current Langfuse version of that prompt.")


class TenantApiKey(BaseModel):
    """An API key associated with a tenant."""

    model_config = ConfigDict(frozen=True)

    key_id: str = Field(description="Unique identifier for the API key.")
    name: str = Field(description="Human-readable name for the API key.")
    key: SecretStr | None = Field(
        default=None,
        description="Plain API key accepted at construction time and discarded after hashing.",
        exclude=True,
        repr=False,
    )
    hashed_key: SecretStr = Field(
        description="scrypt-derived hash of the API key value."
    )
    tenant_id: str = Field(description="Tenant identifier this key belongs to.")
    is_superuser: bool = False

    @staticmethod
    def hash_key(key: str) -> str:
        """Return a stable scrypt-derived hex digest for an API key."""
        return hashlib.scrypt(
            key.encode("utf-8"),
            salt=b"",
            n=2**14,
            r=8,
            p=1,
        ).hex()

    @model_validator(mode="before")
    @classmethod
    def _normalize_key_inputs(cls, data: Any) -> Any:
        """Normalize input to accept either 'key' or 'hashed_key' but not both, and compute the hash if only 'key' is provided.

        This allows flexible construction while ensuring that the model instance only retains the hashed key for security.
        """
        if not isinstance(data, dict):
            return data

        raw_key = data.get("key")
        raw_hashed = data.get("hashed_key")
        has_key = raw_key is not None
        has_hashed = raw_hashed is not None

        if not has_key and not has_hashed:
            raise ValueError("Either 'key' or 'hashed_key' must be provided")

        if has_key and has_hashed:
            raise ValueError(
                "Only one of 'key' or 'hashed_key' should be provided, not both"
            )

        if has_key:
            if isinstance(raw_key, SecretStr):
                normalized_key = raw_key.get_secret_value()
            else:
                normalized_key = raw_key
            computed_hash = cls.hash_key(normalized_key)

            data["hashed_key"] = computed_hash
            # Ensure plaintext keys are not retained on the model instance.
            data["key"] = None

        return data

    def matches_key(self, provided_key: str) -> bool:
        """Check whether *provided_key* matches this stored API key hash."""
        return secrets.compare_digest(
            self.hashed_key.get_secret_value(),
            self.hash_key(provided_key),
        )


class KeyCreationResponse(BaseModel):
    """Response model for API key creation."""

    key_id: str
    api_key: str


class AuthKeyInfo(BaseModel):
    """Metadata for an API key returned by the auth orchestrator."""

    key_id: str
    name: str
    tenant_id: str
    is_superuser: bool


class TenantInfo(BaseModel):
    """Tenant information returned by the auth orchestrator."""

    tenant_id: str
    name: str
    allows_superusers: bool
