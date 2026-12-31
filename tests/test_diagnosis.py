from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.investigation.contracts import (
    InvestigationScope,
    SearchLogsResult,
    bind_tool_request,
)
from app.investigation.diagnosis import CurrentEvidence
from app.schemas import RootCauseSchema
from evaluation.case_contract import CaseTelemetry
from mcp_servers.investigation.metrics import get_service_metrics


@pytest.fixture
def scope():
    return InvestigationScope(
        fixture_id="case-23",
        service="checkout",
        environment="test",
        incident_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


@pytest.fixture
def metrics(scope):
    samples = CaseTelemetry.model_validate(
        {
            "case_id": scope.fixture_id,
            "records": [
                {
                    "kind": "request_sample",
                    "timestamp": scope.incident_at,
                    "service": "checkout",
                    "environment": "test",
                    "source": "synthetic",
                    "evidence_id": f"sample-{i}",
                    "is_error": i == 0,
                    "latency_ms": 15,
                }
                for i in range(4)
            ],
        }
    )
    return get_service_metrics(
        bind_tool_request(scope, {"tool": "get_service_metrics"}),
        {scope.fixture_id: samples},
    )


def diagnosis(**changes):
    return RootCauseSchema.model_validate(
        {
            "diagnosis_status": "diagnosed",
            "cause_code": "pool_exhaustion",
            "root_cause_hypothesis": "No connections were free.",
            "root_cause_confidence": 0.99,
            "citations": [{"evidence_id": "alert-23", "excerpt": "pool full"}],
            "unresolved_contradiction": False,
        }
        | changes
    )


def test_schema_keeps_the_decision_and_citation():
    result = diagnosis()
    assert result.diagnosis_status == "diagnosed"
    assert result.cause_code == "pool_exhaustion"
    assert result.citations[0].excerpt == "pool full"


def test_current_observations_and_exact_values_pass(scope, metrics):
    logs = SearchLogsResult.model_validate(
        {
            "tool": "search_logs",
            "status": "ok",
            "observations": [
                {
                    "fixture_id": scope.fixture_id,
                    "service": scope.service,
                    "environment": scope.environment,
                    "timestamp": scope.incident_at,
                    "evidence_id": "log-2",
                    "source": "synthetic",
                    "excerpt": "checkout: pool full",
                }
            ],
        }
    )
    current = CurrentEvidence.collect(23, "request blocked", [logs, metrics], scope)
    recent = metrics.observations[1].evidence_id
    result = current.verify(
        diagnosis(
            citations=[
                {"evidence_id": "log-2", "excerpt": "pool full"},
                {"evidence_id": recent, "metric": "error_fraction", "value": 0.25},
                {"evidence_id": recent, "metric": "request_count", "value": 4},
            ]
        ),
        "cause_unknown",
    )
    assert result.diagnosis_status == "diagnosed"
    assert result.evidence_checks == ["excerpt_match", "metric_match", "metric_match"]
    assert result.cited_evidence_ids == ["log-2", recent]
    assert result.citations[1].value == 0.25
    assert result.cause_code == "pool_exhaustion" and result.next_check is None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"citations": []}, "missing_citations"),
        ({"citations": [{"excerpt": "pool full"}]}, "missing_id"),
        (
            {"citations": [{"evidence_id": "alert-24", "excerpt": "pool full"}]},
            "unknown_id",
        ),
        (
            {"citations": [{"evidence_id": "postmortem-8", "excerpt": "pool full"}]},
            "unknown_id",
        ),
        (
            {"citations": [{"evidence_id": "alert-23", "excerpt": "pool empty"}]},
            "excerpt_mismatch",
        ),
        (
            {"citations": [{"evidence_id": "alert-23", "excerpt": "   "}]},
            "excerpt_mismatch",
        ),
        ({"cause_code": None}, "missing_cause"),
        ({"unresolved_contradiction": True}, "contradiction"),
        ({"diagnosis_status": "insufficient_evidence"}, "model_abstained"),
    ],
)
def test_abstention_discards_claim_even_at_high_confidence(changes, reason):
    current = CurrentEvidence.collect(23, "checkout pool full", [], None)
    result = current.verify(diagnosis(**changes), "change_suspected")
    assert result.diagnosis_status == "insufficient_evidence"
    assert reason in result.evidence_checks
    assert result.cause_code is None and result.root_cause_confidence == 0
    assert result.root_cause_hypothesis == "The cause is unknown."
    assert not result.citations and not result.cited_evidence_ids
    assert result.next_check and (
        "deployment" in result.next_check or "conflicting" in result.next_check
    )


@pytest.mark.parametrize(
    ("window", "metric", "value"),
    [
        (1, "error_fraction", 0.75),
        (1, "error_fraction", 0.250001),
        (1, "error_count", 3),
        (0, "error_fraction", 0),
    ],
)
def test_one_bad_measurement_invalidates_whole_diagnosis(
    scope, metrics, window, metric, value
):
    current = CurrentEvidence.collect(23, "pool full", [metrics], scope)
    result = current.verify(
        diagnosis(
            citations=[
                {"evidence_id": "alert-23", "excerpt": "pool full"},
                {
                    "evidence_id": metrics.observations[window].evidence_id,
                    "metric": metric,
                    "value": value,
                },
            ]
        ),
        "impact_unknown",
    )
    assert result.diagnosis_status == "insufficient_evidence"
    assert result.evidence_checks == ["excerpt_match", "metric_mismatch"]
    assert result.next_check and "error rates" in result.next_check


def test_disagreeing_measurements_block_even_an_alert_only_claim(scope, metrics):
    changed = metrics.model_dump()
    changed["observations"][1]["value"].update(error_count=3, error_fraction=0.75)
    other = type(metrics).model_validate(changed)
    current = CurrentEvidence.collect(23, "pool full", [metrics, other], scope)
    result = current.verify(diagnosis(), "impact_unknown")
    assert result.diagnosis_status == "insufficient_evidence"
    assert "contradiction" in result.evidence_checks


def test_same_text_from_another_fixture_cannot_supply_current_evidence(scope, metrics):
    foreign = scope.model_copy(update={"fixture_id": "other-case"})
    current = CurrentEvidence.collect(23, "pool full", [metrics], foreign)
    assert metrics.observations[1].evidence_id not in current.render()
    assert (
        current.verify(diagnosis(), "cause_unknown").diagnosis_status
        == "insufficient_evidence"
    )


@pytest.mark.parametrize("value", [True, "0.25", float("nan")])
def test_metrics_require_finite_numbers(value):
    with pytest.raises(ValidationError):
        diagnosis(
            citations=[
                {"evidence_id": "metric-1", "metric": "error_fraction", "value": value}
            ]
        )


def test_citation_canary_never_enters_checkpoints():
    proposal = diagnosis(
        citations=[
            {"evidence_id": "private@example.test", "excerpt": "password=canary"}
        ]
    )
    assert "canary" not in proposal.model_dump_json()
    assert "private@" not in proposal.model_dump_json()


def test_hidden_text_cannot_be_cited_after_packing():
    evidence = CurrentEvidence.collect(
        23, "x" * 1000 + "pool full", [], None
    ).for_prompt()
    assert "pool full" not in evidence.render()
    assert (
        evidence.verify(diagnosis(), "cause_unknown").diagnosis_status
        == "insufficient_evidence"
    )
