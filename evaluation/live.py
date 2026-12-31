"""Opt-in Gemini adapter for Sentinel's four-stage analysis graph."""

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any, Literal, cast

from langchain_core.prompts import ChatPromptTemplate
from langsmith import tracing_context
from pydantic import ValidationError
from sqlalchemy import String, select, text
from sqlalchemy import cast as sql_cast
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agentic_workflow.graph.incident_graph import get_incident_graph
from app.agentic_workflow.state.incident_state import IncidentState
from app.core.exception import (
    LLMQuotaError,
    LLMResponseValidationError,
    SentinelException,
)
from app.core.settings import settings
from app.llm.invocation import (
    JOB_DEADLINE,
    MAX_JOB_ATTEMPTS,
    GeminiInvoker,
    Schema,
    use_gemini_invoker,
)
from app.llm.llm_provider import GeminiModel
from app.llm.quota import GeminiQuota, QuotaLimits
from app.models.postmortem import Postmortem
from app.schemas import (
    LogAnalysisSchema,
    RemediationSchema,
    RootCauseSchema,
    SeveritySchema,
)
from app.utils.response_log import GeminiEvent
from evaluation.capture import (
    CaptureError,
    CaseJournal,
    StageCheckpoint,
    digest_json,
    exclusive,
)
from evaluation.case_contract import Alert
from evaluation.run_contract import AttemptRecord, FailureStatus, Prediction, TokenUsage
from evaluation.runner import (
    Dataset,
    ProviderFailure,
    QuotaPause,
    RunProgress,
    build_manifest,
    run_cases,
)


class CapturedGemini(GeminiInvoker):
    def __init__(self, quota: GeminiQuota, journal: CaseJournal):
        super().__init__(
            quota,
            before_request=self._reserve,
            event_sink=self._record_attempt,
            sleep=self._wait,
        )
        self.journal = journal
        self.stage_index = 0

    def _reserve(self, event: GeminiEvent) -> None:
        assert event.attempt is not None
        self.journal.begin_attempt(
            AttemptRecord(
                attempt=event.attempt,
                stage=event.stage,
                started_at=datetime.now(UTC),
                duration_ms=0,
                status="cancelled",
                prompt_id=event.prompt_id,
                prompt_sha256=event.prompt_sha256,
                schema_sha256=event.schema_sha256,
                retry_reason=event.retry_reason,
            )
        )

    def _record_attempt(self, event: GeminiEvent) -> None:
        if event.attempt is None:
            return
        status: FailureStatus | Literal["success"]
        if event.reason == "http_429":
            status = "quota_paused"
        elif event.reason == "request_timeout":
            status = "timeout"
        elif event.status in (
            "success",
            "cancelled",
            "invalid_response",
            "provider_error",
        ):
            status = event.status
        else:
            raise CaptureError("Unrecognized Gemini attempt status")
        usage = TokenUsage(
            input_tokens=event.input_tokens,
            output_tokens=event.output_tokens,
            thinking_tokens=event.thinking_tokens,
            total_tokens=event.total_tokens,
        )
        attempt = self.journal.checkpoint.attempts[-1]
        self.journal.finish_attempt(
            attempt.model_copy(
                update={
                    "status": status,
                    "duration_ms": event.duration_ms or 0,
                    "model_version": event.model_version,
                    "usage": usage
                    if any(value is not None for value in usage.model_dump().values())
                    else None,
                }
            )
        )

    async def _wait(self, delay: float) -> None:
        started = monotonic()
        try:
            await asyncio.sleep(delay)
        finally:
            self.journal.save(
                quota_wait_ms=self.journal.checkpoint.quota_wait_ms
                + round((monotonic() - started) * 1000)
            )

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
        fingerprint = digest_json([stage, prompt_id, inputs, history_blocks])
        stages = self.journal.checkpoint.stages
        if self.stage_index < len(stages):
            saved = stages[self.stage_index]
            if saved.input_sha256 != fingerprint:
                raise CaptureError("Stage inputs changed since the previous execution")
            try:
                response = schema.model_validate(saved.output)
            except ValidationError:
                raise CaptureError("Saved stage output failed validation") from None
        else:
            response = await super().invoke(
                llm,
                stage,
                prompt_id,
                schema,
                template,
                inputs,
                history_blocks=history_blocks,
            )
            self.journal.save(
                stages=(
                    *stages,
                    StageCheckpoint(
                        input_sha256=fingerprint,
                        output=response.model_dump(mode="json"),
                    ),
                )
            )
        self.stage_index += 1
        return response


def seed_inventory(root: Path) -> dict[tuple[str, str, str], str | None]:
    return {
        (row["service_name"], row["error_type"], row["summary"]): row.get(
            "verified_resolution"
        )
        for path in (
            root / "postmortems.json",
            root / "evaluation" / "development" / "postmortems.json",
        )
        for row in json.loads(path.read_bytes())
    }


async def snapshot(
    db: AsyncSession, allowed: dict[tuple[str, str, str], str | None]
) -> str:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    rows = (
        await db.execute(
            select(
                Postmortem.id,
                Postmortem.service_name,
                Postmortem.error_type,
                Postmortem.summary,
                Postmortem.verified_resolution,
                sql_cast(Postmortem.embedding, String),
            ).order_by(Postmortem.id)
        )
    ).all()
    history = {
        (service, error, summary): resolution
        for _, service, error, summary, resolution, _ in rows
    }
    if (
        not history
        or len(history) != len(rows)
        or any(
            key not in allowed or resolution != allowed[key]
            for key, resolution in history.items()
        )
    ):
        raise CaptureError(
            "Evaluation database must contain distinct synthetic postmortems with matching seed metadata"
        )
    # Keep the corpus digest comparable to the frozen baseline. The additional
    # resolution metadata is checked against the curated seed before each case.
    return digest_json(
        [
            (postmortem_id, service, error, summary, embedding)
            for postmortem_id, service, error, summary, _, embedding in rows
        ]
    )


async def analyze(
    alert: Alert,
    journal: CaseJournal,
    db: AsyncSession,
    quota: GeminiQuota,
) -> Prediction:
    initial = cast(
        IncidentState,
        dict.fromkeys(IncidentState.__annotations__)
        | {
            "raw_incident_id": journal.manifest.case_ids.index(alert.case_id) + 1,
            "raw_payload": alert.model_dump_json(),
        },
    )
    invoker = CapturedGemini(quota, journal)
    attempts = journal.checkpoint.attempts
    used_retry = any(attempt.retry_reason is not None for attempt in attempts)
    resume_reason = None
    if journal.checkpoint.pause is not None and attempts:
        resume_reason = {
            "quota_paused": "http_429",
            "timeout": "request_timeout",
            "provider_error": "provider_interruption",
        }.get(attempts[-1].status)
        if resume_reason is not None and used_retry:
            return Prediction(
                case_id=alert.case_id,
                status="provider_error",
                failure_code="provider_retry_exhausted",
            )
    max_attempts = MAX_JOB_ATTEMPTS
    if (remaining := journal.attempts_left) is not None:
        max_attempts = min(max_attempts, len(attempts) + remaining)
    try:
        async with asyncio.timeout(JOB_DEADLINE):
            with (
                use_gemini_invoker(invoker),
                invoker.job(
                    initial["raw_incident_id"],
                    max_attempts=max_attempts,
                    prior_attempts=len(attempts),
                    retry_used=used_retry or resume_reason is not None,
                    resume_retry_reason=resume_reason,
                ),
                tracing_context(enabled=False),
            ):
                state = cast(
                    IncidentState,
                    await get_incident_graph().ainvoke(
                        initial, config={"configurable": {"db": db}}
                    ),
                )
    except LLMQuotaError as error:
        raise QuotaPause(datetime.fromtimestamp(error.retry_at, UTC)) from None
    except LLMResponseValidationError:
        raise ValueError("Gemini returned an invalid structured response") from None
    except SentinelException as error:
        if isinstance(error.__cause__, CaptureError):
            raise error.__cause__ from None
        raise ProviderFailure() from None
    if invoker.stage_index != len(journal.checkpoint.stages):
        raise CaptureError("Graph stopped before replaying the captured stages")
    abstained = state["diagnosis_status"] == "insufficient_evidence"
    alert_id = f"alert-{initial['raw_incident_id']}"
    return Prediction(
        case_id=alert.case_id,
        status=state["diagnosis_status"],
        severity=state["severity_level"],
        cause_code=state["cause_code"],
        evidence_ids=tuple(
            alert.case_id if key == alert_id else key
            for key in state["cited_evidence_ids"]
        ),
        hypothesis=None if abstained else state["root_cause_hypothesis"],
        abstention_reason=state["root_cause_hypothesis"] if abstained else None,
        recommendation=state["next_check"] if abstained else state["suggested_fix"],
    )


async def run_live(
    root: Path, output: Path, dataset: Dataset, run_id: str, budget: int
) -> RunProgress:
    limits = QuotaLimits(
        requests_per_minute=settings.gemini_requests_per_minute,
        input_tokens_per_minute=settings.gemini_input_tokens_per_minute,
        requests_per_day=settings.gemini_requests_per_day,
    )
    if not limits.configured or not settings.google_api_key.strip():
        raise CaptureError(
            "Live evaluation requires a Gemini key and positive request and token limits"
        )
    url = os.environ.get("EVALUATION_DATABASE_URL", "")
    try:
        db_url = make_url(url)
    except ArgumentError:
        raise CaptureError(
            "Set EVALUATION_DATABASE_URL to the isolated PostgreSQL seed database"
        ) from None
    if db_url.get_backend_name() not in ("postgres", "postgresql"):
        raise CaptureError("Evaluation database must be PostgreSQL")

    quota = GeminiQuota(settings.gemini_budget_path, limits)
    quota.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    engine = create_async_engine(db_url.set(drivername="postgresql+asyncpg"))
    sessions = async_sessionmaker(engine)
    allowed = seed_inventory(root)
    try:
        with exclusive(quota.path.with_suffix(".evaluation.lock")):
            async with sessions() as db:
                seed_sha256 = await snapshot(db, allowed)
            manifest = build_manifest(
                root,
                dataset,
                run_id=run_id,
                model=settings.gemini_model,
                budget=budget,
                quota_limits=(
                    limits.requests_per_minute,
                    limits.input_tokens_per_minute,
                    limits.requests_per_day,
                ),
                seed_sha256=seed_sha256,
                schema_sha256=digest_json(
                    [
                        schema.model_json_schema()
                        for schema in (
                            LogAnalysisSchema,
                            RootCauseSchema,
                            SeveritySchema,
                            RemediationSchema,
                            Prediction,
                        )
                    ]
                ),
            )

            async def infer(alert: Alert, journal: CaseJournal) -> Prediction:
                async with sessions() as db:
                    if await snapshot(db, allowed) != manifest.seed_sha256:
                        raise CaptureError(
                            "Database seed changed during the evaluation"
                        )
                    return await analyze(alert, journal, db, quota)

            return await run_cases(dataset, manifest, infer, output)
    except SQLAlchemyError:
        raise CaptureError("Could not read the isolated evaluation database") from None
    finally:
        await engine.dispose()
