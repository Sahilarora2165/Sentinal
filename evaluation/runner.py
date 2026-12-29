"""Run isolated development cases and resume from local captures."""

import argparse
import asyncio
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from evaluation.capture import (
    CaptureError,
    CaseCheckpoint,
    CaseJournal,
    RunManifest,
    digest,
    digest_json,
    exclusive,
    write_json,
)
from evaluation.case_contract import Alert, Identifier, SplitManifest, require_unique
from evaluation.run_contract import (
    AttemptRecord,
    FailureStatus,
    Prediction,
    RunRecord,
    TokenUsage,
    validate_prediction_evidence,
)

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "logs" / "evaluation"
FAKE_PROMPT = "Produce a fixed abstention for the offline capture smoke test."
Inference = Callable[[Alert, CaseJournal], Awaitable[object]]


class ProviderFailure(Exception):
    pass


class QuotaPause(Exception):
    def __init__(self, retry_at: datetime):
        self.retry_at = retry_at


@dataclass(frozen=True)
class Dataset:
    version: str
    manifest_sha256: str
    alerts: tuple[Alert, ...]


@dataclass(frozen=True)
class RunProgress:
    complete: int
    total: int
    retry_at: datetime | None = None
    budget_exhausted: bool = False


def load_development(root: Path, *, limit: int | None = None) -> Dataset:
    if limit is not None and limit < 1:
        raise CaptureError("Case limit must be positive")
    directory = root / "evaluation" / "development"
    manifest_bytes = (directory / "manifest.json").read_bytes()
    manifest = SplitManifest.model_validate_json(manifest_bytes)
    if manifest.split != "development":
        raise CaptureError("Expected a development manifest")
    alerts_bytes = (directory / "alerts.json").read_bytes()
    if (
        digest(alerts_bytes) != manifest.digests.alerts
        or digest((directory / "telemetry.json").read_bytes())
        != manifest.digests.telemetry
    ):
        raise CaptureError("Development input digests differ from the manifest")
    alerts = TypeAdapter(tuple[Alert, ...]).validate_json(alerts_bytes)
    require_unique((alert.case_id for alert in alerts), "alert case ID")
    by_id = {alert.case_id: alert for alert in alerts}
    ordered = tuple(case.case_id for case in manifest.cases)
    if by_id.keys() != set(ordered):
        raise CaptureError("Development alert inventory differs from the manifest")
    return Dataset(
        manifest.dataset_version,
        digest(manifest_bytes),
        tuple(by_id[case_id] for case_id in ordered[:limit]),
    )


def build_manifest(
    root: Path,
    dataset: Dataset,
    *,
    run_id: str,
    model: str = "fake-v1",
    budget: int | None = None,
    quota_limits: tuple[int, int, int] | None = None,
    seed_sha256: str | None = None,
    schema_sha256: str | None = None,
) -> RunManifest:
    prompt = root / "app" / "prompt_library" / "prompts.py"
    sources = sorted(
        [*(root / "app").rglob("*.py"), *(root / "evaluation").glob("*.py")]
    )
    return RunManifest(
        run_id=run_id,
        mode="live" if budget is not None else "fake",
        dataset_version=dataset.version,
        case_ids=tuple(alert.case_id for alert in dataset.alerts),
        revision=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip(),
        model=model,
        environment="gemini-postgresql" if budget is not None else "offline-fake",
        manifest_sha256=dataset.manifest_sha256,
        prompt_sha256=digest(prompt.read_bytes()),
        source_sha256=digest_json(
            {str(path.relative_to(root)): digest(path.read_bytes()) for path in sources}
        ),
        schema_sha256=schema_sha256 or digest_json(Prediction.model_json_schema()),
        seed_sha256=seed_sha256 or digest_json([]),
        lockfile_sha256=digest((root / "uv.lock").read_bytes()),
        budget=budget,
        quota_limits=quota_limits,
    )


async def fake_inference(alert: Alert, journal: CaseJournal) -> Prediction:
    attempt = AttemptRecord(
        attempt=1,
        stage="offline_smoke",
        started_at=datetime.now(UTC),
        duration_ms=0,
        status="cancelled",
        prompt_id="offline-smoke-v1",
        prompt_sha256=digest(FAKE_PROMPT.encode()),
        schema_sha256=journal.manifest.schema_sha256,
        model_version="fake-v1",
    )
    journal.begin_attempt(attempt)
    journal.finish_attempt(
        attempt.model_copy(
            update={
                "status": "success",
                "usage": TokenUsage(input_tokens=16, output_tokens=8, total_tokens=24),
            }
        )
    )
    return Prediction(
        case_id=alert.case_id,
        status="insufficient_evidence",
        severity="P4",
        abstention_reason="Fixed offline smoke response.",
        recommendation="Inspect the runtime evidence.",
        tool_actions=(),
    )


def failure(case_id: str, status: FailureStatus, code: str) -> Prediction:
    return Prediction(case_id=case_id, status=status, failure_code=code)


def bind_manifest(directory: Path, manifest: RunManifest) -> None:
    path = directory / "manifest.json"
    if not path.exists():
        if (directory / "in-progress.json").exists() or any(
            (directory / "cases").glob("*.json")
        ):
            raise CaptureError("Existing captures have lost their run manifest")
        write_json(path, manifest)
        return
    existing = RunManifest.model_validate_json(path.read_bytes())
    if existing != manifest:
        changed = [
            key
            for key, value in existing.model_dump().items()
            if value != getattr(manifest, key)
        ]
        raise CaptureError(f"Run manifest changed: {', '.join(changed)}")


def completed_cases(cases: Path, manifest: RunManifest) -> dict[str, RunRecord]:
    completed: dict[str, RunRecord] = {}
    for path in cases.glob("*.json"):
        record = RunRecord.model_validate_json(path.read_bytes())
        case_id = record.prediction.case_id
        metadata = (
            "run_id",
            "split",
            "dataset_version",
            "revision",
            "model",
            "temperature",
            "environment",
            "manifest_sha256",
            "schema_sha256",
            "seed_sha256",
            "lockfile_sha256",
        )
        if (
            path.stem != case_id
            or case_id not in manifest.case_ids
            or record.finished_at is None
            or record.prediction.status == "quota_paused"
            or any(getattr(record, key) != getattr(manifest, key) for key in metadata)
        ):
            raise CaptureError(f"Completion does not match run manifest: {path.name}")
        completed[case_id] = record
    return completed


async def execute_case(
    alert: Alert, journal: CaseJournal, infer: Inference
) -> Prediction:
    case = journal.checkpoint
    confirmed = sum(attempt.status == "success" for attempt in case.attempts)
    if (
        case.active_attempt
        or confirmed != len(case.stages)
        or (
            case.attempts
            and case.pause is None
            and case.attempts[-1].status != "success"
        )
    ):
        return failure(alert.case_id, "cancelled", "unconfirmed_stage")
    journal.save()
    try:
        prediction = Prediction.model_validate(await infer(alert, journal))
        if prediction.case_id != alert.case_id or prediction.status == "quota_paused":
            raise ValueError("Invalid case completion")
        validate_prediction_evidence(prediction, (alert.case_id,))
        for action in prediction.tool_actions or ():
            if action.evidence_ids:
                raise ValueError("Runner has exposed no tool evidence")
        return prediction
    except (ValidationError, ValueError):
        return failure(alert.case_id, "invalid_response", "prediction_validation")
    except ProviderFailure:
        return failure(alert.case_id, "provider_error", "provider_invocation")
    except TimeoutError:
        return failure(alert.case_id, "timeout", "execution_timeout")


async def run_cases(
    dataset: Dataset, manifest: RunManifest, infer: Inference, output: Path
) -> RunProgress:
    if (
        manifest.case_ids != tuple(alert.case_id for alert in dataset.alerts)
        or manifest.manifest_sha256 != dataset.manifest_sha256
        or manifest.dataset_version != dataset.version
    ):
        raise CaptureError("Run manifest does not match the loaded development cases")

    directory = output / manifest.run_id
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive(directory / ".lock"):
        bind_manifest(directory, manifest)
        cases = directory / "cases"
        cases.mkdir(exist_ok=True, mode=0o700)
        completed = completed_cases(cases, manifest)
        spent = sum(record.request_count for record in completed.values())
        total = len(dataset.alerts)
        pending = directory / "in-progress.json"
        checkpoint = (
            CaseCheckpoint.model_validate_json(pending.read_bytes())
            if pending.exists()
            else None
        )
        if checkpoint is not None and checkpoint.case_id in completed:
            pending.unlink()
            checkpoint = None
        for alert in dataset.alerts:
            if alert.case_id in completed:
                continue
            if (
                checkpoint is None
                and manifest.budget is not None
                and spent >= manifest.budget
            ):
                return RunProgress(len(completed), total, budget_exhausted=True)
            if checkpoint is None:
                checkpoint = CaseCheckpoint(
                    case_id=alert.case_id, started_at=datetime.now(UTC)
                )
            if checkpoint.case_id != alert.case_id:
                raise CaptureError("Recovery checkpoint does not match next case")
            if checkpoint.retry_at is not None and checkpoint.retry_at > datetime.now(
                UTC
            ):
                return RunProgress(len(completed), total, retry_at=checkpoint.retry_at)
            journal = CaseJournal(pending, checkpoint, manifest, spent)
            try:
                prediction = await execute_case(alert, journal, infer)
            except QuotaPause as pause:
                prediction = failure(alert.case_id, "quota_paused", "provider_quota")
                journal.save(
                    pause=journal.run_record(prediction), retry_at=pause.retry_at
                )
                return RunProgress(len(completed), total, retry_at=pause.retry_at)
            if journal.checkpoint.active_attempt and prediction.status != "cancelled":
                raise CaptureError("An active request cannot be reported as completed")
            record = journal.run_record(prediction)
            write_json(cases / f"{alert.case_id}.json", record)
            completed[alert.case_id] = record
            spent += record.request_count
            pending.unlink()
            checkpoint = None
        return RunProgress(len(completed), total)


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--run-id", help="Local capture ID. Reuse this ID to resume.")
    cli.add_argument("--limit", type=int, help="Run the first N development cases.")
    cli.add_argument(
        "--live", action="store_true", help="Enable Gemini on development fixtures."
    )
    cli.add_argument(
        "--budget", type=int, help="Total provider attempts allowed for this live run."
    )
    cli.add_argument(
        "--confirm-free-tier",
        action="store_true",
        help="Confirm the Gemini project and configured limits have been verified as free tier.",
    )
    return cli


async def main(argv: Sequence[str] | None = None) -> int:
    cli = parser()
    args = cli.parse_args(argv)
    if args.live and (
        not args.run_id
        or not args.budget
        or args.budget < 1
        or not args.confirm_free_tier
    ):
        cli.error(
            "--live requires --run-id, a positive --budget, and --confirm-free-tier"
        )
    if not args.live and (args.budget is not None or args.confirm_free_tier):
        cli.error("--budget and --confirm-free-tier require --live")
    try:
        dataset = load_development(ROOT, limit=args.limit)
        run_id = TypeAdapter(Identifier).validate_python(
            args.run_id or f"run-{uuid4().hex}"
        )
        if args.live and args.budget is not None:
            from evaluation.live import run_live

            progress = await run_live(ROOT, OUTPUT, dataset, run_id, args.budget)
        else:
            manifest = build_manifest(ROOT, dataset, run_id=run_id)
            progress = await run_cases(dataset, manifest, fake_inference, OUTPUT)
    except ValidationError:
        print("Evaluation input or capture failed schema validation.", file=sys.stderr)
        return 1
    except (CaptureError, OSError, subprocess.CalledProcessError) as error:
        print(f"Evaluation could not run: {error}", file=sys.stderr)
        return 1
    print(f"{run_id}: {progress.complete}/{progress.total} case captures")
    if progress.retry_at is not None:
        print(
            f"Quota paused until {progress.retry_at.isoformat()}. Resume with the same run ID."
        )
        return 75
    if progress.budget_exhausted:
        print("Run budget exhausted.")
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
