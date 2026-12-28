from typing import Literal, Optional

from app.core.constant import Constants
from app.core.enums import ModelType
from app.core.exception import LLMInitializationError
from app.core.prompt_registry import PromptRegistry
from app.core.settings import settings
from app.llm.invocation import get_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.schemas import RemediationSchema


class RemediationAgent:
    def __init__(self):
        try:
            self.llm = LLMFactory.create(ModelType.LITE)
            self.prompt = PromptRegistry()
        except LLMInitializationError:
            raise
        except Exception:  # noqa: BLE001 - Avoid exposing provider initialization details.
            raise LLMInitializationError(
                message=f"Unable to initialize Remediation LLM: {settings.gemini_model}",
            ) from None

    async def analyze_remediation(
        self,
        service_name: Optional[str],
        error_type: Optional[str],
        stack_trace: Optional[str],
        endpoint: Optional[str],
        occurrence_count: Optional[int],
        root_cause_hypothesis: str,
        root_cause_confidence: float,
        severity_level: Literal["P1", "P2", "P3", "P4"],
        severity_reasoning: str,
        severity_confidence: float,
    ) -> RemediationSchema:
        return await get_gemini_invoker().invoke(
            self.llm,
            Constants.REMEDIATION_AGENT,
            Constants.REMEDIATION_PROMPT,
            RemediationSchema,
            self.prompt.get_prompt(Constants.REMEDIATION_PROMPT),
            {
                "service_name": service_name or "unknown",
                "error_type": error_type or "unknown",
                "stack_trace": stack_trace or "not available",
                "endpoint": endpoint or "unknown",
                "occurrence_count": occurrence_count or "unknown",
                "root_cause_hypothesis": root_cause_hypothesis,
                "root_cause_confidence": root_cause_confidence,
                "severity_level": severity_level,
                "severity_reasoning": severity_reasoning,
                "severity_confidence": severity_confidence,
            },
        )
