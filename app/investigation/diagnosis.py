"""Check citation provenance and fidelity independently of semantic review."""

import json
from dataclasses import dataclass

from app.core.redaction import redact_text
from app.investigation.contracts import (
    InvestigationScope,
    LogObservation,
    MetricObservation,
    MetricValue,
    ToolResult,
    bind_tool_request,
)
from app.schemas import (
    Citation,
    DiagnosisFinding,
    InvestigationObjective,
    RootCauseSchema,
)

_EVIDENCE_BYTES = 960
_NEXT_CHECK = {
    "impact_unknown": "Compare request counts and error rates in the five minutes before the alert with the preceding ten minutes.",
    "change_suspected": "Compare the failing version with the last healthy deployment and check when the first error appeared.",
    "cause_unknown": "Trace a failed request through service logs at the alert time and locate the first failing operation.",
    "alert_sufficient": "Check service logs around the alert time for the first error and its stack frame.",
}


@dataclass(frozen=True)
class CurrentEvidence:
    observations: dict[str, str | MetricValue]
    conflict: bool = False

    @classmethod
    def collect(
        cls,
        incident_id: int,
        alert: str,
        results: list[ToolResult],
        scope: InvestigationScope | None,
    ) -> "CurrentEvidence":
        observations: dict[str, str | MetricValue] = {
            f"alert-{incident_id}": redact_text(alert)
        }
        for result in results:
            if scope is None:
                return cls({}, conflict=True)
            try:
                checked = bind_tool_request(
                    scope, {"tool": result.tool}
                ).validate_result(result)
            except ValueError:
                return cls({}, conflict=True)
            for item in checked.observations:
                value: str | MetricValue
                if isinstance(item, MetricObservation):
                    value = item.value
                    expected = (
                        value.error_count / value.request_count
                        if value.request_count
                        else None
                    )
                    if value.error_fraction != expected:
                        return cls({}, conflict=True)
                elif isinstance(item, LogObservation):
                    value = redact_text(item.excerpt)
                else:
                    value = redact_text(
                        f"{item.value.version} {item.value.state}: {item.value.summary}"
                    )
                # Metric IDs bind the window. Never let a later result overwrite
                # a conflicting measurement or shadow the current alert.
                if (
                    item.evidence_id in observations
                    and observations[item.evidence_id] != value
                ):
                    return cls({}, conflict=True)
                observations[item.evidence_id] = value
        return cls(observations)

    def for_prompt(self) -> "CurrentEvidence":
        # Reserve space in the 4096-byte request estimate for the schema,
        # extracted fields and history. Verify only the text actually shown.
        if len(self.render().encode()) <= _EVIDENCE_BYTES:
            return self
        shown = dict(self.observations)
        for limit in (240, 120, 60):
            shown = {
                key: value[:limit] if isinstance(value, str) else value
                for key, value in shown.items()
            }
            if len(CurrentEvidence(shown).render().encode()) <= _EVIDENCE_BYTES:
                break
        while len(CurrentEvidence(shown).render().encode()) > _EVIDENCE_BYTES:
            shown.popitem()
        return CurrentEvidence(shown, self.conflict)

    def render(self) -> str:
        return json.dumps(
            {
                key: value
                if isinstance(value, str)
                else value.model_dump(exclude={"window_start"})
                for key, value in self.observations.items()
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def check(self, citation: Citation) -> str:
        if not citation.evidence_id:
            return "missing_id"
        observation = self.observations.get(citation.evidence_id)
        if observation is None:
            return "unknown_id"
        if isinstance(observation, str):
            if (
                citation.metric is not None
                or citation.value is not None
                or not citation.excerpt
                or not citation.excerpt.strip()
                or citation.excerpt not in observation
            ):
                return "excerpt_mismatch"
            return "excerpt_match"
        if (
            citation.excerpt is not None
            or not citation.metric
            or citation.value is None
            or getattr(observation, citation.metric) != citation.value
        ):
            return "metric_mismatch"
        return "metric_match"

    def verify(
        self, proposal: RootCauseSchema, objective: InvestigationObjective
    ) -> DiagnosisFinding:
        checks = [self.check(c) for c in proposal.citations]
        if self.conflict or proposal.unresolved_contradiction:
            checks.append("contradiction")
        if proposal.diagnosis_status == "insufficient_evidence":
            checks.append("model_abstained")
        else:
            if not proposal.citations:
                checks.append("missing_citations")
            if (
                not proposal.cause_code
                or not (proposal.root_cause_hypothesis or "").strip()
            ):
                checks.append("missing_cause")

        if any(check not in ("excerpt_match", "metric_match") for check in checks):
            next_check = _NEXT_CHECK[objective]
            if "contradiction" in checks:
                next_check = "Recheck conflicting observations against the original logs and request samples for the same service, environment and time window."
            elif "metric_mismatch" in checks:
                next_check = _NEXT_CHECK["impact_unknown"]
            return DiagnosisFinding(
                diagnosis_status="insufficient_evidence",
                cause_code=None,
                root_cause_hypothesis="The cause is unknown.",
                root_cause_confidence=0,
                citations=[],
                cited_evidence_ids=[],
                evidence_checks=checks,
                next_check=next_check,
            )

        return DiagnosisFinding(
            diagnosis_status="diagnosed",
            cause_code=proposal.cause_code,
            root_cause_hypothesis=redact_text(proposal.root_cause_hypothesis or ""),
            root_cause_confidence=proposal.root_cause_confidence,
            citations=proposal.citations,
            cited_evidence_ids=list(
                dict.fromkeys(
                    c.evidence_id for c in proposal.citations if c.evidence_id
                )
            ),
            evidence_checks=checks,
            next_check=None,
        )
