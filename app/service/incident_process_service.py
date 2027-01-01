import asyncio
from datetime import datetime
from typing import Any, Dict, cast

from langsmith import traceable, tracing_context
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agentic_workflow.graph.incident_graph import get_incident_graph
from app.agentic_workflow.state.incident_state import IncidentState
from app.core.exception import (
    AnalysisTimeout,
    DatabaseException,
    DuplicateResourceException,
    NotFoundException,
)
from app.core.logger import logger
from app.core.redaction import redact_text
from app.interface.incident_process_interface import IIncidentProcessInterface
from app.llm.invocation import (
    JOB_DEADLINE,
    GeminiInvoker,
    GeminiJobJournal,
    get_gemini_invoker,
    use_gemini_invoker,
)
from app.models.agent_finding import AgentFinding
from app.models.parsed_incident import ParsedIncident
from app.models.raw_incident import RawIncident
from app.utils.fingerprint import compute_fingerprint
from mcp_servers.investigation.server import InvestigationInput


class IncidentProcessService:
    def __init__(self, repository: IIncidentProcessInterface, db: AsyncSession):
        self.repository = repository
        self.db = db

    async def get_job_status(
        self, incident_id: int, *, enqueue: bool = False
    ) -> tuple[str, int | None]:
        try:
            job = await self.repository.get_job_status(incident_id, enqueue=enqueue)
        except SQLAlchemyError as e:
            raise DatabaseException(message="Failed to access incident queue") from e
        if job is None:
            raise NotFoundException(message="Raw incident not found")
        return job

    async def retry_failed_job(self, incident_id: int) -> None:
        try:
            retried = await self.repository.retry_failed_job(incident_id)
        except SQLAlchemyError as e:
            raise DatabaseException(message="Failed to retry incident job") from e
        if retried is None:
            raise NotFoundException(message="Raw incident not found")
        if not retried:
            raise DuplicateResourceException(
                message="Incident is not eligible for retry"
            )

    @traceable(
        name="process_incident_pipeline",
        process_inputs=lambda _: {},
        process_outputs=lambda _: {},
    )
    async def process_incident(
        self, raw: RawIncident
    ) -> tuple[ParsedIncident, Dict[str, Any]]:
        try:
            parsed, findings, state = await analyze_incident(
                raw.id, raw.raw_payload, self.db
            )
            saved = await self.repository.save_processed_incident(raw, parsed, findings)
            return saved, state
        except Exception as e:
            try:
                await self.repository.rollback()
            except Exception:  # noqa: BLE001 - Preserve the original failure.
                logger.error("Failed to roll back incident processing")
            if isinstance(e, SQLAlchemyError):
                raise DatabaseException(
                    message="Failed to save processed incident"
                ) from e
            raise


async def analyze_incident(
    incident_id: int,
    raw_payload: str,
    database: AsyncSession | async_sessionmaker[AsyncSession],
    *,
    investigation: InvestigationInput | None = None,
    invoker: GeminiInvoker | None = None,
    journal: GeminiJobJournal | None = None,
    prior_attempts: int = 0,
    retry_used: bool = False,
) -> tuple[ParsedIncident, list[AgentFinding], Dict[str, Any]]:
    # A completed root-cause stage replays with the prior count it actually saw.
    saved_count = next(
        (
            count
            for checkpoint in (journal.checkpoints if journal is not None else [])
            if (count := checkpoint.get("recurrence_count")) is not None
        ),
        None,
    )
    initial_state = cast(
        IncidentState,
        dict.fromkeys(IncidentState.__annotations__)
        | {
            "raw_incident_id": incident_id,
            "raw_payload": redact_text(raw_payload),
            "recurrence_count": saved_count,
        },
    )
    invoker = invoker if invoker is not None else get_gemini_invoker()
    try:
        async with asyncio.timeout(JOB_DEADLINE):
            with (
                use_gemini_invoker(invoker),
                invoker.job(
                    incident_id,
                    prior_attempts=prior_attempts,
                    retry_used=retry_used,
                    journal=journal,
                ),
                tracing_context(enabled=False),
            ):
                final_state = await get_incident_graph().ainvoke(
                    initial_state,
                    config={
                        "configurable": {
                            "db": database,
                            "read_recurrence": True,
                            "investigation": investigation,
                        }
                    },
                )
    except TimeoutError:
        raise AnalysisTimeout("Incident analysis deadline reached") from None
    parsed = _build_parsed_incident(incident_id, final_state)
    findings = _build_findings(incident_id, final_state)
    return parsed, findings, final_state


def _build_parsed_incident(incident_id: int, final_state: Dict[str, Any]):
    fingerprint = compute_fingerprint(
        final_state.get("service_name"),
        final_state.get("error_type"),
        final_state.get("endpoint"),
    )
    parsed = ParsedIncident(
        raw_incident_id=incident_id,
        service_name=final_state.get("service_name"),
        environment=final_state.get("environment"),
        error_type=final_state.get("error_type"),
        stack_trace=final_state.get("stack_trace"),
        endpoint=final_state.get("endpoint"),
        occurrence_count=final_state.get("occurrence_count"),
        occurred_at=_parse_occurred_at(final_state.get("occurred_at")),
        fingerprint=fingerprint,
    )
    return parsed


def _build_findings(incident_id: int, final_state: Dict[str, Any]):
    agent_specs = [
        (
            "root_cause",
            [
                "diagnosis_status",
                "cause_code",
                "root_cause_hypothesis",
                "citations",
                "cited_evidence_ids",
                "evidence_checks",
                "next_check",
                "historical_postmortems",
                "investigation_objective",
                "investigation_route",
                "requested_tools",
                "rejected_tools",
                "executed_tools",
                "evidence_ids",
                "tool_statuses",
                "follow_up_reason",
                "stop_reason",
            ],
            "root_cause_confidence",
        ),
        (
            "severity",
            ["impact", "service_criticality", "severity_level", "severity_reasoning"],
            "severity_confidence",
        ),
        (
            "remediation",
            [
                "recommendation",
                "verification_step",
                "suggested_fix",
                "github_issue_title",
                "github_issue_body",
            ],
            "fix_confidence",
        ),
    ]
    final_state = {
        **final_state,
        "citations": [
            c.model_dump(mode="json") for c in final_state.get("citations", [])
        ],
    }
    return [
        AgentFinding(
            raw_incident_id=incident_id,
            agent_name=name,
            output={k: final_state.get(k) for k in keys},
            confidence=final_state.get(conf_key),
        )
        for name, keys, conf_key in agent_specs
    ]


def _parse_occurred_at(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        return None

    normalized_value = value.strip()
    if normalized_value.endswith("Z"):
        normalized_value = f"{normalized_value[:-1]}+00:00"

    try:
        return datetime.fromisoformat(normalized_value)
    except ValueError:
        return None
