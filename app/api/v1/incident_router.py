from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.incident_security import (
    authorize_processing,
    read_delivery_key,
    read_incident,
    require_reviewer,
)
from app.core.constant import Constants
from app.database.database import get_db
from app.interface.incident_interface import IIncidentInterface
from app.interface.incident_process_interface import IIncidentProcessInterface
from app.repository.incident_process_repository import IncidentProcessRepository
from app.repository.incident_repository import IncidentRepository
from app.schemas import IncidentCreate, IncidentJobResponse, IncidentResponse
from app.service.incident_process_service import IncidentProcessService
from app.service.incident_service import IncidentService

router = APIRouter(prefix=Constants.API_V1, tags=["Incident"])


def get_incident_service(db: AsyncSession = Depends(get_db)) -> IncidentService:
    """FastAPI dependency — wires repository + service together per request."""
    repository: IIncidentInterface = IncidentRepository(db)
    return IncidentService(repository)


def get_incident_process_service(
    db: AsyncSession = Depends(get_db),
) -> IncidentProcessService:
    """FastAPI dependency — wires repository + service together per request."""
    repository: IIncidentProcessInterface = IncidentProcessRepository(db)
    return IncidentProcessService(repository, db)


@router.post(
    "/incident",
    response_model=IncidentResponse,
    responses={
        409: {"description": "Delivery key already used with a different payload"}
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": IncidentCreate.model_json_schema()}
            },
        }
    },
)
async def create_raw_incident(
    incident: IncidentCreate = Depends(read_incident),
    delivery_key: str | None = Depends(read_delivery_key),
    service: IncidentService = Depends(get_incident_service),
):
    return await service.create_or_get_existing(incident, delivery_key)


def _job_response(
    incident_id: int,
    job: tuple[str, int | None],
    request: Request,
    response: Response,
) -> IncidentJobResponse:
    status, parsed_incident_id = job
    response.headers["Cache-Control"] = "no-store"
    return IncidentJobResponse(
        incident_id=incident_id,
        status=status,
        status_url=request.url_for("get_incident_status", incident_id=incident_id).path,
        parsed_incident_id=parsed_incident_id,
    )


@router.post(
    "/incident/{incident_id}/process",
    status_code=202,
    responses={
        200: {
            "model": IncidentJobResponse,
            "description": "The incident already has a terminal status",
        },
        404: {"description": "Raw incident not found"},
    },
    dependencies=[Depends(authorize_processing)],
)
async def process_raw_incident(
    incident_id: int,
    request: Request,
    response: Response,
    service: IncidentProcessService = Depends(get_incident_process_service),
) -> IncidentJobResponse:
    job = await service.get_job_status(incident_id, enqueue=True)
    result = _job_response(incident_id, job, request, response)
    response.headers["Location"] = result.status_url
    if result.status in ("completed", "failed"):
        response.status_code = 200
    return result


@router.get(
    "/incident/{incident_id}/status",
    responses={404: {"description": "Raw incident not found"}},
    dependencies=[Depends(require_reviewer)],
)
async def get_incident_status(
    incident_id: int,
    request: Request,
    response: Response,
    service: IncidentProcessService = Depends(get_incident_process_service),
) -> IncidentJobResponse:
    job = await service.get_job_status(incident_id)
    return _job_response(incident_id, job, request, response)


@router.post(
    "/incident/{incident_id}/retry",
    status_code=202,
    responses={
        404: {"description": "Raw incident not found"},
        409: {"description": "Incident is not eligible for retry"},
    },
    dependencies=[Depends(authorize_processing)],
)
async def retry_incident(
    incident_id: int,
    request: Request,
    response: Response,
    service: IncidentProcessService = Depends(get_incident_process_service),
) -> IncidentJobResponse:
    await service.retry_failed_job(incident_id)
    result = _job_response(incident_id, ("queued", None), request, response)
    response.headers["Location"] = result.status_url
    return result
