from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.constant import Constants


class Settings(BaseSettings):
    """Application configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="ignore"
    )

    # Incident API
    sentinel_submitter_key: str = Field(default="", repr=False)
    sentinel_reviewer_key: str = Field(default="", repr=False)

    sentinel_investigation_dir: str = ""

    # Google
    google_api_key: str = Field(default="", repr=False)
    gemini_model: str = Constants.GEMINI_3_1
    gemini_requests_per_minute: int = Field(default=0, ge=0)
    gemini_input_tokens_per_minute: int = Field(default=0, ge=0)
    gemini_requests_per_day: int = Field(default=0, ge=0)
    gemini_budget_path: Path = Path("logs/gemini_quota.sqlite3")

    # Postgresql URL
    database_url: str = Field(default="", repr=False)

    # Github
    github_token: str = Field(default="", repr=False)
    github_repo_owner: str = ""
    github_repo_name: str = ""

    # log level
    log_level: str = Field(default="DEBUG", description="Application logging level")

    # langsmith
    langsmith_api_key: str = Field(
        default="",
        repr=False,
        validation_alias=AliasChoices("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"),
    )
    langsmith_endpoint: str = Field(
        default="",
        validation_alias=AliasChoices("LANGSMITH_ENDPOINT", "LANGCHAIN_ENDPOINT"),
    )
    langsmith_workspace_id: str = ""


@lru_cache
def get_settings() -> Settings:
    """Return a cached application settings instance."""

    return Settings()


settings = get_settings()
