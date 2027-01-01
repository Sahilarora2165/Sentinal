import asyncio
import json
import math
import re
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from functools import cache
from hashlib import sha256
from random import uniform
from time import monotonic, time
from typing import Any, NotRequired, Protocol, TypedDict, TypeVar
from uuid import uuid4

import httpx
from google.genai.errors import APIError
from google.genai.types import (
    GenerateContentConfig,
    GenerateContentResponse,
    HttpOptions,
    HttpRetryOptions,
)
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, ValidationError

from app.core.constant import Constants
from app.core.exception import (
    LLMBudgetError,
    LLMInputError,
    LLMInvocationError,
    LLMQuotaError,
    LLMResponseValidationError,
    LLMTransientError,
)
from app.core.redaction import redact_text
from app.core.settings import settings
from app.llm.llm_provider import GeminiModel
from app.llm.quota import GeminiQuota, QuotaLedgerBusy, QuotaLimits, quota_day
from app.utils.response_log import GeminiEvent, log_gemini_event

Schema = TypeVar("Schema", bound=BaseModel)
MAX_JOB_ATTEMPTS = 5
# Diagnosis and triage must still fit after any optional planning attempt.
FINAL_CALLS = 2
MAX_INPUT_TOKENS = 4096
REQUEST_DEADLINE = 20.0
JOB_DEADLINE = 90.0


class GeminiStageCheckpoint(TypedDict):
    stage: str
    signature: str
    output: dict[str, Any]
    recurrence_count: NotRequired[int]
    investigation: NotRequired[dict[str, Any]]


class GeminiJobJournal(Protocol):
    checkpoints: list[GeminiStageCheckpoint]

    async def reserve_attempt(self, retry_used: bool) -> None: ...

    async def save_stage(self, checkpoint: GeminiStageCheckpoint) -> None: ...

    async def save_investigation(self, progress: dict[str, Any]) -> None: ...


@dataclass
class _Job:
    run_id: str
    incident_id: int | None
    started_at: float
    max_attempts: int
    attempts: int = 0
    retry_used: bool = False
    resume_retry_reason: str | None = None
    journal: GeminiJobJournal | None = None
    stage_index: int = 0


@dataclass(frozen=True)
class _Request:
    system: str
    human: str
    schema: dict[str, Any]


class _TransientFailure(Exception):
    def __init__(
        self,
        reason: str,
        retry_at: float,
        public_error: LLMInvocationError | LLMQuotaError,
    ):
        self.reason = reason
        self.retry_at = retry_at
        self.public_error = public_error


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def _retry_delay(error: APIError, now: float) -> tuple[float, bool]:
    """Extract provider retry guidance without retaining any error text."""
    delay = 0.0
    daily = False
    headers = getattr(error.response, "headers", None) or {}
    value = headers.get("Retry-After")
    if value:
        try:
            delay = float(value)
        except ValueError:
            try:
                delay = parsedate_to_datetime(value).timestamp() - now
            except (ValueError, OverflowError):
                pass

    data = error.details
    if isinstance(data, dict):
        details = data.get("error", data)
        if not isinstance(details, dict):
            details = {}
        items = details.get("details")
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("@type") == "type.googleapis.com/google.rpc.RetryInfo":
                retry_delay = item.get("retryDelay")
                if isinstance(retry_delay, str) and retry_delay.endswith("s"):
                    try:
                        seconds = float(retry_delay[:-1])
                        if math.isfinite(seconds):
                            delay = max(delay, seconds)
                    except ValueError:
                        pass
            if item.get("@type") == "type.googleapis.com/google.rpc.QuotaFailure":
                violations = item.get("violations")
                for violation in violations if isinstance(violations, list) else []:
                    if isinstance(violation, dict):
                        quota_id = str(violation.get("quotaId", "")).casefold()
                        daily |= "perday" in quota_id or "per_day" in quota_id
    return (max(delay, 0.0) if math.isfinite(delay) else 0.0), daily


class GeminiInvoker:
    """Own provider attempts and quotas for the process's incident analysis jobs."""

    def __init__(
        self,
        quota: GeminiQuota,
        *,
        monotonic_clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], float] = time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = lambda: uniform(0, 0.25),
        before_request: Callable[[GeminiEvent], None] | None = None,
        event_sink: Callable[[GeminiEvent], None] | None = None,
    ):
        self.quota = quota
        self._monotonic = monotonic_clock
        self._wall = wall_clock
        self._sleep = sleep
        self._jitter = jitter
        self._before_request = before_request
        self._event_sink = event_sink
        self._serial = asyncio.Lock()
        self._job = ContextVar[_Job | None]("gemini_job", default=None)

    def _new_job(self, incident_id: int | None, max_attempts: int) -> _Job:
        return _Job(uuid4().hex, incident_id, self._monotonic(), max_attempts)

    @contextmanager
    def job(
        self,
        incident_id: int | None = None,
        *,
        max_attempts: int = MAX_JOB_ATTEMPTS,
        prior_attempts: int = 0,
        retry_used: bool = False,
        resume_retry_reason: str | None = None,
        journal: GeminiJobJournal | None = None,
    ) -> Iterator[None]:
        state = self._new_job(incident_id, min(max_attempts, MAX_JOB_ATTEMPTS))
        state.attempts = prior_attempts
        state.retry_used = retry_used
        state.resume_retry_reason = resume_retry_reason
        state.journal = journal
        token = self._job.set(state)
        try:
            yield
            if journal is not None and state.stage_index != len(journal.checkpoints):
                raise LLMResponseValidationError(
                    "Saved analysis stages were not replayed"
                )
        finally:
            self._job.reset(token)

    @property
    def current_journal(self) -> GeminiJobJournal | None:
        job = (_invoker_override.get() or self)._job.get()
        return job.journal if job else None

    def can_plan_follow_up(self) -> bool:
        job = (_invoker_override.get() or self)._job.get()
        if job is None:
            return False
        if job.journal and job.stage_index < len(job.journal.checkpoints):
            # A confirmed planner response replays even when no attempts remain.
            return (
                job.journal.checkpoints[job.stage_index].get("stage")
                == Constants.FOLLOW_UP_AGENT
            )
        return job.max_attempts - job.attempts > FINAL_CALLS

    def _remaining(self, job: _Job) -> float:
        return JOB_DEADLINE - (self._monotonic() - job.started_at)

    async def invoke(
        self,
        llm: GeminiModel,
        stage: str,
        prompt_id: str,
        schema: type[Schema],
        template: ChatPromptTemplate,
        inputs: dict[str, Any],
        *,
        history_blocks: list[str] | None = None,
    ) -> Schema:
        override = _invoker_override.get()
        if override is not None and override is not self:
            return await override.invoke(
                llm,
                stage,
                prompt_id,
                schema,
                template,
                inputs,
                history_blocks=history_blocks,
            )
        job = self._job.get() or self._new_job(None, MAX_JOB_ATTEMPTS)
        schema_json = schema.model_json_schema()
        serialized_schema = _json(schema_json)
        inputs = {
            name: redact_text(value) if isinstance(value, str) else value
            for name, value in inputs.items()
        }
        if history_blocks:
            history_blocks = [redact_text(block) for block in history_blocks]
        system, human = (
            str(message.text) for message in template.format_messages(**inputs)
        )
        # Count UTF-8 bytes conservatively, allowing room for role and schema framing.
        framing = len(system.encode()) + len(serialized_schema.encode()) + 64
        estimate = framing + len(human.encode())
        input_cap = min(
            MAX_INPUT_TOKENS,
            self.quota.limits.input_tokens_per_minute or MAX_INPUT_TOKENS,
        )
        # Drop the lowest-ranked whole postmortems, keeping the closest match.
        included = len(history_blocks or [])
        while history_blocks and included > 1 and estimate > input_cap:
            included -= 1
            trimmed = {
                **inputs,
                "retrieved_context": "\n\n".join(history_blocks[:included]),
            }
            human = str(template.format_messages(**trimmed)[1].text)
            estimate = framing + len(human.encode())
        truncated = included < len(history_blocks or [])

        event = GeminiEvent(
            run_id=job.run_id,
            incident_id=job.incident_id,
            stage=stage,
            model=llm.model,
            temperature=llm.temperature,
            prompt_id=prompt_id,
            prompt_sha256=_digest(_json(template.model_dump(mode="json"))),
            schema_sha256=_digest(serialized_schema),
            estimated_input_tokens=estimate,
            truncated_history=truncated,
        )
        journal = job.journal
        signature = ""
        if journal is not None:
            signature = _digest(
                _json(
                    [
                        stage,
                        llm.model,
                        llm.temperature,
                        llm.max_output_tokens,
                        event.prompt_sha256,
                        event.schema_sha256,
                        system,
                        human,
                    ]
                )
            )
            if job.stage_index < len(journal.checkpoints):
                saved = journal.checkpoints[job.stage_index]
                if saved["signature"] != signature:
                    raise LLMResponseValidationError(
                        "Saved analysis stage inputs changed"
                    )
                try:
                    response = schema.model_validate(saved["output"])
                except ValidationError:
                    raise LLMResponseValidationError(
                        "Saved analysis stage is invalid"
                    ) from None
                job.stage_index += 1
                return response

        if not self.quota.limits.configured:
            self._record(replace(event, reason="quota_unconfigured"), job)
            raise LLMBudgetError("Gemini request and token budgets must be configured")
        if estimate > input_cap:
            self._record(replace(event, reason="input_budget"), job)
            raise LLMInputError()

        request = _Request(system, human, schema_json)
        retry_reason, job.resume_retry_reason = job.resume_retry_reason, None
        while True:
            try:
                response = await self._attempt(
                    llm, request, schema, job, replace(event, retry_reason=retry_reason)
                )
            except LLMQuotaError as pause:
                pause.retry_pending = retry_reason is not None
                raise
            except _TransientFailure as failure:
                wait = max(0.0, failure.retry_at - self._wall())
                if (
                    job.retry_used
                    or (
                        stage == Constants.FOLLOW_UP_AGENT
                        and not self.can_plan_follow_up()
                    )
                    or job.attempts >= job.max_attempts
                    or wait >= self._remaining(job)
                ):
                    raise failure.public_error from None
                job.retry_used = True
                retry_reason = failure.reason
                await self._sleep(wait)
            else:
                if journal is not None:
                    output = {
                        key: redact_text(value) if isinstance(value, str) else value
                        for key, value in response.model_dump(mode="json").items()
                    }
                    response = schema.model_validate(output)
                    checkpoint: GeminiStageCheckpoint = {
                        "stage": stage,
                        "signature": signature,
                        "output": output,
                    }
                    recurrence_count = inputs.get("recurrence_count")
                    if stage == Constants.ROOT_CAUSE_AGENT and isinstance(
                        recurrence_count, int
                    ):
                        checkpoint["recurrence_count"] = recurrence_count
                    await journal.save_stage(checkpoint)
                    job.stage_index += 1
                return response

    async def _attempt(
        self,
        llm: GeminiModel,
        request: _Request,
        schema: type[Schema],
        job: _Job,
        event: GeminiEvent,
    ) -> Schema:
        if job.attempts >= job.max_attempts:
            self._record(replace(event, reason="attempt_budget"), job)
            raise LLMBudgetError("Gemini job attempt limit reached")
        try:
            await asyncio.wait_for(self._serial.acquire(), self._remaining(job))
        except TimeoutError:
            self._record(replace(event, reason="job_deadline"), job)
            raise LLMBudgetError("Gemini job deadline reached") from None

        try:
            if job.attempts >= job.max_attempts or self._remaining(job) <= 0:
                self._record(replace(event, reason="job_budget"), job)
                raise LLMBudgetError("Gemini job budget exhausted")
            with self.quota.exclusive():
                retry_at = self.quota.reserve(
                    self._wall(), event.estimated_input_tokens
                )
                if retry_at is not None:
                    event.reason = "project_quota"
                    event.quota_wait_ms = round(
                        max(0.0, retry_at - self._wall()) * 1000
                    )
                    self._record(event, job)
                    raise LLMQuotaError(retry_at)

                if job.journal is not None:
                    await job.journal.reserve_attempt(job.retry_used)

                job.attempts += 1
                event.attempt = job.attempts
                if self._before_request is not None:
                    self._before_request(event)
                return await self._perform(llm, request, schema, job, event)
        except QuotaLedgerBusy:
            self._record(replace(event, reason="project_busy", quota_wait_ms=1000), job)
            raise LLMQuotaError(self._wall() + 1) from None
        except (OSError, sqlite3.Error):
            self._record(
                replace(
                    event,
                    attempt=None,
                    status="blocked",
                    reason="quota_ledger_unavailable",
                ),
                job,
            )
            raise LLMBudgetError("Gemini budget ledger is unavailable") from None
        finally:
            self._serial.release()

    async def _perform(
        self,
        llm: GeminiModel,
        request: _Request,
        schema: type[Schema],
        job: _Job,
        event: GeminiEvent,
    ) -> Schema:
        started = self._monotonic()
        timeout = min(REQUEST_DEADLINE, self._remaining(job))
        raw = None
        try:
            if timeout <= 0:
                raise TimeoutError
            async with asyncio.timeout(timeout):
                raw = await llm.client.aio.models.generate_content(
                    model=llm.model,
                    contents=request.human,
                    config=GenerateContentConfig(
                        system_instruction=request.system,
                        response_mime_type="application/json",
                        response_json_schema=request.schema,
                        temperature=llm.temperature,
                        max_output_tokens=llm.max_output_tokens,
                        http_options=HttpOptions(
                            timeout=max(1, int(timeout * 1000)),
                            retry_options=HttpRetryOptions(attempts=1),
                        ),
                    ),
                )
            parsed = schema.model_validate_json(raw.text or "")
            event.status = "success"
            return parsed
        except ValidationError:
            event.status = "invalid_response"
            event.reason = "schema_validation"
            if event.stage == Constants.LOG_ANALYZER_AGENT and raw is not None:
                event.record_rejected_plan(raw.text or "")
            raise LLMResponseValidationError() from None
        except (TimeoutError, httpx.TimeoutException):
            event.status = "provider_error"
            event.reason = "request_timeout"
            delay = 0.5 + self._jitter()
            raise _TransientFailure(
                "request_timeout",
                self._wall() + delay,
                LLMTransientError("Gemini request timed out"),
            ) from None
        except APIError as error:
            event.status = "provider_error"
            event.reason = f"http_{error.code}"
            if error.code not in (429, 503):
                raise LLMInvocationError("Gemini rejected the request") from None

            now = self._wall()
            delay, daily = _retry_delay(error, now)
            retry_at = now + max(0.5, delay) + self._jitter()
            if daily:
                retry_at = max(retry_at, quota_day(now)[1])
            self.quota.defer_until(retry_at)
            event.quota_wait_ms = round((retry_at - now) * 1000)
            public_error = (
                LLMQuotaError(retry_at, provider_attempt=True)
                if error.code == 429
                else LLMTransientError("Gemini is temporarily unavailable")
            )
            raise _TransientFailure(event.reason, retry_at, public_error) from None
        except asyncio.CancelledError:
            event.status = "cancelled"
            raise
        except Exception:  # noqa: BLE001 - Keep transport details out of application errors.
            event.status = "provider_error"
            event.reason = "transport_error"
            raise LLMInvocationError("Gemini request failed") from None
        finally:
            self._usage(event, raw)
            event.duration_ms = round((self._monotonic() - started) * 1000)
            self._record(event, job)

    def _record(self, event: GeminiEvent, job: _Job) -> None:
        event.job_elapsed_ms = round((self._monotonic() - job.started_at) * 1000)
        log_gemini_event(event)
        if self._event_sink is not None:
            self._event_sink(event)

    @staticmethod
    def _usage(event: GeminiEvent, raw: GenerateContentResponse | None) -> None:
        if raw is None:
            return
        if raw.model_version and re.fullmatch(
            r"gemini-[\w.-]{1,80}", raw.model_version
        ):
            event.model_version = raw.model_version
        usage = raw.usage_metadata
        if usage is not None:
            event.input_tokens = usage.prompt_token_count
            event.output_tokens = usage.candidates_token_count
            event.thinking_tokens = usage.thoughts_token_count
            event.total_tokens = usage.total_token_count


_invoker_override = ContextVar[GeminiInvoker | None](
    "gemini_invoker_override", default=None
)


@contextmanager
def use_gemini_invoker(invoker: GeminiInvoker) -> Iterator[None]:
    token = _invoker_override.set(invoker)
    try:
        yield
    finally:
        _invoker_override.reset(token)


@cache
def get_gemini_invoker() -> GeminiInvoker:
    return GeminiInvoker(
        GeminiQuota(
            settings.gemini_budget_path,
            QuotaLimits(
                requests_per_minute=settings.gemini_requests_per_minute,
                input_tokens_per_minute=settings.gemini_input_tokens_per_minute,
                requests_per_day=settings.gemini_requests_per_day,
            ),
        )
    )
