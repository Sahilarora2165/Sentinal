from abc import ABC, abstractmethod

from app.models.agent_finding import AgentFinding
from app.models.parsed_incident import ParsedIncident
from app.models.raw_incident import RawIncident


class IIncidentProcessInterface(ABC):
    @abstractmethod
    async def rollback(self) -> None:
        pass

    @abstractmethod
    async def get_job_status(
        self, incident_id: int, *, enqueue: bool = False
    ) -> tuple[str, int | None] | None:
        pass

    @abstractmethod
    async def retry_failed_job(self, incident_id: int) -> bool | None:
        pass

    @abstractmethod
    async def save_processed_incident(
        self,
        raw: RawIncident,
        parsed: ParsedIncident,
        findings: list[AgentFinding],
    ) -> ParsedIncident:
        pass
