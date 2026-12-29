"""Versioned records for synthetic evaluation cases and their scoring references."""

import re
from collections import Counter
from collections.abc import Hashable, Iterable, Sequence
from datetime import UTC
from enum import StrEnum
from itertools import combinations
from typing import Annotated, Literal, TypeVar

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    model_validator,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
UTCDateTime = Annotated[
    AwareDatetime, AfterValidator(lambda value: value.astimezone(UTC))
]
NonnegativeFloat = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
NonnegativeInt = Annotated[int, Field(strict=True, ge=0)]
Split = Literal["development", "test"]
Severity = Literal["P1", "P2", "P3", "P4"]
ToolName = Literal["search_logs", "get_service_metrics", "list_deployments"]


class CauseCode(StrEnum):
    POOL_EXHAUSTION = "pool_exhaustion"
    MISSING_INDEX = "missing_index"
    DEPENDENCY_FAILURE = "dependency_failure"
    DEPENDENCY_TIMEOUT = "dependency_timeout"
    DEPLOYMENT_REGRESSION = "deployment_regression"
    CONFIGURATION_ERROR = "configuration_error"
    EXPECTED_REJECTION = "expected_rejection"
    RATE_LIMITING = "rate_limiting"
    QUEUE_BACKLOG = "queue_backlog"
    STALE_CACHE = "stale_cache"
    CACHE_MISS_STORM = "cache_miss_storm"
    MEMORY_PRESSURE = "memory_pressure"
    CPU_SATURATION = "cpu_saturation"
    STORAGE_EXHAUSTION = "storage_exhaustion"
    RESOURCE_LEAK = "resource_leak"
    DATABASE_DEADLOCK = "database_deadlock"
    CLOCK_SKEW = "clock_skew"
    PATH_MTU_MISMATCH = "path_mtu_mismatch"
    DNS_NEGATIVE_CACHING = "dns_negative_caching"
    CONSUMER_OFFSET_REPLAY = "consumer_offset_replay"
    INTEGER_OVERFLOW = "integer_overflow"
    REPLICA_READ_LAG = "replica_read_lag"
    REDIRECT_LOOP = "redirect_loop"
    UNICODE_NORMALIZATION_MISMATCH = "unicode_normalization_mismatch"
    EMPTY_WINDOW_SKIP = "empty_window_skip"
    PRIORITY_INVERSION = "priority_inversion"


_LABEL_ANNOTATION = re.compile(
    r"""\b(?:(?:expected|reference|ground[ _-]?truth)[ _-]+"""
    r"""(?:answer|cause(?:[ _-]code)?|severity|priority|diagnosis|tools?|label)"""
    r"""|cause_code|accepted_cause_codes|diagnosability|acceptable_tool_sets|tool_hint)"""
    r"""["']?\s*[:=]|\b(?:severity|priority)["']?\s*[:=]\s*["']?P[1-4]\b""",
    re.IGNORECASE,
)
_CAUSE_LABEL = re.compile(
    r"\b(?:" + "|".join(re.escape(code.value) for code in CauseCode) + r")\b",
    re.IGNORECASE,
)


def _observed_text(value: str) -> str:
    if _LABEL_ANNOTATION.search(value) or _CAUSE_LABEL.search(value):
        raise ValueError("Model input contains an evaluation label")
    return value


ObservedText = Annotated[Text, AfterValidator(_observed_text)]
ObservationId = Annotated[Identifier, AfterValidator(_observed_text)]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class VersionedRecord(ContractModel):
    schema_version: Literal[1] = 1


def require_unique(values: Iterable[Hashable], kind: str) -> None:
    entries = tuple(values)
    if len(set(entries)) != len(entries):
        raise ValueError(f"Duplicate {kind}")


class ManifestCase(ContractModel):
    case_id: ObservationId
    family_id: Identifier


class SplitDigests(ContractModel):
    alerts: Digest
    telemetry: Digest
    references: Digest


class SplitCounts(ContractModel):
    cases: NonnegativeInt
    families: NonnegativeInt
    diagnosable: NonnegativeInt
    insufficient: NonnegativeInt
    severity: Annotated[dict[Severity, NonnegativeInt], Field(min_length=4)]


class SplitManifest(VersionedRecord):
    dataset_version: Text
    split: Split
    cases: Annotated[tuple[ManifestCase, ...], Field(min_length=1)]
    digests: SplitDigests
    counts: SplitCounts | None = None

    @model_validator(mode="after")
    def coherent_inventory(self) -> "SplitManifest":
        require_unique((case.case_id for case in self.cases), "manifest case ID")
        if (counts := self.counts) and (
            counts.cases != len(self.cases)
            or counts.families != len({case.family_id for case in self.cases})
            or counts.diagnosable + counts.insufficient != counts.cases
            or sum(counts.severity.values()) != counts.cases
        ):
            raise ValueError("Manifest counts differ from case inventory")
        return self


class Alert(VersionedRecord):
    """The only case record given to the model at the start of a run."""

    case_id: ObservationId
    incident_at: UTCDateTime
    service: ObservedText
    environment: ObservedText
    source: ObservedText
    sanitized_log: ObservedText
    observed_impact: ObservedText


class TelemetryRecord(ContractModel):
    evidence_id: ObservationId
    timestamp: UTCDateTime
    service: ObservedText
    environment: ObservedText
    source: ObservedText


class ServiceLog(TelemetryRecord):
    kind: Literal["log"]
    level: ObservedText
    message: ObservedText


class RequestSample(TelemetryRecord):
    kind: Literal["request_sample"]
    is_error: StrictBool
    latency_ms: NonnegativeFloat | None = None


class DeploymentEvent(TelemetryRecord):
    kind: Literal["deployment"]
    deployment_version: ObservedText
    state: ObservedText
    summary: ObservedText


TelemetryEntry = Annotated[
    ServiceLog | RequestSample | DeploymentEvent, Field(discriminator="kind")
]


class CaseTelemetry(VersionedRecord):
    case_id: ObservationId
    records: tuple[TelemetryEntry, ...]

    @model_validator(mode="after")
    def unique_evidence_ids(self) -> "CaseTelemetry":
        require_unique(
            (record.evidence_id for record in self.records), "telemetry evidence ID"
        )
        return self


class SupportingFact(ContractModel):
    evidence_id: Identifier
    fact: Text


class Reference(VersionedRecord):
    """Expected answers for the scorer, stored independently of inputs."""

    case_id: Identifier
    rubric_version: Text
    diagnosable: StrictBool
    accepted_cause_codes: tuple[CauseCode, ...]
    severity: Severity
    acceptable_tool_sets: Annotated[
        tuple[tuple[ToolName, ...], ...], Field(min_length=1)
    ]
    supporting_facts: tuple[SupportingFact, ...]
    contraindications: tuple[Text, ...]
    next_step_rubric: Text

    @model_validator(mode="after")
    def coherent_reference(self) -> "Reference":
        if self.diagnosable and (
            not self.accepted_cause_codes or not self.supporting_facts
        ):
            raise ValueError(
                "Diagnosable references require accepted causes and supporting facts"
            )
        if not self.diagnosable and self.accepted_cause_codes:
            raise ValueError("An insufficient-evidence reference cannot claim a cause")
        require_unique(self.accepted_cause_codes, "accepted cause code")

        for tools in self.acceptable_tool_sets:
            require_unique(tools, "tool in acceptable set")
        tool_sets = tuple(frozenset(tools) for tools in self.acceptable_tool_sets)
        require_unique(tool_sets, "acceptable tool set")
        if any(a < b or b < a for a, b in combinations(tool_sets, 2)):
            raise ValueError("Acceptable tool sets must be minimal")
        return self


CaseRecord = TypeVar("CaseRecord", Alert, CaseTelemetry, Reference)


def _index(
    records: Sequence[CaseRecord], expected_ids: set[str], kind: str
) -> dict[str, CaseRecord]:
    require_unique((record.case_id for record in records), f"{kind} case ID")
    indexed = {record.case_id: record for record in records}
    if indexed.keys() != expected_ids:
        missing = sorted(expected_ids - indexed.keys())
        unexpected = sorted(indexed.keys() - expected_ids)
        raise ValueError(
            f"{kind} case IDs differ from manifest: missing {missing}, unexpected {unexpected}"
        )
    return indexed


def validate_split(
    manifest: SplitManifest,
    alerts: Sequence[Alert],
    telemetry: Sequence[CaseTelemetry],
    references: Sequence[Reference],
) -> None:
    """Cross-check one already selected split at authoring or scoring time."""
    expected_ids = {case.case_id for case in manifest.cases}
    _index(alerts, expected_ids, "alert")
    telemetry_by_id = _index(telemetry, expected_ids, "telemetry")
    reference_by_id = _index(references, expected_ids, "reference")
    if counts := manifest.counts:
        diagnosable = sum(reference.diagnosable for reference in references)
        severity = Counter(reference.severity for reference in references)
        if counts.diagnosable != diagnosable or Counter(counts.severity) != severity:
            raise ValueError("Manifest counts differ from references")

    for case in manifest.cases:
        case_id = case.case_id
        available_ids = {
            record.evidence_id for record in telemetry_by_id[case_id].records
        }
        if case_id in available_ids:
            raise ValueError(f"Duplicate alert and telemetry evidence ID for {case_id}")
        available_ids.add(case_id)
        required_ids = {
            fact.evidence_id for fact in reference_by_id[case_id].supporting_facts
        }
        if missing := required_ids - available_ids:
            raise ValueError(
                f"Unknown supporting evidence for {case_id}: {sorted(missing)}"
            )
