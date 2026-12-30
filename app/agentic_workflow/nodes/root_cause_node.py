import asyncio
from typing import Any, Dict

from langchain_core.runnables import RunnableConfig
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agentic_workflow.agents.root_cause_agent import RootCauseAgent
from app.agentic_workflow.nodes.base_node import BaseNode
from app.agentic_workflow.state.incident_state import IncidentState
from app.core.exception import NodeExecutionError, SentinelException
from app.service.embedding_service import get_embedding_service


class RootCauseNode(BaseNode):
    """Dedicated node — retrieves postmortems and computes derived inputs,
    so it can't use the generic AgentNode."""

    async def __call__(
        self, state: IncidentState, config: RunnableConfig
    ) -> Dict[str, Any]:
        try:
            configurable: Any = config.get("configurable") or {}
            db: AsyncSession | async_sessionmaker[AsyncSession] = configurable.get("db")

            previous_retries = state.get("root_cause_retry_count")
            broad_retrieval = previous_retries is not None
            retry_count = 0 if previous_retries is None else previous_retries + 1

            embedding_service = (
                await asyncio.to_thread(get_embedding_service)
                if isinstance(db, async_sessionmaker)
                else get_embedding_service()
            )
            agent = RootCauseAgent(db=db, embedding_service=embedding_service)
            result = await agent.analyze_root_cause(
                service_name=state.get("service_name"),
                error_type=state.get("error_type"),
                stack_trace=state.get("stack_trace"),
                endpoint=state.get("endpoint"),
                occurrence_count=state.get("occurrence_count"),
                recurrence_count=state.get("recurrence_count"),
                broad_retrieval=broad_retrieval,
            )

            return {
                "root_cause_hypothesis": result["root_cause_hypothesis"],
                "root_cause_confidence": result["root_cause_confidence"],
                "rag_grounded": result["rag_grounded"],
                "root_cause_retry_count": retry_count,
            }

        except SentinelException:
            raise
        except Exception as e:
            raise NodeExecutionError(
                message="root_cause_node failed", details=str(e)
            ) from e
