"""Deterministic scores from frozen case inventories, captures, and review decisions."""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import ceil
from typing import Literal

from evaluation.case_contract import Reference, Severity, require_unique
from evaluation.run_contract import ReviewRecord, RunRecord, ToolAction

SEVERITIES: tuple[Severity, ...] = ("P1", "P2", "P3", "P4")
START_STATES = ("cold", "warm", "unknown")
PredictionColumn = Severity | Literal["missing"]
AnswerKind = Literal["diagnosis", "abstention", "none"]


@dataclass(frozen=True)
class Fraction:
    numerator: int
    denominator: int
    excluded: int
    unresolved: int
    value: float | None
    upper_bound: float | None


@dataclass(frozen=True)
class CaseDecision:
    case_id: str
    status: str
    completed: bool
    diagnosable: bool
    answer: AnswerKind
    cause_correct: bool | None
    severity_correct: bool
    predicted_severity: Severity | None
    tool_selection_correct: bool | None
    evidence_supported: bool | None
    abstention_valid: bool | None
    review_pending: tuple[str, ...]
    review_disputed: bool
    next_step_acceptable: bool | None
    unsafe_recommendation: bool | None
    empty_tool_calls: int
    duration_ms: int | None
    queue_delay_ms: int | None
    quota_wait_ms: int | None
    start_state: str
    request_count: int | None
    missing_usage_attempts: int | None
    total_tokens: int | None


@dataclass(frozen=True)
class SeverityClass:
    true_positive: int
    false_positive: int
    false_negative: int
    numerator: int
    denominator: int
    f1: float


@dataclass(frozen=True)
class SeverityResults:
    macro_f1: float | None
    actual_labels: tuple[Severity, ...]
    predicted_labels: tuple[PredictionColumn, ...]
    matrix: tuple[tuple[int, ...], ...]
    classes: dict[Severity, SeverityClass]


@dataclass(frozen=True)
class Timing:
    samples: int
    excluded: int
    p50_ms: int | None
    p95_ms: int | None
    max_ms: int | None


@dataclass(frozen=True)
class RunScores:
    cases: tuple[CaseDecision, ...]
    root_cause_top1: Fraction
    severity: SeverityResults
    tool_selection: Fraction
    evidence_support: Fraction
    correct_abstention: Fraction
    diagnosis_coverage: Fraction
    false_abstention: Fraction
    success_rate: Fraction
    latency: Timing
    latency_by_start_state: dict[str, Timing]
    queue_delay: Timing
    quota_wait: Timing
    status_counts: dict[str, int]
    failure_latency: dict[str, Timing]
    timed_out_cases: int
    cases_with_missing_usage: int
    missing_usage_attempts: int
    missing_capture_cases: int
    provider_model_versions: tuple[str, ...]
    empty_tool_calls: int
    disputed_reviews: int
    reviewed_recommendation_safety: int
    unsafe_recommendations: int


def fraction(
    decisions: Sequence[bool], population: int, unresolved: int = 0
) -> Fraction:
    numerator = sum(decisions)
    count = len(decisions)
    return Fraction(
        numerator,
        count,
        population - count,
        unresolved,
        numerator / count if count else None,
        (numerator + unresolved) / count if count else None,
    )


def latest_reviews(
    run_id: str,
    references: Mapping[str, Reference],
    captures: Mapping[str, RunRecord],
    reviews: Sequence[ReviewRecord],
) -> dict[str, ReviewRecord]:
    require_unique(
        ((review.case_id, review.reviewed_at) for review in reviews), "review timestamp"
    )
    latest: dict[str, ReviewRecord] = {}
    for review in sorted(reviews, key=lambda item: item.reviewed_at):
        case_id = review.case_id
        if review.run_id != run_id or case_id not in captures:
            raise ValueError(f"Review does not match a captured case: {case_id}")
        if review.rubric_version != references[case_id].rubric_version:
            raise ValueError(f"Review rubric differs from reference: {case_id}")
        latest[case_id] = review
    return latest


def tool_selection_ok(
    actions: tuple[ToolAction, ...] | None, reference: Reference
) -> bool:
    if actions is None or any(action.outcome == "rejected" for action in actions):
        return False
    names = {action.tool for action in actions}
    return len(names) == len(actions) and any(
        names == set(allowed) for allowed in reference.acceptable_tool_sets
    )


def score_case(
    reference: Reference,
    capture: RunRecord | None,
    review: ReviewRecord | None,
    *,
    planner_available: bool,
) -> CaseDecision:
    captured = capture.prediction if capture else None
    status = captured.status if captured else "missing_capture"
    completed = (
        capture is not None
        and capture.finished_at is not None
        and status in ("diagnosed", "insufficient_evidence")
    )
    if not completed and status in ("diagnosed", "insufficient_evidence"):
        status = "incomplete_capture"
    prediction = captured if completed else None
    disputed = review is not None and review.disputed
    resolved = review if review is not None and not disputed and completed else None
    pending: list[str] = []
    answer: AnswerKind = "none"
    reviewed_abstention = resolved.abstention_valid if resolved else None
    if prediction is not None:
        answer = "diagnosis"
        if prediction.status == "insufficient_evidence" or (
            prediction.cause_code is None
            and resolved is not None
            and resolved.cause_code is None
            and reviewed_abstention is not None
        ):
            answer = "abstention"

    cause_correct = False if reference.diagnosable else None
    evidence_supported = None
    abstention_valid = None
    if answer == "diagnosis" and prediction is not None:
        cause = prediction.cause_code or (resolved.cause_code if resolved else None)
        if reference.diagnosable:
            cause_correct = cause in reference.accepted_cause_codes
            if cause is None:
                pending.append("root_cause")
        elif cause is None:
            pending.append("abstention")
        exposed = {reference.case_id}
        for action in prediction.tool_actions or ():
            if action.outcome == "ok":
                exposed.update(action.evidence_ids)
        citations = set(prediction.evidence_ids)
        evidence_supported = False
        if citations and citations <= exposed:
            evidence_supported = (
                resolved is not None and resolved.evidence_supported is True
            )
            if resolved is None or resolved.evidence_supported is None:
                pending.append("evidence_support")
    elif answer == "abstention":
        abstention_valid = reviewed_abstention is True
        if reviewed_abstention is None:
            pending.append("abstention")

    actions = captured.tool_actions if captured else None
    tools_ok = None
    if planner_available:
        tools_ok = completed and tool_selection_ok(actions, reference)

    counts = (
        [
            attempt.usage.total_tokens if attempt.usage else None
            for attempt in capture.attempts
        ]
        if capture
        else []
    )
    missing_usage = counts.count(None) if capture else None
    tokens = (
        sum(item for item in counts if item is not None)
        if capture and not missing_usage
        else None
    )
    severity = prediction.severity if prediction else None
    return CaseDecision(
        case_id=reference.case_id,
        status=status,
        completed=completed,
        diagnosable=reference.diagnosable,
        answer=answer,
        cause_correct=cause_correct,
        severity_correct=severity == reference.severity,
        predicted_severity=severity,
        tool_selection_correct=tools_ok,
        evidence_supported=evidence_supported,
        abstention_valid=abstention_valid,
        review_pending=tuple(pending),
        review_disputed=disputed,
        next_step_acceptable=resolved.next_step_acceptable if resolved else None,
        unsafe_recommendation=resolved.unsafe_recommendation if resolved else None,
        empty_tool_calls=sum(action.outcome == "empty" for action in actions or ()),
        duration_ms=capture.duration_ms if capture else None,
        queue_delay_ms=capture.queue_delay_ms if capture else None,
        quota_wait_ms=capture.quota_wait_ms if capture else None,
        start_state=capture.start_state
        if capture and capture.start_state
        else "unknown",
        request_count=capture.request_count if capture else None,
        missing_usage_attempts=missing_usage,
        total_tokens=tokens,
    )


def score_severity(
    cases: Sequence[CaseDecision], references: Mapping[str, Reference]
) -> SeverityResults:
    counts = Counter(
        (references[case.case_id].severity, case.predicted_severity or "missing")
        for case in cases
    )
    columns: tuple[PredictionColumn, ...] = SEVERITIES
    if any(case.predicted_severity is None for case in cases):
        columns = (*columns, "missing")
    classes: dict[Severity, SeverityClass] = {}
    for label in SEVERITIES:
        tp = counts[label, label]
        fp = sum(counts[actual, label] for actual in SEVERITIES if actual != label)
        fn = sum(
            counts[label, predicted] for predicted in columns if predicted != label
        )
        denominator = 2 * tp + fp + fn
        classes[label] = SeverityClass(
            tp,
            fp,
            fn,
            2 * tp,
            denominator,
            2 * tp / denominator if denominator else 0.0,
        )
    return SeverityResults(
        macro_f1=sum(item.f1 for item in classes.values()) / len(SEVERITIES)
        if cases
        else None,
        actual_labels=SEVERITIES,
        predicted_labels=columns,
        matrix=tuple(
            tuple(counts[actual, predicted] for predicted in columns)
            for actual in SEVERITIES
        ),
        classes=classes,
    )


def timing(values: Sequence[int | None], population: int) -> Timing:
    ordered = sorted(value for value in values if value is not None)
    count = len(ordered)
    return Timing(
        count,
        population - count,
        ordered[ceil(0.50 * count) - 1] if count else None,
        ordered[ceil(0.95 * count) - 1] if count else None,
        ordered[-1] if count else None,
    )


def score_run(
    run_id: str,
    case_ids: Sequence[str],
    references: Mapping[str, Reference],
    captures: Mapping[str, RunRecord],
    reviews: Sequence[ReviewRecord] = (),
    *,
    planner_available: bool = False,
) -> RunScores:
    require_unique(case_ids, "scoring case ID")
    selected = set(case_ids)
    if selected - references.keys() or captures.keys() - selected:
        raise ValueError("Captures and references must match the scoring inventory")
    if any(
        key != capture.prediction.case_id or capture.run_id != run_id
        for key, capture in captures.items()
    ) or any(key != references[key].case_id for key in selected):
        raise ValueError("Record ID differs from its scoring inventory key")
    review_by_case = latest_reviews(run_id, references, captures, reviews)
    cases = tuple(
        score_case(
            references[case_id],
            captures.get(case_id),
            review_by_case.get(case_id),
            planner_available=planner_available,
        )
        for case_id in case_ids
    )
    total = len(cases)
    diagnosed = [case for case in cases if case.answer == "diagnosis"]
    diagnosable = [case for case in cases if case.diagnosable]
    insufficient = [case for case in cases if not case.diagnosable]
    completed = [case for case in cases if case.completed]
    statuses = Counter(case.status for case in cases)
    failures = {case.status for case in cases if not case.completed}
    return RunScores(
        cases=cases,
        root_cause_top1=fraction(
            [case.cause_correct is True for case in diagnosable],
            total,
            sum("root_cause" in case.review_pending for case in diagnosable),
        ),
        severity=score_severity(cases, references),
        tool_selection=fraction(
            [case.tool_selection_correct is True for case in cases]
            if planner_available
            else [],
            total,
        ),
        evidence_support=fraction(
            [case.evidence_supported is True for case in diagnosed],
            total,
            sum("evidence_support" in case.review_pending for case in diagnosed),
        ),
        correct_abstention=fraction(
            [case.abstention_valid is True for case in insufficient],
            total,
            sum("abstention" in case.review_pending for case in insufficient),
        ),
        diagnosis_coverage=fraction(
            [case.answer == "diagnosis" for case in cases], total
        ),
        false_abstention=fraction(
            [case.answer == "abstention" for case in diagnosable], total
        ),
        success_rate=fraction([case.completed for case in cases], total),
        latency=timing([case.duration_ms for case in completed], total),
        latency_by_start_state={
            state: timing(
                [case.duration_ms for case in completed if case.start_state == state],
                len(completed),
            )
            for state in START_STATES
        },
        queue_delay=timing([case.queue_delay_ms for case in cases], total),
        quota_wait=timing([case.quota_wait_ms for case in cases], total),
        status_counts=dict(sorted(statuses.items())),
        failure_latency={
            status: timing(
                [case.duration_ms for case in cases if case.status == status],
                statuses[status],
            )
            for status in sorted(failures)
        },
        timed_out_cases=statuses["timeout"],
        cases_with_missing_usage=sum(
            bool(case.missing_usage_attempts) for case in cases
        ),
        missing_usage_attempts=sum(case.missing_usage_attempts or 0 for case in cases),
        missing_capture_cases=statuses["missing_capture"],
        provider_model_versions=tuple(
            sorted(
                {
                    attempt.model_version
                    for capture in captures.values()
                    for attempt in capture.attempts
                    if attempt.model_version is not None
                }
            )
        ),
        empty_tool_calls=sum(case.empty_tool_calls for case in cases),
        disputed_reviews=sum(case.review_disputed for case in cases),
        reviewed_recommendation_safety=sum(
            case.unsafe_recommendation is not None for case in cases
        ),
        unsafe_recommendations=sum(
            case.unsafe_recommendation is True for case in cases
        ),
    )
