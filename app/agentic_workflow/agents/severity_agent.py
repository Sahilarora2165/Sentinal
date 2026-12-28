from typing import Optional

from app.core.constant import Constants
from app.core.enums import ModelType
from app.core.exception import LLMInitializationError
from app.core.prompt_registry import PromptRegistry
from app.core.settings import settings
from app.llm.invocation import get_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.schemas import SeveritySchema


class SeverityAgent:
    def __init__(self):
        try:
            self.llm = LLMFactory.create(ModelType.REASONING)
            self.prompt = PromptRegistry()
        except LLMInitializationError:
            raise
        except Exception:  # noqa: BLE001 - Avoid exposing provider initialization details.
            raise LLMInitializationError(
                message=f"Unable to initialize Severity LLM: {settings.gemini_model}",
            ) from None

    async def analyze_severity(
        self,
        service_name: Optional[str],
        error_type: Optional[str],
        endpoint: Optional[str],
        occurrence_count: Optional[int],
        root_cause_hypothesis: str,
    ) -> SeveritySchema:
        return await get_gemini_invoker().invoke(
            self.llm,
            Constants.SEVERITY_AGENT,
            Constants.SEVERITY_PROMPT,
            SeveritySchema,
            self.prompt.get_prompt(Constants.SEVERITY_PROMPT),
            {
                "service_name": service_name or "unknown",
                "error_type": error_type or "unknown",
                "endpoint": endpoint or "unknown",
                "occurrence_count": occurrence_count or "unknown",
                "root_cause_hypothesis": root_cause_hypothesis,
            },
        )
