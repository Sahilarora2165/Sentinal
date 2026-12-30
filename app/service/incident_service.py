from hashlib import sha256
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from app.core.exception import DatabaseException, DuplicateResourceException
from app.core.redaction import redact_text
from app.interface.incident_interface import IIncidentInterface
from app.models.raw_incident import RawIncident
from app.schemas import IncidentCreate


class IncidentService:
    def __init__(self, repository: IIncidentInterface):
        self.repository = repository

    async def create_or_get_existing(
        self, incident: IncidentCreate, delivery_key: str | None = None
    ) -> RawIncident:
        payload = redact_text(incident.raw_payload)
        normalized = payload.replace("\r\n", "\n").replace("\r", "\n")
        digest = sha256(normalized.encode("utf-8")).hexdigest()
        source = (
            incident.source
            if redact_text(incident.source) == incident.source
            else "redacted"
        )
        try:
            stored = await self.repository.insert_or_get_delivery(
                raw_payload=payload,
                source=source,
                delivery_key=delivery_key if delivery_key is not None else uuid4().hex,
                payload_digest=digest,
            )
        except SQLAlchemyError as e:
            raise DatabaseException(message="Failed to create incident") from e

        if stored.payload_digest != digest:
            raise DuplicateResourceException(
                message="Idempotency-Key already used with a different incident payload"
            )
        return stored
