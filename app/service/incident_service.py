from sqlalchemy.exc import SQLAlchemyError

from app.core.exception import DatabaseException
from app.core.redaction import redact_text
from app.interface.incident_interface import IIncidentInterface
from app.models.raw_incident import RawIncident
from app.schemas import IncidentCreate


class IncidentService:
    def __init__(self, repository: IIncidentInterface):
        self.repository = repository

    async def create_or_get_existing(self, incident: IncidentCreate) -> RawIncident:
        payload = redact_text(incident.raw_payload)
        source = (
            incident.source
            if redact_text(incident.source) == incident.source
            else "redacted"
        )
        try:
            existing = await self.repository.find_by_payload(payload)
            if existing:
                return existing

            return await self.repository.create(
                raw_payload=payload,
                source=source,
            )

        except SQLAlchemyError as e:
            raise DatabaseException(
                message="Failed to create incident",
                details=str(e),
            ) from e
