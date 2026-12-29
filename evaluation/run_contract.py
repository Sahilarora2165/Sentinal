"""Immutable evaluation captures and separately appended review decisions."""

from collections.abc import Collection
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StringConstraints, model_validator

from evaluation.case_contract import (
    CauseCode,
    ContractModel,
    Digest,
    Identifier,
    NonnegativeFloat,
    Severity,
    Split,
    Text,
    ToolName,
    UTCDateTime,
    VersionedRecord,
    require_unique,
)

Count = Annotated[int, Field(strict=True, ge=0)]
PositiveCount = Annotated[int, Field(strict=True, gt=0)]
GitRevision = Annotated[
    str, StringConstraints(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
]
FailureStatus = Literal[
    "invalid_response", "provider_error", "quota_paused", "timeout", "cancelled"
]
PredictionStatus = FailureStatus | Literal["diagnosed", "insufficient_evidence"]


class ToolAction(ContractModel):
    tool: ToolName
    outcome: Literal["requested", "rejected", "ok", "empty", "failed", "timeout"]
    evidence_ids: tuple[Identifier, ...] = ()
    duration_ms: Count | None = None


class Prediction(VersionedRecord):
    case_id: Identifier
    status: PredictionStatus
    # A baseline diagnosis may have free text and receive its code in blinded review.
    cause_code: CauseCode | None = None
    hypothesis: Text | None = None
    abstention_reason: Text | None = None
    severity: Severity | None = None
    tool_actions: tuple[ToolAction, ...] | None = None
    evidence_ids: tuple[Identifier, ...] = ()
    recommendation: Text | None = None
    failure_code: Identifier | None = None

    @model_validator(mode="after")
    def coherent_decision(self) -> "Prediction":
        require_unique(self.evidence_ids, "prediction evidence ID")
        if self.status == "diagnosed":
            if self.cause_code is None and self.hypothesis is None:
                raise ValueError(
                    "A diagnosis requires a cause code or a baseline hypothesis"
                )
            if self.abstention_reason is not None:
                raise ValueError("A diagnosis cannot contain an abstention reason")
        if self.status == "insufficient_evidence":
            if self.cause_code is not None or self.hypothesis is not None:
                raise ValueError("Abstention cannot claim a cause")
            if self.abstention_reason is None or self.recommendation is None:
                raise ValueError("Abstention requires a reason and a next check")
        if self.status in ("diagnosed", "insufficient_evidence"):
            if self.severity is None or self.failure_code is not None:
                raise ValueError(
                    "A completed prediction requires severity and no failure code"
                )
        elif self.failure_code is None:
            raise ValueError("A failed prediction requires a failure code")
        return self


def validate_prediction_evidence(
    prediction: Prediction, available_evidence_ids: Collection[str]
) -> None:
    """Check citations against the evidence actually exposed during this run."""
    if missing := set(prediction.evidence_ids).difference(available_evidence_ids):
        raise ValueError(f"Unknown prediction evidence: {sorted(missing)}")


class TokenUsage(ContractModel):
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    thinking_tokens: Count | None = None
    total_tokens: Count | None = None


class AttemptRecord(ContractModel):
    attempt: PositiveCount
    stage: Identifier
    started_at: UTCDateTime
    duration_ms: Count
    status: FailureStatus | Literal["success"]
    prompt_id: Identifier
    prompt_sha256: Digest
    schema_sha256: Digest
    model_version: Text | None = None
    retry_reason: Identifier | None = None
    usage: TokenUsage | None = None


class RunRecord(VersionedRecord):
    run_id: Identifier
    split: Split
    dataset_version: Text
    revision: GitRevision
    model: Text
    temperature: NonnegativeFloat
    environment: Text
    manifest_sha256: Digest
    schema_sha256: Digest
    seed_sha256: Digest
    lockfile_sha256: Digest
    started_at: UTCDateTime
    finished_at: UTCDateTime | None = None
    duration_ms: Count
    quota_wait_ms: Count
    request_count: Count
    attempts: tuple[AttemptRecord, ...]
    prediction: Prediction
    queue_delay_ms: Count | None = None
    start_state: Literal["cold", "warm"] | None = None

    @model_validator(mode="after")
    def coherent_capture(self) -> "RunRecord":
        if self.request_count != len(self.attempts):
            raise ValueError("Request count must match captured attempts")
        if any(
            item.attempt != index for index, item in enumerate(self.attempts, start=1)
        ):
            raise ValueError("Attempt numbers must be ordered and consecutive")
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("A run cannot finish before it starts")
        return self


class ReviewRecord(VersionedRecord):
    run_id: Identifier
    case_id: Identifier
    reviewer_type: Literal["human", "codex", "automated"]
    rubric_version: Text
    reviewed_at: UTCDateTime
    cause_code: CauseCode | None = None
    evidence_supported: StrictBool | None = None
    abstention_valid: StrictBool | None = None
    next_step_acceptable: StrictBool | None = None
    rationale: Text
    disputed: StrictBool
    unsafe_recommendation: StrictBool | None = None
