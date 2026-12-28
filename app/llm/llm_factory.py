from langchain_google_genai import ChatGoogleGenerativeAI

from app.core.enums import ModelType
from app.core.exception import LLMInitializationError
from app.llm.llm_provider import GeminiLLMCreator


class LLMFactory:
    _creator = GeminiLLMCreator()

    @classmethod
    def create(
        cls,
        model_type: ModelType,
        temperature: float = 0,
        max_output_tokens: int = 1000,
    ) -> ChatGoogleGenerativeAI:
        if model_type not in (ModelType.LITE, ModelType.REASONING):
            raise LLMInitializationError(
                message=f"Unsupported model type: {model_type}",
                details=f"Available types: {[ModelType.LITE, ModelType.REASONING]}",
            )
        return cls._creator.create(
            temperature=temperature, max_output_tokens=max_output_tokens
        )
