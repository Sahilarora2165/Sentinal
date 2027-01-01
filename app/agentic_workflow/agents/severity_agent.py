from app.core.constant import Constants
from app.core.enums import ModelType
from app.core.exception import LLMInitializationError
from app.core.prompt_registry import PromptRegistry
from app.core.settings import settings
from app.investigation.triage import ImpactEvidence, decide_triage
from app.llm.invocation import get_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.schemas import DiagnosisStatus, TriageFinding, TriageSchema
from evaluation.case_contract import CauseCode


class SeverityAgent:
    def __init__(self):
        try:
            self.llm = LLMFactory.create(ModelType.REASONING)
            self.prompt = PromptRegistry()
        except LLMInitializationError:
            raise
        except Exception:  # noqa: BLE001 - Avoid exposing provider initialization details.
            raise LLMInitializationError(
                message=f"Unable to initialize Severity LLM: {settings.gemini_model}",
            ) from None

    async def analyze_severity(
        self,
        raw_incident_id: int,
        raw_payload: str,
        occurrence_count: int | None,
        diagnosis_status: DiagnosisStatus,
        cause_code: CauseCode | None,
        root_cause_confidence: float,
        next_check: str | None,
    ) -> TriageFinding:
        evidence = ImpactEvidence.from_alert(raw_payload)
        proposal = await get_gemini_invoker().invoke(
            self.llm,
            Constants.SEVERITY_AGENT,
            Constants.SEVERITY_PROMPT,
            TriageSchema,
            self.prompt.get_prompt(Constants.SEVERITY_PROMPT),
            {
                "observed_impact": evidence.observation
                or evidence.explicit_impact
                or "unknown",
                "service_criticality": evidence.criticality,
                "occurrence_count": occurrence_count or "unknown",
                "diagnosis_status": diagnosis_status,
                "cause_code": cause_code or "unknown",
            },
        )
        return decide_triage(
            proposal,
            evidence,
            incident_id=raw_incident_id,
            diagnosis_status=diagnosis_status,
            cause_code=cause_code,
            root_cause_confidence=root_cause_confidence,
            next_check=next_check,
        )
