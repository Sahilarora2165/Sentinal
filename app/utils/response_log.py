import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from app.core.logger import logger


@dataclass
class GeminiEvent:
    run_id: str
    incident_id: int | None
    stage: str
    model: str
    temperature: float | None
    prompt_id: str
    prompt_sha256: str
    schema_sha256: str
    estimated_input_tokens: int
    truncated_history: bool
    attempt: int | None = None
    status: str = "blocked"
    reason: str | None = None
    retry_reason: str | None = None
    model_version: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    thinking_tokens: int | None = None
    total_tokens: int | None = None
    duration_ms: int | None = None
    job_elapsed_ms: int = 0
    quota_wait_ms: int = 0


def log_gemini_event(event: GeminiEvent) -> None:
    record = {
        "event": "gemini_attempt",
        "timestamp": datetime.now(UTC).isoformat(),
        **asdict(event),
    }
    logger.info("%s", json.dumps(record))
