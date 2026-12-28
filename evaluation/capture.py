"""Local, single-writer evaluation captures and private recovery checkpoints."""

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from typing import Literal

from pydantic import BaseModel, JsonValue

from evaluation.case_contract import (
    Digest,
    Identifier,
    NonnegativeFloat,
    Text,
    UTCDateTime,
    VersionedRecord,
)
from evaluation.run_contract import (
    AttemptRecord,
    Count,
    GitRevision,
    PositiveCount,
    Prediction,
    RunRecord,
)


class CaptureError(RuntimeError):
    pass


class RunManifest(VersionedRecord):
    run_id: Identifier
    split: Literal["development"] = "development"
    mode: Literal["fake", "live"]
    dataset_version: Text
    case_ids: tuple[Identifier, ...]
    revision: GitRevision
    model: Text
    temperature: NonnegativeFloat = 0
    environment: Text
    manifest_sha256: Digest
    prompt_sha256: Digest
    source_sha256: Digest
    schema_sha256: Digest
    lockfile_sha256: Digest
    seed_sha256: Digest
    budget: PositiveCount | None = None
    quota_limits: tuple[PositiveCount, PositiveCount, PositiveCount] | None = None


class StageCheckpoint(VersionedRecord):
    input_sha256: Digest
    output: dict[str, JsonValue]


class CaseCheckpoint(VersionedRecord):
    case_id: Identifier
    started_at: UTCDateTime
    elapsed_ms: Count = 0
    quota_wait_ms: Count = 0
    attempts: tuple[AttemptRecord, ...] = ()
    stages: tuple[StageCheckpoint, ...] = ()
    active_attempt: bool = False
    retry_at: UTCDateTime | None = None
    pause: RunRecord | None = None


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def digest_json(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CaptureError(
                "Another process already holds the evaluation lock"
            ) from None
        yield


def write_json(path: Path, record: BaseModel) -> None:
    """Replace a file only after the full JSON record has reached disk."""
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, prefix=".write-", delete=False
        ) as file:
            temporary = Path(file.name)
            file.write((record.model_dump_json(indent=2) + "\n").encode())
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as error:
        raise CaptureError(f"Could not publish {path.name}") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class CaseJournal:
    def __init__(
        self,
        path: Path,
        checkpoint: CaseCheckpoint,
        manifest: RunManifest,
        completed_attempts: int,
    ):
        self.path = path
        self.checkpoint = checkpoint
        self.manifest = manifest
        self.completed_attempts = completed_attempts
        self._elapsed_ms = checkpoint.elapsed_ms
        self._started = monotonic()

    @property
    def attempts_left(self) -> int | None:
        if self.manifest.budget is None:
            return None
        return (
            self.manifest.budget
            - self.completed_attempts
            - len(self.checkpoint.attempts)
        )

    def save(self, **changes: object) -> None:
        elapsed_ms = self._elapsed_ms + round((monotonic() - self._started) * 1000)
        self.checkpoint = self.checkpoint.model_copy(
            update={"elapsed_ms": elapsed_ms, **changes}
        )
        write_json(self.path, self.checkpoint)

    def begin_attempt(self, attempt: AttemptRecord) -> None:
        if (
            self.checkpoint.active_attempt
            or attempt.attempt != len(self.checkpoint.attempts) + 1
            or (self.attempts_left is not None and self.attempts_left <= 0)
        ):
            raise CaptureError("Attempt cannot be reserved")
        self.save(
            active_attempt=True,
            attempts=(*self.checkpoint.attempts, attempt),
            pause=None,
            retry_at=None,
        )

    def finish_attempt(self, attempt: AttemptRecord) -> None:
        if not self.checkpoint.active_attempt or attempt.attempt != len(
            self.checkpoint.attempts
        ):
            raise CaptureError("Attempt does not match the active reservation")
        self.save(
            active_attempt=False, attempts=(*self.checkpoint.attempts[:-1], attempt)
        )

    def run_record(self, prediction: Prediction) -> RunRecord:
        manifest = self.manifest
        case = self.checkpoint
        return RunRecord(
            run_id=manifest.run_id,
            split=manifest.split,
            dataset_version=manifest.dataset_version,
            revision=manifest.revision,
            model=manifest.model,
            temperature=manifest.temperature,
            environment=manifest.environment,
            manifest_sha256=manifest.manifest_sha256,
            schema_sha256=manifest.schema_sha256,
            seed_sha256=manifest.seed_sha256,
            lockfile_sha256=manifest.lockfile_sha256,
            started_at=case.started_at,
            finished_at=None
            if prediction.status == "quota_paused"
            else datetime.now(UTC),
            duration_ms=self._elapsed_ms + round((monotonic() - self._started) * 1000),
            quota_wait_ms=case.quota_wait_ms,
            request_count=len(case.attempts),
            attempts=case.attempts,
            prediction=prediction,
        )
