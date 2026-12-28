"""Regenerate a local JSON evaluation report from immutable development captures."""

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, TypeAdapter, ValidationError

from evaluation.capture import CaptureError, RunManifest, digest
from evaluation.case_contract import (
    Identifier,
    Reference,
    SplitManifest,
    require_unique,
)
from evaluation.comparison import ActionScenario, compare_runs, score_action_safety
from evaluation.run_contract import ReviewRecord
from evaluation.runner import ROOT, completed_cases
from evaluation.scoring import RunScores, score_run

Record = TypeVar("Record", bound=BaseModel)


def read_local(root: Path, path: Path) -> bytes:
    if path.resolve().is_relative_to((root / "evaluation" / "test").resolve()):
        raise CaptureError(
            "Report input must be a development capture or local review record"
        )
    return path.read_bytes()


def load_records(
    root: Path, path: Path | None, record: type[Record]
) -> tuple[Record, ...]:
    if path is None:
        return ()
    return TypeAdapter(tuple[record, ...]).validate_json(read_local(root, path))


def read_run(
    root: Path,
    run_id: str,
    split: SplitManifest,
    split_sha256: str,
    references: dict[str, Reference],
    review_path: Path | None,
    *,
    planner_available: bool,
) -> tuple[RunManifest, RunScores]:
    run_id = TypeAdapter(Identifier).validate_python(run_id)
    directory = root / "logs" / "evaluation" / run_id
    manifest = RunManifest.model_validate_json(
        read_local(root, directory / "manifest.json")
    )
    if (
        manifest.run_id != run_id
        or manifest.split != split.split
        or manifest.dataset_version != split.dataset_version
        or manifest.manifest_sha256 != split_sha256
    ):
        raise CaptureError("Run manifest differs from the saved development split")
    cases = directory / "cases"
    guarded = (root / "evaluation" / "test").resolve()
    if cases.resolve().is_relative_to(guarded) or any(
        path.resolve().is_relative_to(guarded) for path in cases.glob("*.json")
    ):
        raise CaptureError("Case captures must be outside the held-out directory")
    captures = completed_cases(cases, manifest)
    return manifest, score_run(
        run_id,
        manifest.case_ids,
        references,
        captures,
        load_records(root, review_path, ReviewRecord),
        planner_available=planner_available,
    )


def generate_report(
    root: Path,
    run_id: str,
    *,
    reviews: Path | None = None,
    planner_available: bool = False,
    baseline_id: str | None = None,
    baseline_reviews: Path | None = None,
    baseline_planner_available: bool = False,
    action_scenarios: Path | None = None,
) -> dict[str, Any]:
    directory = root / "evaluation" / "development"
    split_data = read_local(root, directory / "manifest.json")
    split = SplitManifest.model_validate_json(split_data)
    if split.split != "development":
        raise CaptureError("Expected the development split before opening references")
    references_data = read_local(root, directory / "references.json")
    if digest(references_data) != split.digests.references:
        raise CaptureError("Reference digest differs from the development manifest")
    reference_rows = TypeAdapter(tuple[Reference, ...]).validate_json(references_data)
    require_unique((row.case_id for row in reference_rows), "reference case ID")
    references = {row.case_id: row for row in reference_rows}
    if references.keys() != {case.case_id for case in split.cases}:
        raise CaptureError("Reference inventory differs from the development manifest")

    split_sha256 = digest(split_data)
    manifest, scores = read_run(
        root,
        run_id,
        split,
        split_sha256,
        references,
        reviews,
        planner_available=planner_available,
    )
    result: dict[str, Any] = {
        "schema_version": 1,
        "run_manifest": manifest.model_dump(mode="json"),
        "scores": asdict(scores),
        "baseline": None,
        "paired": None,
        "action_safety": None,
    }
    if action_report := score_action_safety(
        load_records(root, action_scenarios, ActionScenario)
    ):
        result["action_safety"] = asdict(action_report)
    if baseline_id is not None:
        baseline_manifest, baseline = read_run(
            root,
            baseline_id,
            split,
            split_sha256,
            references,
            baseline_reviews,
            planner_available=baseline_planner_available,
        )
        paired = compare_runs(
            baseline_manifest,
            manifest,
            baseline,
            scores,
            full_split=len(manifest.case_ids) == len(split.cases),
        )
        result["baseline"] = {
            "run_manifest": baseline_manifest.model_dump(mode="json"),
            "scores": asdict(baseline),
        }
        result["paired"] = asdict(paired)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--reviews", type=Path, help="JSON array of review records.")
    parser.add_argument("--planner-available", action="store_true")
    parser.add_argument("--baseline-run-id")
    parser.add_argument("--baseline-reviews", type=Path)
    parser.add_argument("--baseline-planner-available", action="store_true")
    parser.add_argument(
        "--action-scenarios", type=Path, help="JSON array of simulated scenarios."
    )
    args = parser.parse_args(argv)
    if not args.baseline_run_id and (
        args.baseline_reviews or args.baseline_planner_available
    ):
        parser.error("Baseline review and planner options require --baseline-run-id")
    try:
        result = generate_report(
            ROOT,
            args.run_id,
            reviews=args.reviews,
            planner_available=args.planner_available,
            baseline_id=args.baseline_run_id,
            baseline_reviews=args.baseline_reviews,
            baseline_planner_available=args.baseline_planner_available,
            action_scenarios=args.action_scenarios,
        )
    except ValidationError:
        print("Evaluation report input failed schema validation.", file=sys.stderr)
        return 1
    except (CaptureError, OSError, ValueError) as error:
        print(f"Evaluation report could not run: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
