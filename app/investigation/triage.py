"""Ground priority in the alert and render only reviewed, read-only actions."""

import json
import re
from dataclasses import dataclass
from typing import Literal, cast, get_args

from app.schemas import (
    Criticality,
    DiagnosisStatus,
    Impact,
    TriageFinding,
    TriageSchema,
)
from evaluation.case_contract import CauseCode

_CHECKS = {
    "trace_request": (
        "Trace an affected request through the service logs to the first failing operation.",
        "Compare the failing trace with a successful request on the same route.",
    ),
    "check_capacity": (
        "Compare resource usage and queue depth with the last healthy window.",
        "Check whether saturation coincides with failed requests and clears during recovery.",
    ),
    "check_dependency": (
        "Compare downstream latency and failures with the affected request traces.",
        "Confirm whether successful requests to the same dependency avoid the failure.",
    ),
    "compare_release": (
        "Compare failure rates across the current and preceding release.",
        "Check the first failure time against rollout events for both versions.",
    ),
}
_CRITICAL = re.compile(r"\b(?:critical|core)\b", re.IGNORECASE)
_BROAD = re.compile(
    r"\b(?:(?:all|most) (?:users|customers|requests|regions)|every (?:user|region)|everywhere|globally|widespread|100%)",
    re.IGNORECASE,
)
_LOSS = re.compile(
    r"\b(?:outage|down|unavailable|blocked|blocks|failing|failed|offline|unable|cannot)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ImpactEvidence:
    observation: str
    criticality: Criticality
    explicit_impact: Impact | None

    @classmethod
    def from_alert(cls, alert: str) -> "ImpactEvidence":
        """Use supplied impact fields, never model-extracted service names or counts."""
        try:
            data = json.loads(alert)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            observation = data.get("observed_impact")
            tier = data.get("service_criticality")
        else:
            match = re.search(r"(?im)^(?:observed[ _])?impact:\s*(.+)$", alert)
            observation = match[1] if match else None
            tier = None

        text = observation.strip() if isinstance(observation, str) else ""
        if re.fullmatch(
            r"(?:(?:user )?impact (?:is )?)?(?:unknown|n/a|unreported|not reported|none provided)\.?",
            text,
            re.IGNORECASE,
        ):
            text = ""
        # The sender can supply a category directly. Free text needs an explicit
        # scope and loss in the same statement to force widespread escalation.
        category = text.casefold()
        explicit = cast(Impact, category) if category in get_args(Impact) else None
        source = text if isinstance(data, dict) or observation is not None else alert
        criticality: Criticality = "unknown"
        for clause in re.split(r"[.!?;\n]", source):
            if re.search(
                r"\b(?:not|no (?!workaround|alternative)|if|hypothetical|resolved)\b",
                clause,
                re.IGNORECASE,
            ):
                continue
            outage = _BROAD.search(clause) and _LOSS.search(clause)
            if outage:
                explicit = "widespread_outage"
            if (
                (text or outage)
                and _CRITICAL.search(clause)
                and not re.search(r"\bnon[- ]critical\b", clause, re.IGNORECASE)
            ):
                criticality = "critical"
        if tier == "critical" or tier == "standard":
            criticality = tier
        return cls(text, criticality, explicit)


def decide_triage(
    proposal: TriageSchema,
    evidence: ImpactEvidence,
    *,
    incident_id: int,
    diagnosis_status: DiagnosisStatus,
    cause_code: CauseCode | None,
    root_cause_confidence: float,
    next_check: str | None,
) -> TriageFinding:
    impact: Impact = evidence.explicit_impact or "unknown"
    if (
        evidence.explicit_impact is None
        and evidence.observation
        and proposal.impact != "widespread_outage"
    ):
        impact = proposal.impact
    level: Literal["P1", "P2", "P3", "P4"]
    if impact == "widespread_outage" and evidence.criticality == "critical":
        level = "P1"
    elif impact in ("widespread_outage", "significant"):
        level = "P2"
    elif impact == "minor":
        level = "P4"
    else:
        level = "P3"

    reason = f"Observed impact is {impact.replace('_', ' ')}. Service criticality is {evidence.criticality}."
    if impact == "unknown":
        reason += " Priority is provisional."

    draft = False
    if diagnosis_status == "insufficient_evidence":
        recommendation = next_check or _CHECKS["trace_request"][0]
        verification = "Corroborate the suspected failure against an independent observation in the same window."
    elif impact == "unknown":
        recommendation = "Check error rates and affected workflows with the service owner before assigning final priority."
        verification = "Compare current and baseline request success rates and confirm the affected user scope."
    elif (
        cause_code is None or min(root_cause_confidence, proposal.fix_confidence) < 0.5
    ):
        recommendation, verification = _CHECKS["trace_request"]
    elif proposal.action == "no_action":
        if impact == "minor":
            recommendation = "No intervention needed."
            verification = "Confirm expected validation behavior and normal success rates for valid requests."
        else:
            recommendation, verification = _CHECKS["trace_request"]
    else:
        recommendation, verification = _CHECKS[proposal.action]
        draft = True

    if level == "P1":
        recommendation = (
            "Escalate to the on-call responder immediately. " + recommendation
        )

    title = body = None
    if draft and cause_code is not None:
        title = f"[{level}] Incident {incident_id} — investigate {cause_code.replace('_', ' ')}"
        body = (
            f"## Impact\n{reason}\n\n"
            f"## Suspected cause\n{cause_code.replace('_', ' ')}\n\n"
            f"## Next step\n{recommendation}\n\n"
            f"## Verification\n{verification}"
        )
    return TriageFinding(
        impact=impact,
        service_criticality=evidence.criticality,
        severity_level=level,
        severity_reasoning=reason,
        severity_confidence=proposal.severity_confidence if impact != "unknown" else 0,
        recommendation=recommendation,
        verification_step=verification,
        suggested_fix=recommendation if draft else None,
        fix_confidence=proposal.fix_confidence if draft else None,
        github_issue_title=title,
        github_issue_body=body,
    )
