from app.core.constant import Constants
from app.core.enums import ModelType
from app.core.exception import LLMInitializationError
from app.core.prompt_registry import PromptRegistry
from app.core.settings import settings
from app.llm.invocation import get_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.schemas import LogAnalysisSchema


class LogAnalyzerAgent:
    def __init__(self):
        try:
            self.llm = LLMFactory.create(ModelType.LITE)
            self.prompt = PromptRegistry()
        except LLMInitializationError:
            raise
        except Exception:  # noqa: BLE001 - Avoid exposing provider initialization details.
            raise LLMInitializationError(
                message=f"Unable to initialize LogAnalyzer LLM: {settings.gemini_model}",
            ) from None

    async def analyze_logs(self, raw_payload: str) -> LogAnalysisSchema:
        return await get_gemini_invoker().invoke(
            self.llm,
            Constants.LOG_ANALYZER_AGENT,
            Constants.LOG_ANALYZER_PROMPT,
            LogAnalysisSchema,
            self.prompt.get_prompt(Constants.LOG_ANALYZER_PROMPT),
            {"raw_payload": raw_payload},
        )
