import json
import re
from collections import Counter, defaultdict
from datetime import timedelta
from difflib import SequenceMatcher
from hashlib import sha256
from itertools import combinations
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from evaluation.case_contract import (
    Alert,
    CaseTelemetry,
    CauseCode,
    Reference,
    SplitManifest,
    validate_split,
)

ROOT = Path(__file__).resolve().parents[1]
DEVELOPMENT = ROOT / "evaluation" / "development"
LOOKBACK = {"log": 15, "request_sample": 15, "deployment": 60}


@pytest.fixture(scope="module")
def corpus():
    manifest = SplitManifest.model_validate_json(
        (DEVELOPMENT / "manifest.json").read_bytes()
    )
    alerts = TypeAdapter(tuple[Alert, ...]).validate_json(
        (DEVELOPMENT / "alerts.json").read_bytes()
    )
    telemetry = TypeAdapter(tuple[CaseTelemetry, ...]).validate_json(
        (DEVELOPMENT / "telemetry.json").read_bytes()
    )
    references = TypeAdapter(tuple[Reference, ...]).validate_json(
        (DEVELOPMENT / "references.json").read_bytes()
    )
    return manifest, alerts, telemetry, references


def test_development_inventory_and_file_digests(corpus):
    manifest, alerts, telemetry, references = corpus
    validate_split(manifest, alerts, telemetry, references)

    assert manifest.split == "development"
    assert len({alert.case_id for alert in alerts}) == 60
    assert tuple(case.case_id for case in manifest.cases) == tuple(
        alert.case_id for alert in alerts
    )
    assert Counter(reference.diagnosable for reference in references) == {
        True: 45,
        False: 15,
    }
    assert Counter(reference.severity for reference in references) == {
        "P1": 15,
        "P2": 15,
        "P3": 15,
        "P4": 15,
    }
    for name, digest in manifest.digests:
        assert sha256((DEVELOPMENT / f"{name}.json").read_bytes()).hexdigest() == digest


def test_independent_families_with_three_diagnoses_and_one_insufficient(corpus):
    manifest, _, _, references = corpus
    reference_by_id = {reference.case_id: reference for reference in references}
    by_family = defaultdict(list)
    for case in manifest.cases:
        by_family[case.family_id].append(reference_by_id[case.case_id])

    family_causes = []
    assert len(by_family) == 15
    for cases in by_family.values():
        assert Counter(reference.diagnosable for reference in cases) == {
            True: 3,
            False: 1,
        }
        causes = {
            code for reference in cases for code in reference.accepted_cause_codes
        }
        assert len(causes) == 1
        family_causes.append(causes.pop())
    assert len(set(family_causes)) == 15


def test_tool_coverage_benign_outcomes_and_missing_telemetry(corpus):
    _, alerts, telemetry, references = corpus
    tool_sets = {
        frozenset(tools)
        for reference in references
        for tools in reference.acceptable_tool_sets
    }
    assert set().union(*tool_sets) == {
        "search_logs",
        "get_service_metrics",
        "list_deployments",
    }
    assert any(len(tools) > 1 for tools in tool_sets)
    assert frozenset() in tool_sets
    benign = [
        reference
        for reference in references
        if CauseCode.EXPECTED_REJECTION in reference.accepted_cause_codes
    ]
    assert len(benign) == 3
    assert all(
        reference.severity == "P4" and () in reference.acceptable_tool_sets
        for reference in benign
    )

    incomplete = {
        reference.case_id for reference in references if not reference.diagnosable
    }
    empty = {fixture.case_id for fixture in telemetry if not fixture.records}
    assert empty and empty <= incomplete

    alert_by_id = {alert.case_id: alert for alert in alerts}
    cross_service = cross_environment = False
    for fixture in telemetry:
        alert = alert_by_id[fixture.case_id]
        cross_service |= any(
            record.service != alert.service for record in fixture.records
        )
        cross_environment |= any(
            record.service == alert.service and record.environment != alert.environment
            for record in fixture.records
        )
    assert cross_service and cross_environment


def test_supporting_evidence_is_in_scope_and_retrievable(corpus):
    _, alerts, telemetry, references = corpus
    alert_by_id = {alert.case_id: alert for alert in alerts}
    telemetry_by_id = {fixture.case_id: fixture for fixture in telemetry}
    for reference in references:
        alert = alert_by_id[reference.case_id]
        records = {
            record.evidence_id: record
            for record in telemetry_by_id[reference.case_id].records
        }
        for fact in reference.supporting_facts:
            if fact.evidence_id == alert.case_id:
                continue
            record = records[fact.evidence_id]
            assert (record.service, record.environment) == (
                alert.service,
                alert.environment,
            )
            assert (
                timedelta(0)
                <= alert.incident_at - record.timestamp
                <= timedelta(minutes=LOOKBACK[record.kind])
            )

        if reference.diagnosable and any(
            "get_service_metrics" in tools for tools in reference.acceptable_tool_sets
        ):
            ages = [
                alert.incident_at - record.timestamp
                for record in records.values()
                if record.kind == "request_sample"
                and record.service == alert.service
                and record.environment == alert.environment
            ]
            assert any(
                timedelta(minutes=5) < age <= timedelta(minutes=15) for age in ages
            )
            assert any(timedelta(0) <= age <= timedelta(minutes=5) for age in ages)


def normalize(text: str) -> list[str]:
    return re.findall(r"[a-z]+", text.lower())


def test_history_contains_one_distinct_same_signature_distractor_per_family(corpus):
    manifest, alerts, _, references = corpus
    history = json.loads((DEVELOPMENT / "postmortems.json").read_bytes())
    inherited = json.loads((ROOT / "postmortems.json").read_bytes())
    family_by_id = {case.case_id: case.family_id for case in manifest.cases}
    references_by_id = {reference.case_id: reference for reference in references}
    signatures = {
        (alert.service, alert.sanitized_log.split(" — ", 1)[0]): alert
        for alert in alerts
    }
    history_keys = {(row["service_name"], row["error_type"]) for row in history}
    assert len(history_keys) == len(history) == 15
    assert history_keys <= signatures.keys()
    assert len({family_by_id[signatures[key].case_id] for key in history_keys}) == 15
    assert all(
        references_by_id[signatures[key].case_id].diagnosable for key in history_keys
    )

    texts = [normalize(alert.sanitized_log) for alert in alerts]
    seed_texts = [normalize(row["summary"]) for row in (*history, *inherited)]
    assert all(
        SequenceMatcher(None, a, b).ratio() < 0.85 for a, b in combinations(texts, 2)
    )
    assert all(
        SequenceMatcher(None, alert, summary).ratio() < 0.85
        for alert in texts
        for summary in seed_texts
    )


def test_blind_review_covers_final_cases_and_resolves_disagreements(corpus):
    manifest, _, _, references = corpus
    review = json.loads((DEVELOPMENT / "review.json").read_bytes())
    assert review["dataset_version"] == manifest.dataset_version
    assert review["case_count"] == len(manifest.cases) == len(review["judgments"])
    assert review["reviewer"]["type"] == "automated"
    assert review["adjudicated_by"]
    assert len(review["reviewer"]["model_digest"]) == 64
    for name in ("alerts", "telemetry", "references", "postmortems"):
        assert (
            review["digests"][name]
            == sha256((DEVELOPMENT / f"{name}.json").read_bytes()).hexdigest()
        )

    judgments = {row["case_id"]: row for row in review["judgments"]}
    assert judgments.keys() == {case.case_id for case in manifest.cases}
    assert set(review["rechecked_case_ids"]) <= judgments.keys()
    counts: Counter[str] = Counter()
    for reference in references:
        judgment = judgments[reference.case_id]
        assert judgment["severity"] in ("P1", "P2", "P3", "P4")
        assert judgment["reason"].strip()
        if judgment["cause_code"] is not None:
            CauseCode(judgment["cause_code"])
        severity_agrees = judgment["severity"] == reference.severity
        diagnosability_agrees = (
            judgment["cause_code"] is not None
        ) == reference.diagnosable
        cause_agrees = (
            judgment["cause_code"] in reference.accepted_cause_codes
            if reference.diagnosable
            else judgment["cause_code"] is None
        )
        joint_agreement = severity_agrees and cause_agrees
        counts.update(
            {
                "severity": severity_agrees,
                "diagnosability": diagnosability_agrees,
                "cause_or_abstention": cause_agrees,
                "severity_and_cause_or_abstention": joint_agreement,
            }
        )
        if not joint_agreement:
            assert judgment["adjudication"].strip()
            counts["adjudicated"] += 1
    assert review["agreement"] == dict(counts)
