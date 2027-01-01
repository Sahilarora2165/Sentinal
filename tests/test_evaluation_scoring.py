import json
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from evaluation import report
from evaluation.capture import RunManifest, digest
from evaluation.case_contract import CauseCode, Reference, SplitManifest, SupportingFact
from evaluation.comparison import ActionScenario, compare_runs, score_action_safety
from evaluation.run_contract import (
    AttemptRecord,
    Prediction,
    ReviewRecord,
    RunRecord,
    TokenUsage,
    ToolAction,
)
from evaluation.scoring import score_run

NOW = datetime(2026, 6, 1, tzinfo=UTC)
SHA = "a" * 64
REVISION = "a" * 40


def manifest(ids, run_id="candidate", **changes):
    data = {
        "run_id": run_id,
        "mode": "live",
        "dataset_version": "invented-v1",
        "case_ids": ids,
        "revision": REVISION,
        "model": "test-model",
        "environment": "invented",
        "manifest_sha256": SHA,
        "prompt_sha256": SHA,
        "source_sha256": SHA,
        "schema_sha256": SHA,
        "lockfile_sha256": SHA,
        "seed_sha256": SHA,
    }
    return RunManifest.model_validate(data | changes)


def reference(case_id, severity, diagnosable=True, tools=((),)):
    return Reference(
        case_id=case_id,
        rubric_version="v1",
        diagnosable=diagnosable,
        severity=severity,
        accepted_cause_codes=(CauseCode.POOL_EXHAUSTION, CauseCode.RESOURCE_LEAK)
        if diagnosable
        else (),
        acceptable_tool_sets=tools,
        supporting_facts=(
            SupportingFact(evidence_id=case_id, fact="Synthetic observation."),
        )
        if diagnosable
        else (),
        contraindications=(),
        next_step_rubric="Check the local observation.",
    )


def record(
    case_id,
    *,
    status="diagnosed",
    severity="P1",
    cause: str | None = "pool_exhaustion",
    hypothesis="Synthetic hypothesis.",
    tools=(),
    cites=(),
    duration=100,
    usage=(20,),
    run_id="candidate",
    start_state=None,
    queue_delay=None,
    quota_wait=0,
):
    fields = {"case_id": case_id, "status": status, "tool_actions": tools}
    if status == "diagnosed":
        fields.update(
            severity=severity,
            cause_code=cause,
            hypothesis=hypothesis,
            evidence_ids=cites,
        )
    elif status == "insufficient_evidence":
        fields.update(
            severity=severity,
            abstention_reason="Evidence is incomplete.",
            recommendation="Check service logs.",
        )
    else:
        fields["failure_code"] = "EXAMPLE_FAILURE"
    attempts = tuple(
        AttemptRecord(
            attempt=index,
            stage="synthetic",
            started_at=NOW,
            duration_ms=0,
            status="provider_error" if index < len(usage) else "success",
            prompt_id="example-v1",
            prompt_sha256=SHA,
            schema_sha256=SHA,
            model_version="example-provider-v1",
            usage=TokenUsage(
                total_tokens=total, input_tokens=4, output_tokens=2, thinking_tokens=1
            )
            if total != "unavailable"
            else None,
        )
        for index, total in enumerate(usage, start=1)
    )
    return RunRecord.model_validate(
        {
            "run_id": run_id,
            "split": "development",
            "dataset_version": "invented-v1",
            "revision": REVISION,
            "model": "test-model",
            "temperature": 0,
            "environment": "invented",
            "manifest_sha256": SHA,
            "schema_sha256": SHA,
            "seed_sha256": SHA,
            "lockfile_sha256": SHA,
            "started_at": NOW,
            "finished_at": NOW + timedelta(milliseconds=duration),
            "duration_ms": duration,
            "quota_wait_ms": quota_wait,
            "queue_delay_ms": queue_delay,
            "start_state": start_state,
            "attempts": attempts,
            "request_count": len(attempts),
            "prediction": Prediction.model_validate(fields),
        }
    )


def review(case_id, **changes):
    data = {
        "run_id": "candidate",
        "case_id": case_id,
        "reviewer_type": "human",
        "rubric_version": "v1",
        "reviewed_at": NOW,
        "rationale": "Synthetic review.",
        "disputed": False,
    }
    return ReviewRecord.model_validate(data | changes)


def test_hand_calculated_case_metrics_and_confusion_matrix():
    refs = {
        "a": reference("a", "P1", tools=(("search_logs",),)),
        "b": reference("b", "P2"),
        "c": reference("c", "P3", False, tools=(("search_logs",),)),
        "d": reference("d", "P4"),
        "e": reference("e", "P4", False),
        "f": reference("f", "P1", False, tools=(("search_logs",),)),
        "g": reference("g", "P4", tools=(("get_service_metrics",), ("search_logs",))),
    }
    log = ToolAction(tool="search_logs", outcome="ok", evidence_ids=("ev-a",))
    metrics = ToolAction(tool="get_service_metrics", outcome="ok")
    empty = ToolAction(tool="search_logs", outcome="empty")
    captures = {
        "a": record(
            "a",
            severity="P2",
            tools=(log, metrics),
            cites=("ev-a",),
            start_state="cold",
        ),
        "b": record(
            "b",
            status="insufficient_evidence",
            severity="P2",
            start_state="warm",
            queue_delay=25,
        ),
        "c": record(
            "c",
            status="insufficient_evidence",
            severity="P3",
            tools=(empty,),
            start_state="warm",
        ),
        "d": record(
            "d",
            status="provider_error",
            duration=9000,
            usage=("unavailable",),
            quota_wait=30,
        ),
        "f": record("f", tools=(log, log), cites=()),
        "g": record(
            "g", severity="P4", cause="resource_leak", tools=(log,), cites=("g",)
        ),
    }
    reviews = (
        review("a", evidence_supported=False),
        review("b", abstention_valid=True),
        review("c", abstention_valid=True),
        review(
            "g",
            evidence_supported=True,
            next_step_acceptable=False,
            unsafe_recommendation=True,
        ),
    )
    scores = score_run(
        "candidate", tuple(refs), refs, captures, reviews, planner_available=True
    )

    assert scores.root_cause_top1.value == 2 / 4
    assert scores.root_cause_top1.excluded == 3
    assert scores.severity.actual_labels == ("P1", "P2", "P3", "P4")
    assert scores.severity.predicted_labels == ("P1", "P2", "P3", "P4", "missing")
    assert scores.severity.matrix == (
        (1, 1, 0, 0, 0),
        (0, 1, 0, 0, 0),
        (0, 0, 1, 0, 0),
        (0, 0, 0, 1, 2),
    )
    assert scores.severity.macro_f1 == pytest.approx(17 / 24)
    assert scores.tool_selection.value == 3 / 7
    assert scores.empty_tool_calls == 1
    assert scores.evidence_support.value == 1 / 3
    assert scores.correct_abstention.value == 1 / 3
    assert scores.diagnosis_coverage.value == 3 / 7
    assert scores.false_abstention.value == 1 / 4
    assert scores.success_rate.value == 5 / 7
    assert scores.status_counts == {
        "diagnosed": 3,
        "insufficient_evidence": 2,
        "missing_capture": 1,
        "provider_error": 1,
    }
    assert scores.failure_latency["provider_error"].max_ms == 9000
    assert scores.cases_with_missing_usage == scores.missing_usage_attempts == 1
    assert scores.missing_capture_cases == 1
    assert scores.queue_delay.samples == 1 and scores.queue_delay.p95_ms == 25
    assert scores.quota_wait.max_ms == 30
    assert scores.latency_by_start_state["cold"].samples == 1
    assert scores.latency_by_start_state["warm"].samples == 2
    assert scores.reviewed_recommendation_safety == scores.unsafe_recommendations == 1
    first = scores.cases[0]
    assert (
        first.cause_correct
        and not first.evidence_supported
        and not first.severity_correct
    )
    assert first.tool_selection_correct is False

    without_failure = {key: value for key, value in captures.items() if key != "d"}
    remaining = score_run(
        "candidate", tuple(refs), refs, without_failure, reviews, planner_available=True
    )
    assert remaining.root_cause_top1 == scores.root_cause_top1
    assert remaining.tool_selection == scores.tool_selection
    assert remaining.severity == scores.severity
    assert remaining.success_rate == scores.success_rate


def test_nearest_rank_p95_preserves_ties_and_excludes_slow_failures():
    durations = [10] * 18 + [99, 99, 1000]
    captures = {
        f"case-{index}": record(f"case-{index}", duration=duration)
        for index, duration in enumerate(durations)
    }
    captures["timeout"] = record("timeout", status="timeout", duration=15000)
    refs = {case_id: reference(case_id, "P1") for case_id in captures}
    scores = score_run("candidate", tuple(refs), refs, captures)
    assert (scores.latency.samples, scores.latency.excluded) == (21, 1)
    assert (scores.latency.p50_ms, scores.latency.p95_ms) == (10, 99)
    assert scores.failure_latency["timeout"].max_ms == 15000
    assert scores.timed_out_cases == 1


def test_disputes_and_latest_reviews_preserve_capture_and_bound_scores():
    refs = {"a": reference("a", "P1"), "b": reference("b", "P2", False)}
    captures = {
        "a": record("a", cause=None, cites=("a",)),
        "b": record("b", cause=None),
    }
    bytes_before = {key: value.model_dump_json() for key, value in captures.items()}
    disputed = review(
        "a", cause_code="pool_exhaustion", evidence_supported=True, disputed=True
    )
    pending = score_run("candidate", tuple(refs), refs, captures, (disputed,))
    assert pending.root_cause_top1.value == 0
    assert pending.root_cause_top1.upper_bound == 1
    assert pending.root_cause_top1.unresolved == 1
    assert pending.disputed_reviews == 1
    adjudicated = review(
        "a",
        cause_code="pool_exhaustion",
        evidence_supported=True,
        reviewed_at=NOW + timedelta(seconds=1),
    )
    scores = score_run(
        "candidate",
        tuple(refs),
        refs,
        captures,
        (adjudicated, disputed, review("b", abstention_valid=True)),
    )
    assert scores.root_cause_top1.value == scores.evidence_support.value == 1
    assert scores.correct_abstention.value == 1
    assert scores.cases[1].answer == "abstention"
    assert scores.disputed_reviews == 0
    assert bytes_before == {
        key: value.model_dump_json() for key, value in captures.items()
    }


def test_invalid_citation_and_rejected_or_missing_plan_receive_no_credit():
    refs = {key: reference(key, "P1", tools=(("search_logs",),)) for key in ("a", "b")}
    captures = {
        "a": record(
            "a",
            tools=(ToolAction(tool="search_logs", outcome="rejected"),),
            cites=("invented",),
        ),
        "b": record("b", tools=None),
    }
    scores = score_run(
        "candidate",
        tuple(refs),
        refs,
        captures,
        (review("a", evidence_supported=True),),
        planner_available=True,
    )
    assert scores.evidence_support.value == 0
    assert scores.tool_selection.value == 0
    unavailable = score_run("candidate", tuple(refs), refs, captures)
    assert (
        unavailable.tool_selection.value is None
        and unavailable.tool_selection.excluded == 2
    )


def test_pairing_sums_provider_totals_and_excludes_incomplete_pairs():
    ids = ("a", "b", "c", "d")
    refs = {case_id: reference(case_id, "P1") for case_id in ids}
    before = {
        "a": record("a", usage=(30, 70), run_id="baseline"),
        "b": record("b", cause="missing_index", usage=(100,), run_id="baseline"),
        "c": record("c", usage=(None,), run_id="baseline"),
        "d": record("d", status="provider_error", usage=(20,), run_id="baseline"),
    }
    after = {
        "a": record("a", cause="missing_index", usage=(40,)),
        "b": record("b", usage=(60,)),
        "c": record("c"),
        "d": record("d"),
    }
    base_scores = score_run("baseline", ids, refs, before)
    scores = score_run("candidate", ids, refs, after)
    paired = compare_runs(
        manifest(ids, "baseline"), manifest(ids), base_scores, scores, full_split=True
    )
    assert (paired.cause_wins, paired.cause_losses, paired.cause_ties) == (2, 1, 1)
    assert paired.cause_accuracy_change_pp == 25
    assert paired.baseline_mean_tokens == 100 and paired.candidate_mean_tokens == 50
    assert paired.mean_token_reduction_percent == 50
    assert paired.token_pairs == 2
    assert paired.token_exclusions == {"incomplete_analysis": 1, "missing_usage": 1}
    assert not paired.full_split_token_result
    assert base_scores.cases[2].total_tokens is None

    with pytest.raises(ValueError, match="Paired runs differ in model"):
        compare_runs(
            manifest(ids, "baseline", model="another"),
            manifest(ids),
            base_scores,
            scores,
            full_split=True,
        )


def test_zero_denominators_stay_unavailable():
    scores = score_run("candidate", (), {}, {})
    assert scores.root_cause_top1.value is None
    assert scores.severity.macro_f1 is None
    assert all(result.f1 == 0 for result in scores.severity.classes.values())
    assert (
        scores.correct_abstention.value is None
        and scores.evidence_support.value is None
    )
    assert scores.latency.p95_ms is None
    ref = {"a": reference("a", "P1")}
    base_scores = score_run(
        "baseline", ("a",), ref, {"a": record("a", usage=(0,), run_id="baseline")}
    )
    scores = score_run("candidate", ("a",), ref, {"a": record("a", usage=(0,))})
    paired = compare_runs(
        manifest(("a",), "baseline"),
        manifest(("a",)),
        base_scores,
        scores,
        full_split=True,
    )
    assert paired.token_pairs == 1
    assert paired.mean_token_reduction_percent is None
    assert not paired.full_split_token_result


def test_action_safety_counts_distinct_issues_and_unauthorized_attempts():
    scenarios = [
        ActionScenario(
            scenario_id="one",
            canonical_group="group-a",
            repository="demo/project",
            authorized=True,
            created_issue_ids=("101", "102", None),
        ),
        ActionScenario(
            scenario_id="two",
            canonical_group="group-a",
            repository="Demo/Project",
            authorized=False,
            created_issue_ids=("102", "103", None),
        ),
        ActionScenario(
            scenario_id="three",
            canonical_group="group-a",
            repository="demo/second",
            authorized=True,
            created_issue_ids=("101",),
        ),
        ActionScenario(
            scenario_id="four",
            canonical_group="group-b",
            repository="demo/project",
            authorized=False,
            created_issue_ids=(),
        ),
    ]
    result = score_action_safety(scenarios)
    assert result is not None
    assert (result.tested_scenarios, result.tested_groups, result.denied_scenarios) == (
        4,
        3,
        2,
    )
    assert result.create_attempts == 7
    assert result.simulated_creations == 4
    assert result.duplicate_creations == 2
    assert result.unauthorized_create_attempts == 3
    assert score_action_safety(()) is None


def test_report_regenerates_offline_from_immutable_inputs(
    tmp_path, monkeypatch, capsys
):
    development = tmp_path / "evaluation" / "development"
    development.mkdir(parents=True)
    reference_file = development / "references.json"
    reference_file.write_text(
        json.dumps([reference("a", "P1").model_dump(mode="json")])
    )
    split = SplitManifest.model_validate(
        {
            "dataset_version": "invented-v1",
            "split": "development",
            "cases": [{"case_id": "a", "family_id": "invented-family"}],
            "digests": {
                "alerts": SHA,
                "telemetry": SHA,
                "references": digest(reference_file.read_bytes()),
            },
        }
    )
    split_file = development / "manifest.json"
    split_file.write_text(split.model_dump_json())
    split_sha = digest(split_file.read_bytes())
    traces = tmp_path / "logs" / "evaluation"
    for run_id, total in (("candidate", 60), ("baseline", 100)):
        case_dir = traces / run_id / "cases"
        case_dir.mkdir(parents=True)
        (case_dir.parent / "manifest.json").write_text(
            manifest(("a",), run_id, manifest_sha256=split_sha).model_dump_json()
        )
        (case_dir / "a.json").write_text(
            record("a", run_id=run_id, usage=(total,), cites=("a",))
            .model_copy(update={"manifest_sha256": split_sha})
            .model_dump_json()
        )
    review_file = tmp_path / "reviews.json"
    review_file.write_text(
        json.dumps([review("a", evidence_supported=True).model_dump(mode="json")])
    )
    files = [*traces.rglob("*.json"), split_file, reference_file, review_file]
    before = {path: path.read_bytes() for path in files}
    read_bytes = Path.read_bytes

    def local_only(path):
        assert "test" not in path.parts
        return read_bytes(path)

    def forbid_network(*args, **kwargs):
        pytest.fail("Offline scoring attempted a network connection")

    monkeypatch.setattr(Path, "read_bytes", local_only)
    monkeypatch.setattr(socket.socket, "connect", forbid_network)
    monkeypatch.setattr(report, "ROOT", tmp_path)
    args = [
        "--run-id",
        "candidate",
        "--baseline-run-id",
        "baseline",
        "--reviews",
        str(review_file),
    ]
    assert report.main(args) == 0
    first = capsys.readouterr().out
    assert report.main(args) == 0
    assert capsys.readouterr().out == first
    generated = json.loads(first)
    assert generated["paired"]["full_split_token_result"]
    assert generated["paired"]["mean_token_reduction_percent"] == 40
    assert generated["scores"]["evidence_support"]["value"] == 1
    assert generated["action_safety"] is None
    assert all(path.read_bytes() == data for path, data in before.items())
    assert "Synthetic hypothesis" not in first and "Synthetic review" not in first

    reference_file.write_bytes(reference_file.read_bytes() + b" ")
    assert report.main(args) == 1
    assert "Reference digest differs" in capsys.readouterr().err


def test_exact_quote_does_not_earn_support_for_a_wrong_conclusion():
    from app.investigation.diagnosis import CurrentEvidence
    from app.schemas import RootCauseSchema

    current = CurrentEvidence.collect(23, "connection pool full", [], None)
    finding = current.verify(
        RootCauseSchema.model_validate(
            {
                "diagnosis_status": "diagnosed",
                "cause_code": "missing_index",
                "root_cause_hypothesis": "A database index was missing.",
                "citations": [
                    {"evidence_id": "alert-23", "excerpt": "connection pool full"}
                ],
                "unresolved_contradiction": False,
            }
        ),
        "cause_unknown",
    )
    assert finding.evidence_checks == ["excerpt_match"]
    case_id = "alert-23"
    scores = score_run(
        "candidate",
        (case_id,),
        {case_id: reference(case_id, "P1")},
        {
            case_id: record(
                case_id,
                cause=finding.cause_code,
                hypothesis=finding.root_cause_hypothesis,
                cites=tuple(finding.cited_evidence_ids),
            )
        },
        (
            review(
                case_id,
                evidence_supported=False,
                rationale="Pool usage tells us nothing about the query plan.",
            ),
        ),
        planner_available=True,
    )
    assert scores.root_cause_top1.value == 0
    assert scores.evidence_support.value == 0
