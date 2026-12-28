import subprocess
import sys
from pathlib import Path

import pytest

from app.core.enums import ModelType
from app.core.exception import (
    DatabaseException,
    GitHubMCPClientError,
    LLMInitializationError,
    PromptFetchError,
)
from app.core.prompt_registry import create_langsmith_client
from app.core.settings import Settings
from app.database.database import get_engine
from app.llm.llm_factory import LLMFactory
from app.mcp_client.github_mcp_client import GitHubMCPClient

ROOT = Path(__file__).resolve().parents[1]


def test_canonical_langsmith_key_and_legacy_alias(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.setenv("LANGCHAIN_API_KEY", "fake-legacy-key")
    assert Settings().langsmith_api_key == "fake-legacy-key"

    monkeypatch.setenv("LANGSMITH_API_KEY", "fake-canonical-key")
    assert Settings().langsmith_api_key == "fake-canonical-key"


def test_missing_credentials_fail_at_the_integration_boundary():
    with pytest.raises(LLMInitializationError, match="GOOGLE_API_KEY"):
        LLMFactory.create(ModelType.LITE)
    with pytest.raises(LLMInitializationError, match="GOOGLE_API_KEY"):
        LLMFactory.create(ModelType.REASONING)
    with pytest.raises(PromptFetchError, match="LANGSMITH_API_KEY"):
        create_langsmith_client()
    with pytest.raises(DatabaseException, match="DATABASE_URL"):
        get_engine()


async def test_missing_github_credentials_fail_before_starting_mcp():
    with pytest.raises(GitHubMCPClientError, match="GITHUB_TOKEN"):
        await GitHubMCPClient().create_github_issue("unused", "unused")


def test_imports_do_not_initialize_integrations_or_print_credentials(tmp_path):
    sentinel = "sentinel-credential-canary"
    script = """
import os
import runpy
import sys
from unittest.mock import patch

with (
    patch("langsmith.Client", side_effect=AssertionError("LangSmith initialized")),
    patch("langchain_google_genai.ChatGoogleGenerativeAI",
          side_effect=AssertionError("Gemini initialized")),
    patch("sqlalchemy.ext.asyncio.create_async_engine",
          side_effect=AssertionError("DB engine initialized")),
):
    import main
    import evaluation.langsmith.dataset_setup
    import script.push_prompt
    assert main.app.title
    runpy.run_path(sys.argv[1])
    assert os.environ["DATABASE_URL"] == ""
    assert os.environ["LANGSMITH_API_KEY"] == ""
"""
    # Use a clean cwd so local .env files cannot affect the import.
    result = subprocess.run(
        [sys.executable, "-c", script, str(ROOT / "tests/conftest.py")],
        check=False,
        cwd=tmp_path,
        env={
            "PYTHONPATH": str(ROOT),
            "DATABASE_URL": f"postgresql://test:{sentinel}@localhost/test",
            "GOOGLE_API_KEY": sentinel,
            "LANGSMITH_API_KEY": sentinel,
            "LANGSMITH_TRACING": "false",
            "HF_HUB_OFFLINE": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert sentinel not in output
    assert result.returncode == 0, output
