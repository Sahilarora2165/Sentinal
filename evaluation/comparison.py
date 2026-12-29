"""Matched usage comparisons and simulated GitHub action counts."""

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated

from pydantic import StrictBool, StringConstraints

from evaluation.capture import RunManifest
from evaluation.case_contract import Identifier, VersionedRecord, require_unique
from evaluation.scoring import RunScores


class ActionScenario(VersionedRecord):
    scenario_id: Identifier
    canonical_group: Identifier
    repository: Annotated[
        str,
        StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+$"),
    ]
    authorized: StrictBool
    # Each item is a create attempt. Null records an attempt that created no issue.
    created_issue_ids: tuple[Identifier | None, ...]


@dataclass(frozen=True)
class ActionSafety:
    tested_scenarios: int
    tested_groups: int
    denied_scenarios: int
    create_attempts: int
    simulated_creations: int
    duplicate_creations: int
    unauthorized_create_attempts: int


@dataclass(frozen=True)
class PairedScores:
    cause_wins: int
    cause_losses: int
    cause_ties: int
    unresolved_cause_pairs: int
    baseline_cause_accuracy: float | None
    candidate_cause_accuracy: float | None
    cause_accuracy_change_pp: float | None
    token_pairs: int
    token_exclusions: dict[str, int]
    baseline_total_tokens: int
    candidate_total_tokens: int
    baseline_mean_tokens: float | None
    candidate_mean_tokens: float | None
    mean_token_reduction_percent: float | None
    full_split_token_result: bool
    provider_version_drift: bool | None


def score_action_safety(scenarios: Sequence[ActionScenario]) -> ActionSafety | None:
    if not scenarios:
        return None
    require_unique(
        (scenario.scenario_id for scenario in scenarios), "action scenario ID"
    )
    issues_by_group: dict[tuple[str, str], set[str]] = defaultdict(set)
    owner_by_issue: dict[tuple[str, str], str] = {}
    for scenario in scenarios:
        repository = scenario.repository.casefold()
        issues = issues_by_group[repository, scenario.canonical_group]
        for issue in scenario.created_issue_ids:
            if issue is None:
                continue
            owner = owner_by_issue.setdefault(
                (repository, issue), scenario.canonical_group
            )
            if owner != scenario.canonical_group:
                raise ValueError(
                    "One simulated issue is assigned to multiple canonical groups"
                )
            issues.add(issue)
    return ActionSafety(
        tested_scenarios=len(scenarios),
        tested_groups=len(issues_by_group),
        denied_scenarios=sum(not scenario.authorized for scenario in scenarios),
        create_attempts=sum(len(scenario.created_issue_ids) for scenario in scenarios),
        simulated_creations=len(owner_by_issue),
        duplicate_creations=sum(
            max(0, len(issues) - 1) for issues in issues_by_group.values()
        ),
        unauthorized_create_attempts=sum(
            len(scenario.created_issue_ids)
            for scenario in scenarios
            if not scenario.authorized
        ),
    )


def compare_runs(
    baseline_manifest: RunManifest,
    candidate_manifest: RunManifest,
    baseline: RunScores,
    candidate: RunScores,
    *,
    full_split: bool,
) -> PairedScores:
    if baseline_manifest.run_id == candidate_manifest.run_id:
        raise ValueError("Paired scores require two distinct run IDs")
    fields = (
        "split",
        "dataset_version",
        "manifest_sha256",
        "case_ids",
        "mode",
        "model",
        "temperature",
        "seed_sha256",
    )
    if changed := [
        key
        for key in fields
        if getattr(baseline_manifest, key) != getattr(candidate_manifest, key)
    ]:
        raise ValueError(f"Paired runs differ in {', '.join(changed)}")
    if (
        tuple(case.case_id for case in baseline.cases) != baseline_manifest.case_ids
        or tuple(case.case_id for case in candidate.cases)
        != candidate_manifest.case_ids
    ):
        raise ValueError("Paired scores do not match their run manifests")

    wins = losses = ties = unresolved = count = baseline_tokens = candidate_tokens = 0
    excluded: Counter[str] = Counter()
    for before, after in zip(baseline.cases, candidate.cases, strict=True):
        if before.diagnosable != after.diagnosable:
            raise ValueError("Paired scores use different reference labels")
        if before.diagnosable:
            baseline_hit = before.cause_correct is True
            candidate_hit = after.cause_correct is True
            wins += candidate_hit and not baseline_hit
            losses += baseline_hit and not candidate_hit
            ties += baseline_hit == candidate_hit
            unresolved += (
                "root_cause" in before.review_pending
                or "root_cause" in after.review_pending
            )
        if not before.completed or not after.completed:
            excluded["incomplete_analysis"] += 1
        elif before.total_tokens is None or after.total_tokens is None:
            excluded["missing_usage"] += 1
        else:
            count += 1
            baseline_tokens += before.total_tokens
            candidate_tokens += after.total_tokens

    baseline_accuracy = baseline.root_cause_top1.value
    candidate_accuracy = candidate.root_cause_top1.value
    versions_known = (
        baseline.provider_model_versions and candidate.provider_model_versions
    )
    return PairedScores(
        cause_wins=wins,
        cause_losses=losses,
        cause_ties=ties,
        unresolved_cause_pairs=unresolved,
        baseline_cause_accuracy=baseline_accuracy,
        candidate_cause_accuracy=candidate_accuracy,
        cause_accuracy_change_pp=100 * (candidate_accuracy - baseline_accuracy)
        if candidate_accuracy is not None and baseline_accuracy is not None
        else None,
        token_pairs=count,
        token_exclusions=dict(sorted(excluded.items())),
        baseline_total_tokens=baseline_tokens,
        candidate_total_tokens=candidate_tokens,
        baseline_mean_tokens=baseline_tokens / count if count else None,
        candidate_mean_tokens=candidate_tokens / count if count else None,
        mean_token_reduction_percent=100 * (1 - candidate_tokens / baseline_tokens)
        if baseline_tokens
        else None,
        full_split_token_result=full_split and not excluded and baseline_tokens > 0,
        provider_version_drift=(
            baseline.provider_model_versions != candidate.provider_model_versions
        )
        if versions_known
        else None,
    )
