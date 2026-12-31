import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import get_args

from app.core.logger import logger
from app.investigation.contracts import ToolName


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
    rejected_tools: list[str] | None = None

    def record_rejected_plan(self, response: str) -> None:
        """Keep only known operation names, never arguments or arbitrary model text."""
        try:
            payload = json.loads(response)
        except (ValueError, RecursionError):
            return
        tools = payload.get("requested_tools") if isinstance(payload, dict) else None
        if not isinstance(tools, list):
            return
        known = (*get_args(ToolName), "create_github_issue")
        self.rejected_tools = []
        for item in tools:
            name = item.get("tool") if isinstance(item, dict) else item
            self.rejected_tools.append(
                name if isinstance(name, str) and name in known else "unknown"
            )


def log_gemini_event(event: GeminiEvent) -> None:
    record = {
        "event": "gemini_attempt",
        "timestamp": datetime.now(UTC).isoformat(),
        **asdict(event),
    }
    if event.rejected_tools is not None:
        record.update(
            investigation_route="rejected",
            requested_tools=event.rejected_tools,
            executed_tools=[],
            evidence_ids=[],
        )
    logger.info("%s", json.dumps(record))
