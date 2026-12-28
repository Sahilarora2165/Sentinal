from functools import cache
from threading import Lock

from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import SecretStr

from app.core.exception import LLMInitializationError
from app.core.settings import settings
from app.llm.base_llm import BaseLLMCreator

_client_lock = Lock()


@cache
def _gemini_client(
    model: str, temperature: float, max_output_tokens: int
) -> ChatGoogleGenerativeAI:
    if not settings.google_api_key.strip():
        raise LLMInitializationError(message="GOOGLE_API_KEY is required for Gemini")

    return ChatGoogleGenerativeAI(
        model=model,
        temperature=temperature,
        max_output_tokens=max_output_tokens,
        api_key=SecretStr(settings.google_api_key),
        vertexai=False,
    )


class GeminiLLMCreator(BaseLLMCreator):
    def create(
        self, temperature: float = 0, max_output_tokens: int = 1000
    ) -> ChatGoogleGenerativeAI:
        # Serialize the first construction when requests start concurrently.
        with _client_lock:
            return _gemini_client(settings.gemini_model, temperature, max_output_tokens)
