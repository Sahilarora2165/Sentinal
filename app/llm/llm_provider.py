from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import SecretStr

from app.core.constant import Constants
from app.core.exception import LLMInitializationError
from app.core.settings import settings
from app.llm.base_llm import BaseLLMCreator


def _gemini_api_key() -> SecretStr:
    if not settings.google_api_key.strip():
        raise LLMInitializationError(message="GOOGLE_API_KEY is required for Gemini")
    return SecretStr(settings.google_api_key)


class LiteLLMCreator(BaseLLMCreator):
    def create(
        self, temperature: float = 0, max_output_tokens: int = 1000
    ) -> ChatGoogleGenerativeAI:
        return ChatGoogleGenerativeAI(
            model=Constants.GEMINI_3_1,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            api_key=_gemini_api_key(),
        )


class ReasoningLLMCreator(BaseLLMCreator):
    def create(
        self, temperature: float = 0, max_output_tokens: int = 1000
    ) -> ChatGoogleGenerativeAI:
        return ChatGoogleGenerativeAI(
            model=settings.gemini_reasoning_model,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            api_key=_gemini_api_key(),
        )
