from functools import cache, cached_property

from langsmith import Client

from app.core.exception import PromptFetchError
from app.core.logger import logger
from app.core.settings import settings


def create_langsmith_client() -> Client:
    if not settings.langsmith_api_key.strip():
        raise PromptFetchError(message="LANGSMITH_API_KEY is required for LangSmith")
    return Client(
        api_key=settings.langsmith_api_key,
        api_url=settings.langsmith_endpoint or None,
        workspace_id=settings.langsmith_workspace_id or None,
    )


class PromptRegistry:
    @cached_property
    def client(self) -> Client:
        return create_langsmith_client()

    def get_prompt(self, prompt_name: str):
        return _cached_pull(self.client, prompt_name)


@cache
def _cached_pull(client: Client, prompt_name: str):
    try:
        return client.pull_prompt(prompt_name)
    except Exception as e:
        logger.error(f"Failed to pull prompt '{prompt_name}' from LangSmith: {e}")
        raise PromptFetchError(
            message=f"Could not load prompt '{prompt_name}' from LangSmith",
            details=str(e),
        ) from e
