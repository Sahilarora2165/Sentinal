from typing import Any, Dict

from app.models.parsed_incident import ParsedIncident
from app.schemas import ProcessedIncidentResponse


class IncidentResponseMapper:
    """Only job: turn (ParsedIncident, final_state) into the API response shape."""

    @staticmethod
    def to_response(
        parsed: ParsedIncident, final_state: Dict[str, Any]
    ) -> ProcessedIncidentResponse:
        return ProcessedIncidentResponse(
            id=parsed.id,
            raw_incident_id=parsed.raw_incident_id,
            service_name=parsed.service_name,
            error_type=parsed.error_type,
            stack_trace=parsed.stack_trace,
            endpoint=parsed.endpoint,
            occurrence_count=parsed.occurrence_count,
            occurred_at=parsed.occurred_at,
            parsed_at=parsed.parsed_at,
            diagnosis_status=final_state["diagnosis_status"],
            cause_code=final_state["cause_code"],
            citations=final_state["citations"],
            cited_evidence_ids=final_state["cited_evidence_ids"],
            evidence_checks=final_state["evidence_checks"],
            next_check=final_state["next_check"],
            root_cause_hypothesis=final_state["root_cause_hypothesis"],
            root_cause_confidence=final_state["root_cause_confidence"],
            root_cause_retry_count=final_state.get("root_cause_retry_count"),
            rag_grounded=final_state["rag_grounded"],
            impact=final_state["impact"],
            service_criticality=final_state["service_criticality"],
            recommendation=final_state["recommendation"],
            verification_step=final_state["verification_step"],
            github_issue_title=final_state["github_issue_title"],
            severity_level=final_state["severity_level"],
            severity_reasoning=final_state["severity_reasoning"],
            severity_confidence=final_state["severity_confidence"],
            suggested_fix=final_state["suggested_fix"],
            fix_confidence=final_state["fix_confidence"],
            github_issue_body=final_state["github_issue_body"],
            github_issue_url=final_state.get("github_issue_url"),
            github_issue_number=final_state.get("github_issue_number"),
        )
