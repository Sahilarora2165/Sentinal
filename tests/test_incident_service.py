from hashlib import sha256

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.core.exception import DatabaseException, DuplicateResourceException
from app.schemas import IncidentCreate
from app.service.incident_service import IncidentService
from tests.fakes.fake_incident_repository import FakeIncidentRepository


async def test_replay_compares_redacted_payload_with_normalized_line_endings():
    repo = FakeIncidentRepository()
    service = IncidentService(repo)

    first = await service.create_or_get_existing(
        IncidentCreate(raw_payload="timeout\r\npassword=synthetic-one"), "delivery-a"
    )
    replay = await service.create_or_get_existing(
        IncidentCreate(raw_payload="timeout\npassword=synthetic-two"), "delivery-a"
    )

    assert first.raw_payload == "timeout\r\npassword=[REDACTED]"
    assert first.payload_digest == sha256(b"timeout\npassword=[REDACTED]").hexdigest()
    assert replay.id == first.id
    assert len(repo.storage) == 1


async def test_replay_rejects_changed_payload_without_overwriting_it():
    repo = FakeIncidentRepository()
    service = IncidentService(repo)
    await service.create_or_get_existing(
        IncidentCreate(raw_payload="timeout"), "delivery-a"
    )

    with pytest.raises(DuplicateResourceException):
        await service.create_or_get_existing(
            IncidentCreate(raw_payload="  timeout"), "delivery-a"
        )

    assert repo.storage["webhook", "delivery-a"].raw_payload == "timeout"


async def test_raises_database_exception_when_persistence_fails():
    repo = FakeIncidentRepository()
    repo.error = SQLAlchemyError("connection lost")
    service = IncidentService(repo)

    with pytest.raises(DatabaseException) as exc_info:
        await service.create_or_get_existing(IncidentCreate(raw_payload="timeout"))

    assert exc_info.value.message == "Failed to create incident"
    assert exc_info.value.__cause__ is repo.error


async def test_non_sqlalchemy_errors_propagate_unwrapped():
    repo = FakeIncidentRepository()
    repo.error = ValueError("unexpected bug")
    service = IncidentService(repo)

    with pytest.raises(ValueError, match="unexpected bug"):
        await service.create_or_get_existing(IncidentCreate(raw_payload="timeout"))
