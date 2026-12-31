"""Read recent deployment events from a bound synthetic fixture."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from pydantic import ValidationError

from app.core.redaction import redact_text
from app.investigation.contracts import (
    MAX_EXCERPT_CHARS,
    BoundToolCall,
    DeploymentObservation,
    DeploymentValue,
    ListDeploymentsResult,
)

if TYPE_CHECKING:
    from evaluation.case_contract import CaseTelemetry


def list_deployments(
    call: BoundToolCall, fixtures: Mapping[str, CaseTelemetry]
) -> ListDeploymentsResult:
    """Return the newest deployment events at or before the incident time."""
    if call.request.tool != "list_deployments":
        raise ValueError("Expected a bound list_deployments request")

    scope = call.scope
    fixture = fixtures.get(scope.fixture_id)
    if fixture is None:
        return ListDeploymentsResult(tool="list_deployments", status="unavailable")
    if fixture.case_id != scope.fixture_id:
        return ListDeploymentsResult(tool="list_deployments", status="invalid")

    candidates = [
        record
        for record in fixture.records
        if record.kind == "deployment"
        and (record.service, record.environment) == (scope.service, scope.environment)
        and call.window_start <= record.timestamp <= scope.incident_at
    ]
    # Stable sorting preserves ascending event IDs at equal timestamps.
    candidates.sort(key=lambda record: record.evidence_id)
    candidates.sort(key=lambda record: record.timestamp, reverse=True)

    selected = candidates[: call.result_limit]
    truncated = len(candidates) > len(selected)
    observations = []
    try:
        for record in selected:
            version = redact_text(record.deployment_version)
            summary = redact_text(record.summary)
            if len(version) > MAX_EXCERPT_CHARS:
                truncated = True
                version = version[: MAX_EXCERPT_CHARS - 1] + "…"
            if len(summary) > MAX_EXCERPT_CHARS:
                truncated = True
                summary = summary[: MAX_EXCERPT_CHARS - 1] + "…"
            observations.append(
                DeploymentObservation(
                    fixture_id=scope.fixture_id,
                    service=record.service,
                    environment=record.environment,
                    evidence_id=record.evidence_id,
                    timestamp=record.timestamp,
                    source=record.source,
                    value=DeploymentValue(
                        version=version, state=record.state, summary=summary
                    ),
                )
            )
    except ValidationError:
        return ListDeploymentsResult(tool="list_deployments", status="invalid")

    return ListDeploymentsResult(
        tool="list_deployments",
        status="ok" if observations else "empty",
        observations=tuple(observations),
        truncated=truncated,
    )
