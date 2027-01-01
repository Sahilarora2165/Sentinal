from typing import Literal, Optional, TypedDict

from app.investigation.contracts import ToolName, ToolResult
from app.schemas import (
    Citation,
    Criticality,
    DiagnosisStatus,
    Impact,
    InvestigationObjective,
)
from app.service.retrieval_service import HistoricalPostmortem
from evaluation.case_contract import CauseCode


class IncidentState(TypedDict):
    raw_incident_id: int
    raw_payload: str
    investigation_objective: InvestigationObjective
    investigation_route: Literal["no_tools", "investigate", "rejected"]
    requested_tools: list[ToolName]
    rejected_tools: list[ToolName]
    executed_tools: list[ToolName]
    tool_results: list[ToolResult]
    evidence_ids: list[str]
    follow_up_reason: Literal["empty", "conflict", "failed"] | None
    stop_reason: str
    tool_statuses: dict[ToolName, str]
    service_name: Optional[str]
    environment: Optional[str]
    error_type: Optional[str]
    stack_trace: Optional[str]
    endpoint: Optional[str]
    occurrence_count: Optional[int]
    occurred_at: Optional[str]
    diagnosis_status: DiagnosisStatus
    cause_code: CauseCode | None
    citations: list[Citation]
    cited_evidence_ids: list[str]
    evidence_checks: list[str]
    next_check: str | None
    root_cause_hypothesis: Optional[str]
    root_cause_confidence: Optional[float]
    historical_postmortems: Optional[list[HistoricalPostmortem]]
    rag_grounded: Optional[bool]
    root_cause_retry_count: Optional[int]  # None until the first attempt completes
    recurrence_count: Optional[int]
    impact: Impact
    service_criticality: Criticality
    severity_level: Optional[Literal["P1", "P2", "P3", "P4"]]
    severity_reasoning: Optional[str]
    severity_confidence: Optional[float]
    recommendation: str
    verification_step: str
    github_issue_title: str | None
    suggested_fix: Optional[str]
    fix_confidence: Optional[float]
    github_issue_body: Optional[str]
    github_issue_url: Optional[str]
    github_issue_number: Optional[int]
