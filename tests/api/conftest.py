"""Shared test fixtures for API tests."""

from datetime import datetime
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from qfa.adapters.env_auth import EnvironmentAuthLookupAdapter
from qfa.api.app import (
    RequestIdMiddleware,
    register_exception_handlers,
)
from qfa.api.routes import router
from qfa.api.routes_admin import router as auth_router
from qfa.api.routes_usage import router as usage_router
from qfa.domain.models import (
    AggregateSummaryResultModel,
    AnalysisRequestModel,
    AnalysisResultModel,
    AssignedCodeModel,
    CodedFeedbackRecordModel,
    CodingAssignmentRequestModel,
    CodingAssignmentResultModel,
    FeedbackRecordSummaryModel,
    KeyCreationResponse,
    KoboCodingRequestModel,
    SensitivityAnalysisRequestModel,
    SensitivityAnalysisResultModel,
    SingleSummaryRequestModel,
    SummaryRequestModel,
    TenantApiKey,
    TenantInfo,
)
from qfa.domain.ports import AuthManagementPort, UsageRepositoryPort
from qfa.domain.sensitivity_types import SensitivityType
from qfa.domain.usage_models import (
    DistributionStats,
    OperationUsageStats,
    TenantUsageStats,
    UsageMetrics,
)
from qfa.services.auth_orchestrator import AuthOrchestrator


class FakeAuthManagementPort(AuthManagementPort):
    """Fake auth-management adapter for API tests."""

    def __init__(self) -> None:
        self._tenant_id_counter = 0

    async def add_tenant(
        self,
        tenant_name: str,
        allows_superusers: bool = False,
    ) -> str:
        self._tenant_id_counter += 1
        return f"tenant-created-{self._tenant_id_counter}"

    async def delete_tenant(self, tenant_id: str) -> None:
        return None

    async def add_key(
        self,
        key_name: str,
        tenant_id: str,
        is_superuser: bool = False,
    ) -> KeyCreationResponse:
        return KeyCreationResponse(
            key_id="generated-key-id",
            api_key="generated-api-key",
        )

    async def delete_key(self, key_id: str) -> None:
        return None

    async def get_tenants(self) -> list[TenantInfo]:
        return []


FAKE_API_KEY = "test-key-abc123"
FAKE_SUPERUSER_KEY = "superuser-key-xyz789"
FAKE_TENANT_ID = "tenant-test"
FAKE_API_KEY_NAME = "test-key"


def _zero_usage_metrics() -> UsageMetrics:
    """Return a zero-filled UsageMetrics for use in fake repository stubs."""
    return UsageMetrics(
        total_calls=0,
        failed_calls=0,
        total_cost_usd=Decimal("0"),
        call_duration=DistributionStats(avg=0, min=0, max=0, p5=0, p95=0, total=0),
        input_tokens=DistributionStats(avg=0, min=0, max=0, p5=0, p95=0, total=0),
        output_tokens=DistributionStats(avg=0, min=0, max=0, p5=0, p95=0, total=0),
    )


class FakeService:
    """Fake application service backing every use case, for API-level tests.

    Implements every use-case method (analyze, summarize, assign_codes,
    detect_sensitive_content) on one object so a single instance can stand
    in for whichever of the four extracted services (ADR-017) a route
    test needs. Returns configurable analyze and summarize results or
    raises a configurable exception.
    """

    def __init__(
        self,
        analyze_result=None,
        summarize_result=None,
        detect_sensitive_result=None,
        error=None,
    ):
        self._analyze_result = analyze_result or AnalysisResultModel(
            result="Fake analysis result",
        )
        self._summarize_result = summarize_result or FeedbackRecordSummaryModel(
            id="doc-1",
            title="Fake summary title",
            summary="- Fake summary point",
            quality_score=0.9,
        )
        self._detect_sensitive_result = (
            detect_sensitive_result
            or SensitivityAnalysisResultModel(
                feedback_record_id="doc-1",
                sensitivity_types=(SensitivityType.CORRUPTION,),
                explanation="Contains a bribery allegation.",
            )
        )
        self._error = error
        self.last_detect_sensitive_request = None
        self.last_analyze_request = None
        self.last_summarize_bulk_request = None
        self.last_summarize_community_meeting_request = None

    async def analyze_bulk(
        self,
        request: AnalysisRequestModel,
        deadline: datetime,
    ) -> AnalysisResultModel:
        """Fake single-pass analyze; raises configured error or returns canned result."""
        self.last_analyze_request = request
        if self._error is not None:
            raise self._error
        return self._analyze_result

    async def analyze_hierarchical(
        self,
        request: AnalysisRequestModel,
        deadline: datetime,
        anonymize: bool = True,
    ) -> AnalysisResultModel:
        """Fake hierarchical analyze; delegates to the same canned result as single-pass."""
        self.last_analyze_request = request
        if self._error is not None:
            raise self._error
        return self._analyze_result

    async def summarize(
        self,
        request: SingleSummaryRequestModel,
        deadline: datetime,
    ) -> FeedbackRecordSummaryModel:
        if self._error is not None:
            raise self._error
        return self._summarize_result

    async def summarize_community_meeting(self, request, deadline):
        self.last_summarize_community_meeting_request = request
        if self._error is not None:
            raise self._error
        return self._summarize_result.model_copy(
            update={"id": request.community_meeting_record.id}
        )

    async def summarize_bulk(
        self,
        request: SummaryRequestModel,
        deadline: datetime,
    ) -> AggregateSummaryResultModel:
        self.last_summarize_bulk_request = request
        if self._error is not None:
            raise self._error
        return AggregateSummaryResultModel(
            title="Fake aggregate title",
            summary="- Fake aggregate point",
        )

    async def assign_codes(
        self,
        request: CodingAssignmentRequestModel,
        deadline: datetime,
    ) -> CodingAssignmentResultModel:
        if self._error is not None:
            raise self._error
        return CodingAssignmentResultModel(
            coded_feedback_records=(
                CodedFeedbackRecordModel(
                    feedback_record_id=request.feedback_record.id,
                    assigned_codes=(
                        AssignedCodeModel(
                            coding_level_1_id="type-1",
                            coding_level_1_name="Test Level 1",
                            coding_level_2_id="cat-1",
                            coding_level_2_name="Test Level 2",
                            coding_level_3_id="code-1",
                            coding_level_3_name="Test Level 3",
                            confidence_level_1=0.9,
                            confidence_level_2=0.85,
                            confidence_level_3=0.8,
                            confidence_aggregate=0.8,
                            explanation="Type: high. Category: good. Code: good.",
                        ),
                    ),
                ),
            )
        )

    async def detect_sensitive_content(
        self,
        request: SensitivityAnalysisRequestModel,
        deadline: datetime,
    ) -> SensitivityAnalysisResultModel:
        if self._error is not None:
            raise self._error
        self.last_detect_sensitive_request = request
        return self._detect_sensitive_result


class FakeKoboCodingService:
    """Records accepted Kobo requests, or raises a configured error."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.accepted: list[KoboCodingRequestModel] = []

    async def accept(self, request: KoboCodingRequestModel) -> None:
        if self.error is not None:
            raise self.error
        self.accepted.append(request)


class FakeUsageRepository(UsageRepositoryPort):
    """Minimal in-memory usage repository for API tests.

    Keeps the test app wiring aligned with production where ``usage_repo``
    is always present on ``app.state``.
    """

    async def record_call(self, record) -> None:
        return None

    async def get_usage_stats_for_one_tenant(self, tenant_id, from_=None, to=None):
        return TenantUsageStats(
            tenant_id=tenant_id,
            total_calls=0,
            failed_calls=0,
            total_cost_usd=Decimal("0"),
            call_duration=DistributionStats(avg=0, min=0, max=0, p5=0, p95=0, total=0),
            input_tokens=DistributionStats(avg=0, min=0, max=0, p5=0, p95=0, total=0),
            output_tokens=DistributionStats(avg=0, min=0, max=0, p5=0, p95=0, total=0),
            llm_call_stats=_zero_usage_metrics(),
        )

    async def get_all_usage_by_tenant(self, from_=None, to=None):
        return [
            TenantUsageStats(
                tenant_id="test-tenant-1",
                total_calls=0,
                failed_calls=0,
                total_cost_usd=Decimal("0"),
                call_duration=DistributionStats(
                    avg=0, min=0, max=0, p5=0, p95=0, total=0
                ),
                input_tokens=DistributionStats(
                    avg=0, min=0, max=0, p5=0, p95=0, total=0
                ),
                output_tokens=DistributionStats(
                    avg=0, min=0, max=0, p5=0, p95=0, total=0
                ),
                llm_call_stats=_zero_usage_metrics(),
            )
        ]

    async def get_all_usage_by_operation(self, from_=None, to=None):
        return [
            OperationUsageStats(
                operation=None,
                total_calls=0,
                failed_calls=0,
                total_cost_usd=Decimal("0"),
                call_duration=DistributionStats(
                    avg=0, min=0, max=0, p5=0, p95=0, total=0
                ),
                input_tokens=DistributionStats(
                    avg=0, min=0, max=0, p5=0, p95=0, total=0
                ),
                output_tokens=DistributionStats(
                    avg=0, min=0, max=0, p5=0, p95=0, total=0
                ),
                llm_call_stats=_zero_usage_metrics(),
            )
        ]


@pytest.fixture
def fake_api_keys():
    return [
        TenantApiKey(
            key_id=f"{FAKE_TENANT_ID}-0",
            name=FAKE_API_KEY_NAME,
            key=FAKE_API_KEY,
            hashed_key=None,
            tenant_id=FAKE_TENANT_ID,
            is_superuser=False,
        ),
        TenantApiKey(
            key_id=f"{FAKE_TENANT_ID}-1",
            name="Superuser 2",
            key=FAKE_SUPERUSER_KEY,
            hashed_key=None,
            tenant_id=FAKE_TENANT_ID,
            is_superuser=True,
        ),
    ]


@pytest.fixture
def fake_service():
    return FakeService()


@pytest.fixture
def fake_kobo_coding_service():
    return FakeKoboCodingService()


@pytest.fixture
def fake_auth_orchestrator(fake_api_keys):
    return AuthOrchestrator(
        auth_lookup_ports=[EnvironmentAuthLookupAdapter(api_keys=fake_api_keys)],
        auth_management_port=FakeAuthManagementPort(),
    )


@pytest.fixture
def test_app(fake_service, fake_auth_orchestrator, fake_kobo_coding_service):
    app = FastAPI(title="Test App")
    app.add_middleware(RequestIdMiddleware)
    app.include_router(router)
    app.include_router(auth_router)
    app.include_router(usage_router)
    register_exception_handlers(app)

    # Each extracted use-case service gets its own app.state slot (ADR-017).
    # FakeService implements every use case, so one fake backs all four
    # slots — a test that swaps one slot for an error-raising fake leaves
    # the others driven by the shared default.
    app.state.sensitivity_service = fake_service
    app.state.coding_service = fake_service
    app.state.analyze_service = fake_service
    app.state.summarize_service = fake_service
    app.state.kobo_coding_service = fake_kobo_coding_service
    app.state.auth_orchestrator = fake_auth_orchestrator
    app.state.usage_repo = FakeUsageRepository()
    # Default no-op state (#398): Langfuse unconfigured means no prompt was
    # ever pushed, so GET /v1/health's `prompts` field is empty, exactly as
    # the real lifespan leaves it. Tests that care set this explicitly.
    app.state.prompt_versions = {}

    return app


@pytest_asyncio.fixture
async def client(test_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="http://test",
    ) as c:
        yield c
