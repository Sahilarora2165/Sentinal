import asyncio
from typing import Any, Dict, Optional

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.constant import Constants
from app.core.enums import ModelType
from app.core.exception import (
    EmbeddingServiceError,
    LLMInitializationError,
    RetrievalServiceError,
    SentinelException,
)
from app.core.prompt_registry import PromptRegistry
from app.core.settings import settings
from app.investigation.diagnosis import CurrentEvidence
from app.llm.invocation import get_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.schemas import InvestigationObjective, RootCauseSchema
from app.service.embedding_service import EmbeddingService
from app.service.retrieval_service import RetrievalService


class RootCauseAgent:
    def __init__(
        self,
        db: AsyncSession | async_sessionmaker[AsyncSession],
        embedding_service: EmbeddingService,
    ):
        try:
            self.llm = LLMFactory.create(ModelType.REASONING)
            self.prompt = PromptRegistry()
            self.embedding_service = embedding_service
            self.offload_embedding = isinstance(db, async_sessionmaker)
            self.retrieval_service = RetrievalService(db)
        except LLMInitializationError:
            raise
        except Exception:  # noqa: BLE001 - Avoid exposing provider initialization details.
            raise LLMInitializationError(
                message=f"Unable to initialize Root cause LLM: {settings.gemini_model}",
            ) from None

    async def analyze_root_cause(
        self,
        service_name: Optional[str],
        error_type: Optional[str],
        stack_trace: Optional[str],
        endpoint: Optional[str],
        occurrence_count: Optional[int],
        recurrence_count: Optional[int] = None,
        *,
        evidence: CurrentEvidence,
        objective: InvestigationObjective,
    ) -> Dict[str, Any]:
        query_text = f"{error_type or ''} in {service_name or ''}: {stack_trace or ''}"
        try:
            query_embedding = (
                await asyncio.to_thread(self.embedding_service.embed_text, query_text)
                if self.offload_embedding
                else self.embedding_service.embed_text(query_text)
            )
        except SentinelException:
            raise
        except Exception as e:
            raise EmbeddingServiceError("Failed to embed root-cause query text") from e

        try:
            matches = await self.retrieval_service.find_similar_postmortems(
                query_embedding, service_name=service_name, error_type=error_type
            )
        except SentinelException:
            raise
        except Exception as e:
            raise RetrievalServiceError("Failed to retrieve similar postmortems") from e

        postmortems = [
            f"- Postmortem #{m['postmortem_id']} ({m['service_name']}, {m['error_type']}, "
            f"cosine distance {m['distance']:.3f}): {m['summary']}"
            + (
                f"\n  Verified prior resolution: {m['verified_resolution']}"
                if m["verified_resolution"]
                else ""
            )
            for m in matches
        ]
        context = "\n\n".join(postmortems) or (
            "No sufficiently similar past incidents found in the knowledge base."
        )
        evidence = evidence.for_prompt()
        response = await get_gemini_invoker().invoke(
            self.llm,
            Constants.ROOT_CAUSE_AGENT,
            Constants.ROOT_CAUSE_PROMPT,
            RootCauseSchema,
            self.prompt.get_prompt(Constants.ROOT_CAUSE_PROMPT),
            {
                "service_name": service_name or "unknown",
                "error_type": error_type or "unknown",
                "stack_trace": stack_trace or "not available",
                "endpoint": endpoint or "unknown",
                "occurrence_count": (
                    occurrence_count if occurrence_count is not None else "unknown"
                ),
                "recurrence_count": (
                    recurrence_count if recurrence_count is not None else "unknown"
                ),
                "retrieved_context": context,
                "current_evidence": evidence.render(),
            },
            history_blocks=postmortems,
        )
        finding = evidence.verify(response, objective)
        return {
            **dict(finding),
            "historical_postmortems": matches,
            "rag_grounded": False,
        }
