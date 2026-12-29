import asyncio
from datetime import datetime
from typing import Any, Dict, cast

from langsmith import traceable, tracing_context
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agentic_workflow.graph.incident_graph import get_incident_graph
from app.agentic_workflow.state.incident_state import IncidentState
from app.core.exception import (
    DatabaseException,
    DuplicateResourceException,
    LLMBudgetError,
    NotFoundException,
)
from app.core.logger import logger
from app.core.redaction import redact_text
from app.interface.incident_process_interface import IIncidentProcessInterface
from app.llm.invocation import JOB_DEADLINE, get_gemini_invoker
from app.models.agent_finding import AgentFinding
from app.models.parsed_incident import ParsedIncident
from app.models.raw_incident import RawIncident
from app.utils.fingerprint import compute_fingerprint


class IncidentProcessService:
    def __init__(self, repository: IIncidentProcessInterface, db: AsyncSession):
        self.repository = repository
        self.db = db

    async def get_raw_incident_by_id(self, incident_id: int) -> RawIncident:
        raw = await self.repository.get_raw_by_id(incident_id)
        if not raw:
            raise NotFoundException(
                message="Raw incident not found",
                details=f"No incident with id {incident_id}",
            )
        return raw

    async def ensure_not_already_processed(self, incident_id: int) -> None:
        existing = await self.repository.get_parsed_by_raw_id(incident_id)
        if existing:
            raise DuplicateResourceException(
                message="This incident has already been processed",
                details=f"Parsed incident already exists for raw_incident_id {incident_id}",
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
            initial_state = await self._build_initial(raw)
            try:
                async with asyncio.timeout(JOB_DEADLINE):
                    with (
                        get_gemini_invoker().job(raw.id),
                        tracing_context(enabled=False),
                    ):
                        final_state = await get_incident_graph().ainvoke(  # type: ignore
                            initial_state, config={"configurable": {"db": self.db}}
                        )
            except TimeoutError:
                raise LLMBudgetError("Incident analysis deadline reached") from None

            parsed = await self._build_parsed_incident(raw, final_state)
            findings = await self._build_findings(raw, final_state)

            saved = await self.repository.save_processed_incident(raw, parsed, findings)
            return saved, final_state

        except Exception as e:
            try:
                await self.repository.rollback()
            except Exception:  # noqa: BLE001 - Preserve the original failure.
                logger.error("Failed to roll back incident processing")

            if isinstance(e, SQLAlchemyError):
                raise DatabaseException(
                    message="Failed to save processed incident",
                    details=str(e),
                ) from e
            raise

    async def _build_parsed_incident(
        self, raw: RawIncident, final_state: Dict[str, Any]
    ):
        fingerprint = compute_fingerprint(
            final_state.get("service_name"),
            final_state.get("error_type"),
            final_state.get("endpoint"),
        )
        parsed = ParsedIncident(
            raw_incident_id=raw.id,
            service_name=final_state.get("service_name"),
            error_type=final_state.get("error_type"),
            stack_trace=final_state.get("stack_trace"),
            endpoint=final_state.get("endpoint"),
            occurrence_count=final_state.get("occurrence_count"),
            occurred_at=self._parse_occurred_at(final_state.get("occurred_at")),
            fingerprint=fingerprint,
        )
        return parsed

    async def _build_findings(self, raw: RawIncident, final_state: Dict[str, Any]):
        agent_specs = [
            ("root_cause", ["root_cause_hypothesis"], "root_cause_confidence"),
            (
                "severity",
                ["severity_level", "severity_reasoning"],
                "severity_confidence",
            ),
            ("remediation", ["suggested_fix", "github_issue_body"], "fix_confidence"),
        ]
        return [
            AgentFinding(
                raw_incident_id=raw.id,
                agent_name=name,
                output={k: final_state.get(k) for k in keys},
                confidence=final_state.get(conf_key),
            )
            for name, keys, conf_key in agent_specs
        ]

    async def _build_initial(self, raw: RawIncident) -> IncidentState:
        return cast(
            IncidentState,
            {
                "raw_incident_id": raw.id,
                "raw_payload": redact_text(raw.raw_payload),
                **{
                    k: None
                    for k in IncidentState.__annotations__
                    if k not in ("raw_incident_id", "raw_payload")
                },
            },
        )

    @staticmethod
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
