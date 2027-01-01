import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from google.genai.errors import ClientError, ServerError
from google.genai.types import GenerateContentResponse

from app.core.constant import Constants
from app.core.exception import (
    LLMBudgetError,
    LLMInputError,
    LLMInvocationError,
    LLMQuotaError,
    LLMResponseValidationError,
)
from app.core.prompt_registry import PromptRegistry
from app.llm.invocation import GeminiInvoker
from app.llm.quota import GeminiQuota, QuotaLedgerBusy, QuotaLimits, quota_day
from app.schemas import LogAnalysisSchema, RootCauseSchema
from app.utils import response_log


class FakeClock:
    def __init__(self):
        self.elapsed = 0.0
        self.epoch = datetime(2026, 12, 28, 18, tzinfo=UTC).timestamp()

    def monotonic(self):
        return self.elapsed

    def wall(self):
        return self.epoch + self.elapsed

    async def sleep(self, seconds):
        self.elapsed += seconds


def sdk_response(
    text='{"investigation_objective": "alert_sufficient", "requested_tools": [], "service_name":"synthetic-checkout"}',
    *,
    usage=None,
):
    return GenerateContentResponse.model_validate(
        {
            "model_version": "gemini-3.1-flash-lite",
            "candidates": [{"content": {"parts": [{"text": text}]}}],
            "usage_metadata": usage,
        }
    )


@pytest.fixture
def harness(tmp_path, monkeypatch):
    clock = FakeClock()
    quota = GeminiQuota(tmp_path / "quota.sqlite3", QuotaLimits(20, 30000, 20))
    invoker = GeminiInvoker(
        quota,
        monotonic_clock=clock.monotonic,
        wall_clock=clock.wall,
        sleep=clock.sleep,
        jitter=lambda: 0.0,
    )
    llm = Mock(
        model="models/gemini-3.1-flash-lite", temperature=0, max_output_tokens=1000
    )
    send = AsyncMock(return_value=sdk_response())
    llm.client.aio.models.generate_content = send
    log = Mock()
    monkeypatch.setattr(response_log.logger, "info", log)
    return invoker, llm, send, clock, log


async def extract(invoker, llm, raw_payload="synthetic input"):
    name = Constants.LOG_ANALYZER_PROMPT
    return await invoker.invoke(
        llm,
        Constants.LOG_ANALYZER_AGENT,
        name,
        LogAnalysisSchema,
        PromptRegistry().get_prompt(name),
        {"raw_payload": raw_payload},
    )


def events(log):
    return [json.loads(call.args[1]) for call in log.call_args_list]


def test_daily_reservation_survives_restart_and_resets_at_pacific_midnight(tmp_path):
    clock = FakeClock().wall()
    reset = quota_day(clock)[1]
    path = tmp_path / "quota.sqlite3"
    limits = QuotaLimits(
        requests_per_minute=5, input_tokens_per_minute=5000, requests_per_day=1
    )

    for now, expected in ((clock, None), (clock + 61, reset), (reset, None)):
        ledger = GeminiQuota(path, limits)
        with ledger.exclusive():
            assert ledger.reserve(now, 1200) == expected

    assert datetime.fromtimestamp(reset, UTC).hour == 8


def test_project_ledger_lock_and_rolling_rate_limits(tmp_path):
    now = FakeClock().wall()
    path = tmp_path / "quota.sqlite3"
    quota = GeminiQuota(path, QuotaLimits(2, 100, 10))
    with quota.exclusive():
        another = GeminiQuota(path, quota.limits)
        with pytest.raises(QuotaLedgerBusy), another.exclusive():
            pytest.fail("two workers acquired the same Gemini project ledger")
        assert quota.reserve(now, 70) is None
        assert quota.reserve(now + 1, 35) == now + 60
        assert quota.reserve(now + 2, 20) is None
        assert quota.reserve(now + 3, 1) == now + 60
        assert quota.reserve(now + 60, 35) is None


async def test_five_attempts_per_job_and_serial_sdk_requests(harness):
    invoker, llm, send, clock, log = harness
    with invoker.job(77):
        for _ in range(5):
            await extract(invoker, llm)
            await clock.sleep(1)
        with pytest.raises(LLMBudgetError, match="attempt limit"):
            await extract(invoker, llm)

    send.assert_awaited()
    assert send.await_count == 5
    assert all(
        call.kwargs["config"].http_options.retry_options.attempts == 1
        for call in send.await_args_list
    )
    assert all(
        call.kwargs["config"].http_options.timeout == 20000
        for call in send.await_args_list
    )
    logged = events(log)
    assert [event["attempt"] for event in logged] == [1, 2, 3, 4, 5, None]
    assert all(event["incident_id"] == 77 for event in logged)
    assert len({event["run_id"] for event in logged}) == 1


async def test_deadline_and_quota_reject_without_provider_call(harness):
    invoker, llm, send, clock, log = harness
    with invoker.job():
        await clock.sleep(90)
        with pytest.raises(LLMBudgetError, match="deadline"):
            await extract(invoker, llm)
    invoker.quota.limits = QuotaLimits(5, 10000, 1)
    with invoker.job():
        await extract(invoker, llm)
    with invoker.job(), pytest.raises(LLMQuotaError) as caught:
        await extract(invoker, llm)

    assert len(send.await_args_list) == 1
    assert caught.value.retry_at == quota_day(clock.wall())[1]
    assert [event["reason"] for event in events(log)] == [
        "job_deadline",
        None,
        "project_quota",
    ]


async def test_unconfigured_and_oversize_inputs_are_rejected_without_reservation(
    harness,
):
    invoker, llm, send, _, log = harness
    invoker.quota.limits = QuotaLimits(0, 0, 0)
    with pytest.raises(LLMBudgetError, match="configured"):
        await extract(invoker, llm)
    invoker.quota.limits = QuotaLimits(10, 8000, 10)
    with pytest.raises(LLMInputError):
        await extract(invoker, llm, "x" * 5000)

    assert not invoker.quota.path.exists()
    send.assert_not_awaited()
    assert [event["attempt"] for event in events(log)] == [None, None]


async def test_one_transient_retry_for_the_entire_job(harness):
    invoker, llm, send, clock, log = harness
    transient = ServerError(
        503,
        {"error": {"message": "PRIVATE-ERROR-CANARY"}},
        httpx.Response(503, headers={"Retry-After": "3"}),
    )
    send.side_effect = [transient, sdk_response(), transient]
    with invoker.job():
        await extract(invoker, llm)
        with pytest.raises(LLMInvocationError, match="temporarily unavailable"):
            await extract(invoker, llm)

    assert clock.elapsed == 3
    assert send.await_count == 3
    logged = events(log)
    assert logged[0]["quota_wait_ms"] == 3000
    assert logged[1]["retry_reason"] == "http_503"
    assert logged[2]["status"] == "provider_error"
    assert "PRIVATE-ERROR-CANARY" not in str(log.call_args_list)


async def test_provider_daily_quota_pauses_other_jobs(harness):
    invoker, llm, send, clock, _ = harness
    send.side_effect = ClientError(
        429,
        {
            "error": {
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{"quotaId": "GenerateRequestsPerDayPerProject"}],
                    },
                    {
                        "@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": "4s",
                    },
                ]
            }
        },
    )
    with pytest.raises(LLMQuotaError) as first:
        await extract(invoker, llm)
    with pytest.raises(LLMQuotaError) as second:
        await extract(invoker, llm)

    assert first.value.retry_at == second.value.retry_at == quota_day(clock.wall())[1]
    send.assert_awaited_once()


async def test_timeout_retries_once_with_the_request_deadline(harness):
    invoker, llm, send, clock, log = harness
    send.side_effect = [httpx.ReadTimeout("synthetic timeout"), sdk_response()]
    with invoker.job():
        await clock.sleep(80)
        await extract(invoker, llm)

    assert send.await_count == 2
    assert [
        call.kwargs["config"].http_options.timeout for call in send.await_args_list
    ] == [
        10000,
        9500,
    ]
    assert events(log)[1]["retry_reason"] == "request_timeout"


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_invalid_provider_requests_do_not_retry(harness, status):
    invoker, llm, send, _, log = harness
    send.side_effect = ClientError(status, {"message": "PRIVATE-PROVIDER-ERROR"})
    with pytest.raises(LLMInvocationError) as caught:
        await extract(invoker, llm)

    assert caught.value.__cause__ is None
    send.assert_awaited_once()
    assert events(log)[0]["reason"] == f"http_{status}"
    assert "PRIVATE-PROVIDER-ERROR" not in str(log.call_args_list)


async def test_parse_failure_records_partial_usage_without_sensitive_content(harness):
    invoker, llm, send, clock, log = harness

    async def malformed(**_kwargs):
        await clock.sleep(0.125)
        return sdk_response(
            '{"occurrence_count":0,"stack_trace":"PRIVATE-STACK-CANARY"}',
            usage={"prompt_token_count": 12, "candidates_token_count": 0},
        )

    send.side_effect = malformed
    with invoker.job(123), pytest.raises(LLMResponseValidationError) as caught:
        await extract(invoker, llm, "PRIVATE-RAW-LOG-CANARY PRIVATE-TOKEN-CANARY")

    send.assert_awaited_once()
    assert caught.value.__cause__ is None
    (event,) = events(log)
    assert event["status"] == "invalid_response"
    assert event["duration_ms"] == 125
    assert event["incident_id"] == 123
    assert event["model_version"] == "gemini-3.1-flash-lite"
    assert event["input_tokens"] == 12
    assert event["output_tokens"] == 0
    assert event["total_tokens"] is None
    assert event["thinking_tokens"] is None
    assert all(len(event[key]) == 64 for key in ("prompt_sha256", "schema_sha256"))
    assert "PRIVATE-" not in str(log.call_args_list)


async def test_serializes_provider_requests_and_releases_lock_after_cancellation(
    harness,
):
    invoker, llm, send, _, log = harness
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def provider(**_kwargs):
        if send.await_count == 1:
            first_entered.set()
            await release_first.wait()
        return sdk_response()

    send.side_effect = provider
    first = asyncio.create_task(extract(invoker, llm))
    await first_entered.wait()
    second = asyncio.create_task(extract(invoker, llm))
    await asyncio.sleep(0)
    assert send.await_count == 1
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert send.await_count == 2
    assert [event["status"] for event in events(log)] == ["cancelled", "success"]
    assert all(event["input_tokens"] is None for event in events(log))


async def test_trims_only_lower_ranked_history_and_keeps_incident_details(harness):
    invoker, llm, send, _, log = harness
    name = Constants.ROOT_CAUSE_PROMPT
    history = ["Closest postmortem\n\nContinuation", "unrelated-" * 450]
    send.return_value = sdk_response(
        '{"diagnosis_status":"insufficient_evidence","unresolved_contradiction":false}'
    )
    await invoker.invoke(
        llm,
        Constants.ROOT_CAUSE_AGENT,
        name,
        RootCauseSchema,
        PromptRegistry().get_prompt(name),
        {
            "service_name": "synthetic-checkout",
            "error_type": "Timeout",
            "stack_trace": "synthetic stack",
            "endpoint": "/cart",
            "occurrence_count": 1,
            "recurrence_count": 2,
            "current_evidence": "synthetic incident evidence",
            "retrieved_context": "\n\n".join(history),
        },
        history_blocks=history,
    )
    sent = send.call_args.kwargs["contents"]
    assert "synthetic-checkout" in sent and "Recurrence count: 2" in sent
    assert history[0] in sent and history[1] not in sent
    assert events(log)[0]["truncated_history"] is True
