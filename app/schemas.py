from datetime import datetime
from typing import Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
)

from app.core.redaction import redact_text
from app.investigation.contracts import ToolName
from evaluation.case_contract import CauseCode

InvestigationObjective = Literal[
    "alert_sufficient", "cause_unknown", "impact_unknown", "change_suspected"
]


class IncidentCreate(BaseModel):
    raw_payload: str
    source: str = Field(
        default="webhook",
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )

    @field_validator("raw_payload")
    @classmethod
    def validate_raw_payload(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError(
                "raw_payload must be nonblank and contain no NUL characters"
            )
        return value


class IncidentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    received_at: datetime
    source: str
    status: str
    delivery_key: str


class IncidentJobResponse(BaseModel):
    incident_id: int
    status: str = Field(description="pending, queued, running, completed or failed")
    status_url: str
    parsed_incident_id: int | None


class ParsedIncidentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    raw_incident_id: int
    service_name: Optional[str]
    error_type: Optional[str]
    stack_trace: Optional[str]
    endpoint: Optional[str]
    occurrence_count: Optional[int]
    occurred_at: Optional[datetime]
    parsed_at: datetime
    fingerprint: str


DiagnosisStatus = Literal["diagnosed", "insufficient_evidence"]
MetricName = Literal[
    "request_count",
    "error_count",
    "error_fraction",
    "latency_sample_count",
    "p95_latency_ms",
]


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    evidence_id: str | None = Field(default=None, max_length=128)
    excerpt: str | None = Field(default=None, max_length=240)
    metric: MetricName | None = None
    value: StrictInt | StrictFloat | None = Field(default=None, allow_inf_nan=False)

    @field_validator("evidence_id", "excerpt")
    @classmethod
    def reject_sensitive_text(cls, value: str | None) -> str | None:
        # Nested citations also enter the worker's replay journal.
        if value is not None and (redact_text(value) != value or "\x00" in value):
            return None
        return value


class DiagnosisFinding(BaseModel):
    diagnosis_status: DiagnosisStatus
    cause_code: CauseCode | None
    root_cause_hypothesis: str
    root_cause_confidence: float
    citations: list[Citation]
    cited_evidence_ids: list[str]
    evidence_checks: list[str]
    next_check: str | None


class RootCauseFindingResponse(DiagnosisFinding):
    model_config = ConfigDict(from_attributes=True)
    id: int
    raw_incident_id: int


class SeverityFindingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    raw_incident_id: int
    severity_level: Literal["P1", "P2", "P3", "P4"]
    severity_reasoning: str
    severity_confidence: float


class RemediationFindingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    raw_incident_id: int
    suggested_fix: str | None
    fix_confidence: float | None
    github_issue_body: str | None


class GithubActionFindingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    raw_incident_id: int
    issue_url: Optional[str]
    issue_number: Optional[int]


class LogAnalysisSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    investigation_objective: InvestigationObjective
    requested_tools: list[ToolName] = Field(max_length=2)

    service_name: Optional[str] = Field(
        default=None, description="Name of the affected service"
    )
    environment: Optional[str] = Field(
        default=None, description="Explicitly reported deployment environment"
    )
    error_type: Optional[str] = Field(
        default=None, description="Type of error, e.g. NullPointerException"
    )
    stack_trace: Optional[str] = Field(
        default=None, description="Extracted stack trace, if present"
    )
    endpoint: Optional[str] = Field(
        default=None, description="Affected API endpoint, if mentioned"
    )
    occurrence_count: Optional[int] = Field(
        default=None, ge=1, description="Number of times this error occurred"
    )
    occurred_at: Optional[str] = Field(
        default=None, description="Timestamp when the error occurred, ISO format"
    )

    @field_validator("requested_tools")
    @classmethod
    def distinct_tools(cls, tools: list[ToolName]) -> list[ToolName]:
        if len(set(tools)) != len(tools):
            raise ValueError("Duplicate investigation tool")
        return tools


class RootCauseSchema(BaseModel):
    """Untrusted proposal. Only the evidence verifier can accept a diagnosis."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    diagnosis_status: DiagnosisStatus
    cause_code: CauseCode | None = None
    root_cause_hypothesis: str | None = Field(default=None, max_length=400)
    root_cause_confidence: float = Field(default=0, ge=0, le=1)
    citations: list[Citation] = Field(default_factory=list, max_length=6)
    unresolved_contradiction: StrictBool


class SeveritySchema(BaseModel):
    severity_level: Literal["P1", "P2", "P3", "P4"] = Field(
        description="Incident priority — P1 = most critical, P4 = least critical"
    )
    severity_reasoning: str = Field(
        description="Brief justification for this severity level"
    )
    severity_confidence: float = Field(
        ge=0.0, le=1.0, description="Confidence in this severity assessment"
    )


class RemediationSchema(BaseModel):
    suggested_fix: str = Field(
        description="Concrete, specific suggested fix or next investigation step. "
        "If evidence is insufficient for a specific fix, recommend a concrete next investigation step instead."
    )
    fix_confidence: float = Field(
        ge=0.0, le=1.0, description="Confidence in this fix suggestion"
    )
    github_issue_body: str = Field(
        description="A well-formatted GitHub issue body summarizing the incident, root cause, severity, and suggested fix"
    )


class ProcessedIncidentResponse(DiagnosisFinding):
    model_config = ConfigDict(from_attributes=True)
    id: int
    raw_incident_id: int

    # From LogAnalyzerAgent — extraction-based, genuinely optional
    service_name: Optional[str]
    error_type: Optional[str]
    stack_trace: Optional[str]
    endpoint: Optional[str]
    occurrence_count: Optional[int]
    occurred_at: Optional[datetime]
    parsed_at: datetime

    rag_grounded: bool
    root_cause_retry_count: Optional[int]

    # From SeverityAgent — always generated once this agent runs
    severity_level: Literal["P1", "P2", "P3", "P4"]
    severity_reasoning: str
    severity_confidence: float

    # Abstentions skip remediation.
    suggested_fix: str | None
    fix_confidence: float | None
    github_issue_body: str | None

    # Reserved for published issues. Analysis leaves these fields empty.
    github_issue_url: Optional[str]
    github_issue_number: Optional[int]
