from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from pydantic import ValidationError

from app.agentic_workflow.agents.log_analyzer_agent import LogAnalyzerAgent
from app.core.constant import Constants
from app.core.exception import (
    LLMInitializationError,
    LLMInvocationError,
    PromptFetchError,
)
from app.schemas import LogAnalysisSchema


@pytest.fixture
def mock_llm_factory():

    with patch(
        "app.agentic_workflow.agents.log_analyzer_agent.LLMFactory"
    ) as mock_factory:
        fake_llm = MagicMock()
        mock_factory.create.return_value = fake_llm
        yield fake_llm


@pytest.fixture
def mock_prompt_registry():

    with patch(
        "app.agentic_workflow.agents.log_analyzer_agent.PromptRegistry"
    ) as mock_registry_cls:
        fake_registry = MagicMock()
        mock_registry_cls.return_value = fake_registry
        yield fake_registry


class TestLogAnalyzerInitialization:
    def test_initializes_successfully_when_dependencies_work(
        self, mock_llm_factory: Any, mock_prompt_registry: Any
    ):

        agent = LogAnalyzerAgent()

        assert agent.llm is not None
        assert agent.prompt is not None

    def test_raises_llm_initialization_error_when_factory_fails(
        self, mock_prompt_registry: Any
    ):

        with patch(
            "app.agentic_workflow.agents.log_analyzer_agent.LLMFactory"
        ) as mock_factory:
            mock_factory.create.side_effect = Exception("model unavailable")

            with pytest.raises(LLMInitializationError):
                LogAnalyzerAgent()

    def test_raises_llm_initialization_error_when_prompt_registry_fails(
        self, mock_llm_factory: Any
    ):

        with patch(
            "app.agentic_workflow.agents.log_analyzer_agent.PromptRegistry"
        ) as mock_registry_cls:
            mock_registry_cls.side_effect = Exception("registry unreachable")

            with pytest.raises(LLMInitializationError):
                LogAnalyzerAgent()


@pytest.fixture
def invoke(monkeypatch):
    invoker = Mock(invoke=AsyncMock())
    monkeypatch.setattr(
        "app.agentic_workflow.agents.log_analyzer_agent.get_gemini_invoker",
        lambda: invoker,
    )
    return invoker.invoke


class TestLogAnalyzerInvocation:
    async def test_passes_payload_and_schema_to_shared_boundary(
        self, mock_llm_factory, mock_prompt_registry, invoke
    ):
        expected = LogAnalysisSchema(
            investigation_objective="alert_sufficient",
            requested_tools=[],
            service_name="payments-api",
            error_type="DatabaseConnectionError",
            stack_trace="psycopg2.OperationalError: connection refused",
            endpoint="/api/v1/checkout",
            occurrence_count=47,
            occurred_at="2026-08-06T14:32:00Z",
        )
        invoke.return_value = expected

        result = await LogAnalyzerAgent().analyze_logs("synthetic raw log")

        assert result == expected
        mock_prompt_registry.get_prompt.assert_called_once_with(
            Constants.LOG_ANALYZER_PROMPT
        )
        invoke.assert_awaited_once_with(
            mock_llm_factory,
            Constants.LOG_ANALYZER_AGENT,
            Constants.LOG_ANALYZER_PROMPT,
            LogAnalysisSchema,
            mock_prompt_registry.get_prompt.return_value,
            {"raw_payload": "synthetic raw log"},
        )

    async def test_returns_response_when_extracted_log_fields_are_none(
        self, mock_llm_factory, mock_prompt_registry, invoke
    ):
        invoke.return_value = LogAnalysisSchema(
            investigation_objective="alert_sufficient", requested_tools=[]
        )

        assert await LogAnalyzerAgent().analyze_logs(
            "vague synthetic input"
        ) == LogAnalysisSchema(
            investigation_objective="alert_sufficient", requested_tools=[]
        )

    async def test_preserves_invocation_error(
        self, mock_llm_factory, mock_prompt_registry, invoke
    ):
        failure = LLMInvocationError("Gemini request timed out")
        invoke.side_effect = failure

        with pytest.raises(LLMInvocationError) as caught:
            await LogAnalyzerAgent().analyze_logs("synthetic raw log")

        assert caught.value is failure

    async def test_preserves_prompt_error_before_calling_gemini(
        self, mock_llm_factory, mock_prompt_registry, invoke
    ):
        mock_prompt_registry.get_prompt.side_effect = PromptFetchError(
            "Missing prompt template"
        )

        with pytest.raises(PromptFetchError, match="Missing prompt template"):
            await LogAnalyzerAgent().analyze_logs("synthetic raw log")

        invoke.assert_not_called()


class TestLogAnalysisSchemaValidation:
    @pytest.mark.parametrize(
        "partial",
        [{"requested_tools": []}, {"investigation_objective": "alert_sufficient"}],
    )
    def test_requires_explicit_plan(self, partial):
        with pytest.raises(ValidationError):
            LogAnalysisSchema.model_validate(partial)

    def test_occurrence_count_zero_raises_validation_error(self) -> None:
        with pytest.raises(ValidationError):
            LogAnalysisSchema(
                investigation_objective="alert_sufficient",
                requested_tools=[],
                occurrence_count=0,
            )

    def test_occurrence_count_none_is_valid(self) -> None:

        schema = LogAnalysisSchema(
            investigation_objective="alert_sufficient",
            requested_tools=[],
            occurrence_count=None,
        )
        assert schema.occurrence_count is None

    def test_occurrence_count_positive_is_valid(self) -> None:
        schema = LogAnalysisSchema(
            investigation_objective="alert_sufficient",
            requested_tools=[],
            occurrence_count=1,
        )
        assert schema.occurrence_count == 1
