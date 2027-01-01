import json
from unittest.mock import Mock

import httpx
import pytest
from langsmith import Client, tracing_context
from langsmith.utils import tracing_is_enabled

from app.agentic_workflow.agents.log_analyzer_agent import LogAnalyzerAgent
from app.core.constant import Constants
from app.core.enums import ModelType
from app.core.exception import (
    LLMInvocationError,
    LLMResponseValidationError,
    PromptFetchError,
)
from app.core.prompt_registry import PromptRegistry
from app.core.settings import Settings, settings
from app.llm import llm_provider
from app.llm.invocation import get_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.prompt_library.prompts import PROMPT_TEMPLATES
from app.schemas import LogAnalysisSchema
from script import check_gemini, push_prompt


@pytest.fixture(autouse=True)
def isolate_gemini_cache():
    llm_provider._gemini_client.cache_clear()
    get_gemini_invoker.cache_clear()
    yield
    llm_provider._gemini_client.cache_clear()
    get_gemini_invoker.cache_clear()


@pytest.fixture
def sdk_budget(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "google_api_key", "fake-key")
    monkeypatch.setattr(settings, "gemini_budget_path", tmp_path / "quota.sqlite3")
    monkeypatch.setattr(settings, "gemini_requests_per_minute", 5)
    monkeypatch.setattr(settings, "gemini_input_tokens_per_minute", 4096)
    monkeypatch.setattr(settings, "gemini_requests_per_day", 5)


@pytest.mark.parametrize("model", [None, "gemini-test-model"])
def test_both_roles_use_one_configured_gemini_client(monkeypatch, tmp_path, model):
    monkeypatch.chdir(tmp_path)
    constructor = Mock()
    monkeypatch.setattr(llm_provider, "Client", constructor)
    if model is None:
        monkeypatch.delenv("GEMINI_MODEL", raising=False)
    else:
        monkeypatch.setenv("GEMINI_MODEL", model)
    configured = Settings(google_api_key="fake-key")
    monkeypatch.setattr(llm_provider, "settings", configured)

    lite = LLMFactory.create(ModelType.LITE)
    reasoning = LLMFactory.create(ModelType.REASONING)

    assert lite.client is reasoning.client
    constructor.assert_called_once()
    assert lite.model == reasoning.model == (model or "gemini-3.1-flash-lite")
    assert constructor.call_args.kwargs["vertexai"] is False


@pytest.mark.parametrize(
    ("name", "version", "expected"),
    [
        (Constants.LOG_ANALYZER_PROMPT, "v2", ["synthetic raw_payload"]),
        (
            Constants.FOLLOW_UP_PROMPT,
            "v1",
            [
                "synthetic objective",
                "synthetic reason",
                "synthetic statuses",
                "synthetic unused",
            ],
        ),
        (
            Constants.ROOT_CAUSE_PROMPT,
            "v3",
            [
                "Recurrence count: 3",
                "HISTORICAL POSTMORTEMS (ANALOGIES)",
                "synthetic retrieved_context",
                "synthetic current_evidence",
            ],
        ),
        (
            Constants.SEVERITY_PROMPT,
            "v2",
            [
                "synthetic observed_impact",
                "synthetic service_criticality",
                "synthetic cause_code",
            ],
        ),
    ],
)
def test_local_prompt_renders_without_langsmith(monkeypatch, name, version, expected):
    pull = Mock(side_effect=AssertionError("LangSmith pull must remain offline"))
    monkeypatch.setattr(Client, "pull_prompt", pull)
    prompt = PromptRegistry().get_prompt(name)
    inputs = {key: "synthetic " + key for key in prompt.input_variables}
    inputs["recurrence_count"] = "3"

    messages = prompt.format_messages(**inputs)

    assert name.endswith(f"-{version}")
    assert [message.type for message in messages] == ["system", "human"]
    assert messages[0].text.startswith("You are")
    assert all(value in messages[1].text for value in expected)
    pull.assert_not_called()


def test_unknown_local_prompt_returns_typed_error():
    with pytest.raises(PromptFetchError, match="Unknown local prompt"):
        PromptRegistry().get_prompt("unknown-prompt-v1")


def test_prompt_publishing_requires_explicit_flag(monkeypatch, capsys):
    create = Mock()
    monkeypatch.setattr(push_prompt, "create_langsmith_client", create)

    push_prompt.main([])

    create.assert_not_called()
    assert capsys.readouterr().out.splitlines() == list(PROMPT_TEMPLATES)

    push_prompt.main(["--publish"])

    create.assert_called_once_with()
    calls = create.return_value.push_prompt.call_args_list
    assert [call.args[0] for call in calls] == list(PROMPT_TEMPLATES)
    assert all(
        call.kwargs["object"] is PROMPT_TEMPLATES[call.args[0]] for call in calls
    )


@pytest.mark.parametrize(
    "content",
    [
        '{"investigation_objective": "alert_sufficient", "requested_tools": [], "service_name": "synthetic-checkout"}',
        '{"occurrence_count": 0}',
        "invalid JSON",
    ],
)
async def test_native_schema_validation_with_tracing_off_by_default(
    monkeypatch, sdk_budget, content
):
    for prefix in ("LANGSMITH", "LANGCHAIN"):
        monkeypatch.delenv(f"{prefix}_TRACING", raising=False)
        monkeypatch.delenv(f"{prefix}_TRACING_V2", raising=False)
    monkeypatch.setenv("LANGSMITH_API_KEY", "fake-langsmith-key")
    trace = Mock(side_effect=AssertionError("LangSmith trace must remain offline"))
    monkeypatch.setattr(Client, "create_run", trace)
    monkeypatch.setattr(Client, "update_run", trace)
    calls = []

    async def respond(client, request, **kwargs):
        calls.append(request)
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": content}]}}]},
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", respond)
    agent = LogAnalyzerAgent()
    if "service_name" in content:
        result = await agent.analyze_logs("Synthetic checkout timeout")
        assert result.service_name == "synthetic-checkout"
    else:
        with pytest.raises(LLMResponseValidationError) as caught:
            await agent.analyze_logs("Synthetic checkout timeout")
        assert caught.value.code == "LLM_RESPONSE_VALIDATION_ERROR"

    (request,) = calls
    generation = json.loads(request.content)["generationConfig"]
    assert generation["responseMimeType"] == "application/json"
    assert generation["responseJsonSchema"] == LogAnalysisSchema.model_json_schema()
    trace.assert_not_called()


def test_live_smoke_requires_free_tier_confirmation(monkeypatch):
    create = Mock()
    monkeypatch.setattr(check_gemini.LLMFactory, "create", create)

    with pytest.raises(SystemExit) as caught:
        check_gemini.main([])

    assert caught.value.code == 2
    create.assert_not_called()


def test_live_smoke_rejects_a_model_outside_the_verified_tier(monkeypatch):
    create = Mock()
    monkeypatch.setattr(check_gemini.LLMFactory, "create", create)
    monkeypatch.setattr(settings, "gemini_model", "unverified-model")

    with pytest.raises(SystemExit) as caught:
        check_gemini.main(["--verified-free-tier"])

    assert caught.value.code == 2
    create.assert_not_called()


@pytest.mark.parametrize("status", [200, 503, "connect_error"])
def test_live_smoke_makes_at_most_one_http_attempt(monkeypatch, sdk_budget, status):
    trace = Mock(side_effect=AssertionError("The smoke check must never trace"))
    monkeypatch.setattr(Client, "create_run", trace)
    monkeypatch.setattr(Client, "update_run", trace)

    def respond(client, request, **kwargs):
        assert not tracing_is_enabled()
        assert request.url.host == "generativelanguage.googleapis.com"
        assert request.url.path.endswith(
            "/models/gemini-3.1-flash-lite:generateContent"
        )
        assert b"synthetic-checkout" in request.content
        if status == "connect_error":
            raise httpx.ConnectError("synthetic connection failure", request=request)
        if status == 503:
            payload = {
                "error": {
                    "code": 503,
                    "status": "UNAVAILABLE",
                    "message": "synthetic error",
                }
            }
        else:
            payload = {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "text": '{"investigation_objective": "alert_sufficient", "requested_tools": [], "service_name": "synthetic-checkout"}'
                                }
                            ],
                        },
                        "finishReason": "STOP",
                    }
                ]
            }
        return httpx.Response(status, json=payload, request=request)

    send = Mock(side_effect=respond)

    async def capture(client, *args, **kwargs):
        return send(client, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    with tracing_context(enabled=True):
        if status != 200:
            with pytest.raises(LLMInvocationError):
                check_gemini.main(["--verified-free-tier"])
        else:
            check_gemini.main(["--verified-free-tier"])

    send.assert_called_once()
    trace.assert_not_called()
