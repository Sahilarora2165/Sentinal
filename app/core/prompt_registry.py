from langchain_core.prompts import ChatPromptTemplate
from langsmith import Client

from app.core.exception import PromptFetchError
from app.core.settings import settings
from app.prompt_library.prompts import PROMPT_TEMPLATES


def create_langsmith_client() -> Client:
    if not settings.langsmith_api_key.strip():
        raise PromptFetchError(message="LANGSMITH_API_KEY is required for LangSmith")
    return Client(
        api_key=settings.langsmith_api_key,
        api_url=settings.langsmith_endpoint or None,
        workspace_id=settings.langsmith_workspace_id or None,
    )


class PromptRegistry:
    def get_prompt(self, prompt_name: str) -> ChatPromptTemplate:
        try:
            return PROMPT_TEMPLATES[prompt_name]
        except KeyError as e:
            raise PromptFetchError(
                message=f"Unknown local prompt '{prompt_name}'"
            ) from e
