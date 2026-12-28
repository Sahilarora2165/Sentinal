from dataclasses import dataclass
from functools import cache
from threading import Lock

import httpx
from google.genai import Client
from google.genai.types import HttpOptions, HttpRetryOptions

from app.core.exception import LLMInitializationError
from app.core.settings import settings

_client_lock = Lock()


@dataclass(frozen=True)
class GeminiModel:
    client: Client
    model: str
    temperature: float
    max_output_tokens: int


@cache
def _gemini_client() -> Client:
    if not settings.google_api_key.strip():
        raise LLMInitializationError(message="GOOGLE_API_KEY is required for Gemini")

    # The SDK's aiohttp path retries some connection errors independently of its
    # retry options. Use HTTPX with one transport attempt and no redirects.
    transport = httpx.AsyncHTTPTransport(retries=0)
    return Client(
        api_key=settings.google_api_key,
        vertexai=False,
        http_options=HttpOptions(
            base_url="https://generativelanguage.googleapis.com/",
            httpx_async_client=httpx.AsyncClient(
                transport=transport, follow_redirects=False
            ),
            retry_options=HttpRetryOptions(attempts=1),
        ),
    )


class GeminiLLMCreator:
    def create(
        self, temperature: float = 0, max_output_tokens: int = 1000
    ) -> GeminiModel:
        with _client_lock:
            client = _gemini_client()
        return GeminiModel(
            client, settings.gemini_model, temperature, min(1000, max_output_tokens)
        )
