"""Run the serial incident analysis worker with python -m app.worker."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.core.exception import (
    AnalysisTimeout,
    DatabaseException,
    LLMBudgetError,
    LLMQuotaError,
    LLMTransientError,
    RetrievalServiceError,
)
from app.core.logger import logger
from app.core.settings import settings
from app.database.database import get_engine, get_session_factory
from app.llm.invocation import MAX_JOB_ATTEMPTS, GeminiInvoker, GeminiStageCheckpoint
from app.repository.incident_job_repository import (
    IncidentClaim,
    IncidentJobRepository,
    JobLeaseLost,
)
from app.service.incident_process_service import analyze_incident
from mcp_servers.investigation.server import InvestigationInput


def _load_investigation(incident_id: int) -> InvestigationInput | None:
    directory = settings.sentinel_investigation_dir
    if not directory:
        return None
    # Only a database-generated integer selects a file in this private directory.
    path = Path(directory) / f"{incident_id}.json"
    try:
        return InvestigationInput.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Invalid investigation binding for incident %s", incident_id)
        return None


class _WorkerJournal:
    def __init__(self, repository: IncidentJobRepository, claim: IncidentClaim):
        self.repository = repository
        self.claim = claim
        self.checkpoints = list(claim.checkpoints)
        self.attempts = claim.request_budget_used
        self.retry_used = claim.provider_retry_used

    async def reserve_attempt(self, retry_used: bool) -> None:
        try:
            await self.repository.reserve_attempt(self.claim, retry_used)
        except SQLAlchemyError as e:
            raise DatabaseException(
                message="Failed to reserve incident model budget"
            ) from e
        self.attempts += 1
        self.retry_used |= retry_used

    async def save_stage(self, checkpoint: GeminiStageCheckpoint) -> None:
        await self._save([*self.checkpoints, checkpoint])

    async def save_investigation(self, progress: dict[str, Any]) -> None:
        # Attach reads to extraction without shifting the model replay cursor.
        extraction = self.checkpoints[0].copy()
        extraction["investigation"] = progress
        await self._save([extraction, *self.checkpoints[1:]])

    async def _save(self, checkpoints: list[GeminiStageCheckpoint]) -> None:
        try:
            await self.repository.save_checkpoints(self.claim, checkpoints)
        except SQLAlchemyError as e:
            raise DatabaseException(
                message="Failed to save incident analysis progress"
            ) from e
        self.checkpoints = checkpoints


class IncidentWorker:
    def __init__(
        self, repository: IncidentJobRepository, *, invoker: GeminiInvoker | None = None
    ):
        self.repository = repository
        self.invoker = invoker

    async def run_once(self) -> bool:
        claim = await self.repository.claim_next()
        if claim is None:
            return False
        journal = _WorkerJournal(self.repository, claim)

        try:
            parsed, findings, _ = await analyze_incident(
                claim.incident_id,
                claim.raw_payload,
                self.repository.sessions,
                investigation=await asyncio.to_thread(
                    _load_investigation, claim.incident_id
                ),
                invoker=self.invoker,
                journal=journal,
                prior_attempts=claim.request_budget_used,
                retry_used=claim.provider_retry_used,
            )
        except JobLeaseLost:
            return True
        except LLMQuotaError as error:
            if journal.attempts >= MAX_JOB_ATTEMPTS:
                await self.repository.fail(claim, "analysis_budget")
            elif error.provider_attempt and journal.retry_used:
                await self.repository.fail(claim, "provider_quota_exhausted")
            else:
                try:
                    available_at = datetime.fromtimestamp(error.retry_at, UTC)
                except (OverflowError, OSError, ValueError):
                    await self.repository.fail(claim, "invalid_quota_reset")
                else:
                    await self.repository.defer(
                        claim,
                        available_at,
                        mark_retry_used=error.provider_attempt or error.retry_pending,
                    )
        except AnalysisTimeout:
            await self.repository.fail(claim, "analysis_timeout")
        except LLMTransientError:
            failure_code = (
                "provider_retry_exhausted"
                if journal.retry_used or journal.attempts >= MAX_JOB_ATTEMPTS
                else "provider_transient"
            )
            await self.repository.fail(claim, failure_code)
        except RetrievalServiceError:
            await self.repository.fail(claim, "retrieval_failed")
        except DatabaseException:
            await self.repository.fail(claim, "save_failed")
        except LLMBudgetError:
            await self.repository.fail(claim, "analysis_budget")
        except Exception:  # noqa: BLE001 - Keep provider and incident details out of worker logs.
            await self.repository.fail(claim, "analysis_failed")
        else:
            try:
                await self.repository.finalize(claim, parsed, findings)
            except SQLAlchemyError:
                await self.repository.fail(claim, "save_failed")
        return True


async def main() -> None:
    engine = get_engine()
    worker = IncidentWorker(IncidentJobRepository(get_session_factory()))
    try:
        while True:
            try:
                if await worker.run_once():
                    continue
            except SQLAlchemyError:
                logger.warning("Incident queue temporarily unavailable")
            await asyncio.sleep(1)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
