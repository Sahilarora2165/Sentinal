import asyncio
from contextlib import nullcontext
from typing import Any, Dict

from langchain_core.runnables import RunnableConfig
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agentic_workflow.agents.root_cause_agent import RootCauseAgent
from app.agentic_workflow.nodes.base_node import BaseNode
from app.agentic_workflow.state.incident_state import IncidentState
from app.core.exception import DatabaseException, NodeExecutionError, SentinelException
from app.investigation.diagnosis import CurrentEvidence
from app.repository.incident_recurrence import read_prior_recurrence
from app.service.embedding_service import get_embedding_service
from app.utils.fingerprint import compute_recurrence_fingerprint
from mcp_servers.investigation.server import InvestigationInput


class RootCauseNode(BaseNode):
    """Dedicated node — retrieves postmortems and computes derived inputs,
    so it can't use the generic AgentNode."""

    async def __call__(
        self, state: IncidentState, config: RunnableConfig
    ) -> Dict[str, Any]:
        try:
            configurable: Any = config.get("configurable") or {}
            db: AsyncSession | async_sessionmaker[AsyncSession] = configurable.get("db")

            recurrence_count = state.get("recurrence_count")
            if recurrence_count is None and configurable.get("read_recurrence"):
                recurrence_count = await self._read_recurrence(db, state)

            embedding_service = (
                await asyncio.to_thread(get_embedding_service)
                if isinstance(db, async_sessionmaker)
                else get_embedding_service()
            )
            agent = RootCauseAgent(db=db, embedding_service=embedding_service)
            context = configurable.get("investigation")
            evidence = CurrentEvidence.collect(
                state["raw_incident_id"],
                state["raw_payload"],
                state["tool_results"],
                context.scope if isinstance(context, InvestigationInput) else None,
            )
            result = await agent.analyze_root_cause(
                evidence=evidence,
                objective=state["investigation_objective"],
                service_name=state.get("service_name"),
                error_type=state.get("error_type"),
                stack_trace=state.get("stack_trace"),
                endpoint=state.get("endpoint"),
                occurrence_count=state.get("occurrence_count"),
                recurrence_count=recurrence_count,
            )

            if result["diagnosis_status"] == "insufficient_evidence":
                # The graph exits after severity. Clear any previous recommendations.
                result.update(
                    suggested_fix=None, fix_confidence=None, github_issue_body=None
                )
            return {
                **result,
                "recurrence_count": recurrence_count,
                "root_cause_retry_count": 0,
            }

        except SentinelException:
            raise
        except Exception as e:
            raise NodeExecutionError(
                message="root_cause_node failed", details=str(e)
            ) from e

    @staticmethod
    async def _read_recurrence(
        db: AsyncSession | async_sessionmaker[AsyncSession], state: IncidentState
    ) -> int:
        fingerprint = compute_recurrence_fingerprint(
            service_name=state.get("service_name"),
            environment=state.get("environment"),
            error_type=state.get("error_type"),
            endpoint=state.get("endpoint"),
            stack_trace=state.get("stack_trace"),
        )
        if fingerprint is None:
            return 0

        session = db() if isinstance(db, async_sessionmaker) else nullcontext(db)
        try:
            async with session as connection:
                return await read_prior_recurrence(
                    connection, state["raw_incident_id"], fingerprint
                )
        except SQLAlchemyError as e:
            raise DatabaseException(message="Failed to read incident recurrence") from e
