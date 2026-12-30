from datetime import UTC, datetime

from app.interface.incident_interface import IIncidentInterface
from app.models.raw_incident import RawIncident


class FakeIncidentRepository(IIncidentInterface):
    def __init__(self):
        self.storage: dict[tuple[str, str], RawIncident] = {}
        self.delivery_call_count = 0
        self.error: Exception | None = None

    async def insert_or_get_delivery(
        self, *, raw_payload: str, source: str, delivery_key: str, payload_digest: str
    ) -> RawIncident:
        self.delivery_call_count += 1
        if self.error:
            raise self.error

        key = (source, delivery_key)
        existing = self.storage.get(key)
        if existing is not None:
            return existing

        incident = RawIncident(
            id=len(self.storage) + 1,
            raw_payload=raw_payload,
            source=source,
            delivery_key=delivery_key,
            payload_digest=payload_digest,
            received_at=datetime.now(UTC),
            status="pending",
        )
        self.storage[key] = incident
        return incident
