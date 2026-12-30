from abc import ABC, abstractmethod

from app.models.raw_incident import RawIncident


class IIncidentInterface(ABC):
    @abstractmethod
    async def insert_or_get_delivery(
        self, *, raw_payload: str, source: str, delivery_key: str, payload_digest: str
    ) -> RawIncident:
        pass
