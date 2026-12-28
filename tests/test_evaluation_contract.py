from datetime import UTC, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from evaluation.case_contract import (
    Alert,
    CaseTelemetry,
    Reference,
    SplitManifest,
    validate_split,
)
from evaluation.run_contract import (
    Prediction,
    ReviewRecord,
    RunRecord,
    validate_prediction_evidence,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "evaluation" / "examples"


@pytest.fixture
def example():
    manifest = SplitManifest.model_validate_json(
        (EXAMPLE / "manifest.json").read_bytes()
    )
    alerts = TypeAdapter(tuple[Alert, ...]).validate_json(
        (EXAMPLE / "alerts.json").read_bytes()
    )
    telemetry = TypeAdapter(tuple[CaseTelemetry, ...]).validate_json(
        (EXAMPLE / "telemetry.json").read_bytes()
    )
    references = TypeAdapter(tuple[Reference, ...]).validate_json(
        (EXAMPLE / "references.json").read_bytes()
    )
    return manifest, alerts, telemetry, references


def test_counted_manifest_matches_inventory_and_references(example):
    manifest, alerts, telemetry, references = example
    counts = {
        "cases": 1,
        "families": 1,
        "diagnosable": 1,
        "insufficient": 0,
        "severity": {"P1": 0, "P2": 1, "P3": 0, "P4": 0},
    }
    data = manifest.model_dump() | {"counts": counts}
    counted = SplitManifest.model_validate(data)
    validate_split(counted, alerts, telemetry, references)

    with pytest.raises(ValidationError, match="counts differ from case inventory"):
        SplitManifest.model_validate(data | {"counts": counts | {"families": 2}})

    mismatched = SplitManifest.model_validate(
        data | {"counts": counts | {"diagnosable": 0, "insufficient": 1}}
    )
    with pytest.raises(ValueError, match="counts differ from references"):
        validate_split(mismatched, alerts, telemetry, references)

    mismatched = SplitManifest.model_validate(
        data | {"counts": counts | {"severity": {"P1": 1, "P2": 0, "P3": 0, "P4": 0}}}
    )
    with pytest.raises(ValueError, match="counts differ from references"):
        validate_split(mismatched, alerts, telemetry, references)


def test_duplicate_manifest_case_ids_are_rejected(example):
    manifest, _, _, _ = example
    data = manifest.model_dump()
    data["cases"] = (*data["cases"], data["cases"][0])
    with pytest.raises(ValidationError, match="Duplicate manifest case ID"):
        SplitManifest.model_validate(data)


@pytest.mark.parametrize("index", [1, 2, 3])
def test_duplicate_record_case_ids_are_rejected(example, index):
    bundle = list(example)
    bundle[index] = (*bundle[index], bundle[index][0])
    with pytest.raises(ValueError, match="Duplicate .* case ID"):
        validate_split(*bundle)


def test_duplicate_evidence_ids_are_rejected(example):
    _, _, telemetry, _ = example
    data = telemetry[0].model_dump()
    data["records"] = (*data["records"], data["records"][0])
    with pytest.raises(ValidationError, match="Duplicate telemetry evidence ID"):
        CaseTelemetry.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [("severity", "P5"), ("acceptable_tool_sets", (("create_github_issue",),))],
)
def test_invalid_priority_and_tools_are_rejected(example, field, value):
    _, _, _, references = example
    data = references[0].model_dump()
    data[field] = value
    with pytest.raises(ValidationError, match=field):
        Reference.model_validate(data)


def test_reference_must_resolve_supporting_evidence(example):
    manifest, alerts, telemetry, references = example
    data = references[0].model_dump()
    data["supporting_facts"] = [
        {"evidence_id": "missing", "fact": "Synthetic observation"}
    ]
    with pytest.raises(ValueError, match="Unknown supporting evidence.*missing"):
        validate_split(manifest, alerts, telemetry, (Reference.model_validate(data),))


def test_abstention_cannot_claim_a_cause():
    with pytest.raises(ValidationError, match="Abstention cannot claim a cause"):
        Prediction.model_validate(
            {
                "case_id": "case-a9f8",
                "status": "insufficient_evidence",
                "severity": "P2",
                "cause_code": "pool_exhaustion",
                "recommendation": "Check pool utilization.",
            }
        )


@pytest.mark.parametrize(
    "change",
    [
        {"expected": {"severity": "P2"}},
        {"sanitized_log": "Synthetic alert\nExpected cause: database pool saturation"},
        {"observed_impact": "Ground truth severity = P2"},
        {"sanitized_log": "The answer is pool_exhaustion."},
    ],
)
def test_rejects_expected_labels_in_model_input(example, change):
    _, alerts, _, _ = example
    with pytest.raises(ValidationError):
        Alert.model_validate(alerts[0].model_dump() | change)


def test_example_records_round_trip(example):
    manifest, alerts, telemetry, references = example
    validate_split(manifest, alerts, telemetry, references)
    run = RunRecord.model_validate_json((EXAMPLE / "run.json").read_bytes())
    review = ReviewRecord.model_validate_json((EXAMPLE / "review.json").read_bytes())
    validate_prediction_evidence(
        run.prediction,
        {alerts[0].case_id, *(entry.evidence_id for entry in telemetry[0].records)},
    )

    for record in (manifest, *alerts, *telemetry, *references, run, review):
        assert type(record).model_validate_json(record.model_dump_json()) == record
        assert record.schema_version == 1

    assert alerts[0].incident_at.tzinfo is UTC
    assert all(
        entry.timestamp.utcoffset() == timedelta(0) for entry in telemetry[0].records
    )
    assert run.started_at.tzinfo is UTC
    assert run.attempts[0].model_version == "gemini-3.1-flash-lite"
    assert run.attempts[0].usage is not None
    assert run.attempts[0].usage.thinking_tokens is None
    assert run.prediction.failure_code is None
    assert review.rubric_version == "v1"
    for name, digest in manifest.digests:
        assert sha256((EXAMPLE / f"{name}.json").read_bytes()).hexdigest() == digest


def test_missing_case_record_is_rejected(example):
    manifest, alerts, telemetry, _ = example
    with pytest.raises(ValueError, match="reference case IDs differ from manifest"):
        validate_split(manifest, alerts, telemetry, ())


def test_diagnosable_reference_requires_supporting_facts(example):
    _, _, _, references = example
    data = references[0].model_dump() | {"supporting_facts": ()}
    with pytest.raises(ValidationError, match="accepted causes and supporting facts"):
        Reference.model_validate(data)


def test_reference_tool_sets_have_exact_minimal_alternatives(example):
    _, _, _, references = example
    data = references[0].model_dump()
    alternatives = (
        ("search_logs", "list_deployments"),
        ("get_service_metrics", "list_deployments"),
    )
    assert (
        Reference.model_validate(
            data | {"acceptable_tool_sets": alternatives}
        ).acceptable_tool_sets
        == alternatives
    )
    assert Reference.model_validate(
        data | {"acceptable_tool_sets": ((),)}
    ).acceptable_tool_sets == ((),)
    with pytest.raises(ValidationError, match="tool sets must be minimal"):
        Reference.model_validate(
            data | {"acceptable_tool_sets": (("search_logs",), alternatives[0])}
        )


def test_prediction_evidence_requires_an_exposed_id():
    prediction = Prediction(
        case_id="c-7f38d0",
        status="diagnosed",
        hypothesis="Baseline free-text hypothesis.",
        severity="P2",
        evidence_ids=("ev-hidden",),
    )
    assert prediction.cause_code is None
    assert prediction.tool_actions is None
    with pytest.raises(ValueError, match="Unknown prediction evidence.*ev-hidden"):
        validate_prediction_evidence(prediction, {"ev-exposed"})
    validate_prediction_evidence(prediction, {"ev-hidden"})


def test_telemetry_cannot_carry_scoring_labels(example):
    _, _, telemetry, _ = example
    data = telemetry[0].model_dump()
    data["records"][0]["message"] = (
        "Observed a timeout. Reference cause = dependency_timeout."
    )
    with pytest.raises(ValidationError, match="contains an evaluation label"):
        CaseTelemetry.model_validate(data)


def test_observable_failure_language_and_utc_offsets_are_accepted(example):
    _, alerts, _, _ = example
    data = alerts[0].model_dump() | {
        "incident_at": "2026-06-15T15:45:00+05:30",
        "sanitized_log": "The engine reported a deadlock while updating a checkout row.",
    }
    alert = Alert.model_validate(data)
    assert alert.incident_at == alerts[0].incident_at
    assert alert.incident_at.tzinfo is UTC
    assert alert.sanitized_log == data["sanitized_log"]
    with pytest.raises(ValidationError, match="timezone"):
        Alert.model_validate(data | {"incident_at": "2026-06-15T10:15:00"})


@pytest.mark.parametrize(
    "status", ["provider_error", "quota_paused", "invalid_response"]
)
def test_failed_predictions_carry_a_failure_status(status):
    data = {
        "case_id": "c-7f38d0",
        "status": status,
        "failure_code": "EXAMPLE_FAILURE",
        "tool_actions": [],
    }
    result = Prediction.model_validate(data)
    assert result.severity is None
    assert result.tool_actions == ()
    with pytest.raises(ValidationError, match="requires a failure code"):
        Prediction.model_validate(data | {"failure_code": None})


def test_run_count_and_schema_version_are_validated():
    run = RunRecord.model_validate_json((EXAMPLE / "run.json").read_bytes())
    data = run.model_dump()
    with pytest.raises(ValidationError, match="Request count must match"):
        RunRecord.model_validate(data | {"request_count": 2})
    with pytest.raises(ValidationError, match="schema_version"):
        RunRecord.model_validate(data | {"schema_version": 2})
