"""One scoped MCP session, with at most one conditional replan before diagnosis."""

from contextlib import nullcontext
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
from typing import Literal, get_args

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, StateGraph  # type: ignore
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field

from app.agentic_workflow.state.incident_state import IncidentState
from app.core.constant import Constants
from app.core.enums import ModelType
from app.core.exception import LLMResponseValidationError, LLMTransientError
from app.core.prompt_registry import PromptRegistry
from app.investigation.contracts import ToolName, ToolResult, bind_tool_request
from app.investigation.diagnosis import CurrentEvidence
from app.llm.invocation import GeminiJobJournal, get_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.mcp_client.investigation_mcp_client import (
    InvestigationClient,
    investigation_session,
)
from app.schemas import FollowUpSchema
from mcp_servers.investigation.server import InvestigationInput

_TOOLS: tuple[ToolName, ...] = get_args(ToolName)


class ReadProgress(BaseModel):
    binding: str
    results: list[ToolResult] = Field(default_factory=list, max_length=3)
    executed: list[ToolName] = Field(default_factory=list, max_length=3)
    stop_reason: str | None = None


def _gap(
    state: IncidentState, context: InvestigationInput, results: list[ToolResult]
) -> Literal["conflict", "failed", "empty"] | None:
    if CurrentEvidence.collect(
        state["raw_incident_id"], state["raw_payload"], results, context.scope
    ).conflict:
        return "conflict"
    if any(result.status in ("invalid", "unavailable") for result in results):
        return "failed"
    if any(
        result.status == "empty"
        or (result.tool == "get_service_metrics" and len(result.observations) < 2)
        for result in results
    ):
        return "empty"
    return None


@dataclass
class _Reads:
    context: InvestigationInput
    progress: ReadProgress
    journal: GeminiJobJournal | None
    client: InvestigationClient | None

    async def save(self):
        if self.journal is not None:
            await self.journal.save_investigation(self.progress.model_dump(mode="json"))

    async def read(self, tool: ToolName, position: int) -> ToolResult:
        results = self.progress.results
        bound = bind_tool_request(self.context.scope, {"tool": tool})
        if position < len(results):
            return bound.validate_result(results[position])
        if self.client is None or position >= 3 or any(r.tool == tool for r in results):
            raise LLMResponseValidationError("Invalid investigation sequence")
        # A crash after reservation leaves an unavailable read, never a second dispatch.
        results.append(bound.validate_result({"tool": tool, "status": "unavailable"}))
        await self.save()
        results[position] = await self.client.call({"tool": tool})
        if tool in self.client.executed_tools:
            self.progress.executed.append(tool)
        await self.save()
        return results[position]

    async def run(self, state: IncidentState):
        # Keep both branches inside the lifetime of the same stdio session.
        output = await _read_graph().ainvoke(state, context=self)
        if self.progress.stop_reason is None:
            self.progress.stop_reason = output["stop_reason"]
            await self.save()
        results = output["tool_results"]
        return {
            "requested_tools": output["requested_tools"],
            "rejected_tools": output["rejected_tools"],
            "follow_up_reason": output["follow_up_reason"],
            "stop_reason": output["stop_reason"],
            "executed_tools": self.progress.executed,
            "tool_results": results,
            "tool_statuses": {r.tool: r.status for r in results},
            "evidence_ids": [
                item.evidence_id for result in results for item in result.observations
            ],
        }


async def _initial(state: IncidentState, runtime: Runtime[_Reads]):
    reads = runtime.context
    results = [
        await reads.read(tool, i) for i, tool in enumerate(state["requested_tools"])
    ]
    reason = _gap(state, reads.context, results)
    stop = "observations_received"
    if reason:
        if reads.progress.stop_reason in ("call_limit", "planner_failed"):
            stop = reads.progress.stop_reason
        elif not get_gemini_invoker().can_plan_follow_up():
            stop = "call_limit"
        else:
            stop = "follow_up"
    return {
        "follow_up_reason": reason,
        "stop_reason": stop,
        "tool_results": results,
    }


async def _follow_up(state: IncidentState, runtime: Runtime[_Reads]):
    reads = runtime.context
    requested = state["requested_tools"]
    unused = [name for name in _TOOLS if name not in requested]
    try:
        choice = await get_gemini_invoker().invoke(
            LLMFactory.create(ModelType.LITE),
            Constants.FOLLOW_UP_AGENT,
            Constants.FOLLOW_UP_PROMPT,
            FollowUpSchema,
            PromptRegistry().get_prompt(Constants.FOLLOW_UP_PROMPT),
            {
                "objective": state["investigation_objective"],
                "reason": state["follow_up_reason"],
                "statuses": ", ".join(
                    f"{r.tool}={r.status}" for r in state["tool_results"]
                ),
                "unused": ", ".join(unused),
            },
        )
    except LLMTransientError:
        # The shared invoker owns retries. Keep the remaining evidence usable.
        return {"stop_reason": "planner_failed"}
    tool = choice.tool
    if tool is None:
        return {"stop_reason": "planner_stopped"}
    if tool not in unused:
        return {
            "requested_tools": [*requested, tool],
            "rejected_tools": [tool],
            "stop_reason": "duplicate_tool",
        }
    result = await reads.read(tool, len(requested))
    return {
        "requested_tools": [*requested, tool],
        "tool_results": [*state["tool_results"], result],
        "stop_reason": "tool_limit" if len(requested) == 2 else "follow_up_limit",
    }


@cache
def _read_graph():
    graph = StateGraph(IncidentState, context_schema=_Reads)
    graph.add_node("initial_reads", _initial)
    graph.add_node("follow_up", _follow_up)
    graph.set_entry_point("initial_reads")
    graph.add_conditional_edges(
        "initial_reads",
        lambda s: "follow_up" if s["stop_reason"] == "follow_up" else END,
        ["follow_up", END],
    )
    graph.add_edge("follow_up", END)
    return graph.compile()


async def investigate(state: IncidentState, config: RunnableConfig):
    # Only the caller can bind telemetry. Extracted log fields never grant scope.
    context = (config.get("configurable") or {}).get("investigation")
    journal = get_gemini_invoker().current_journal
    saved = journal.checkpoints[0].get("investigation") if journal else None
    if (
        (saved and saved.get("stop_reason") == "unbound")
        or not isinstance(context, InvestigationInput)
        or (
            context.fixture is not None
            and context.fixture.case_id != context.scope.fixture_id
        )
    ):
        if saved and saved.get("stop_reason") != "unbound":
            raise LLMResponseValidationError("Missing saved investigation binding")
        if journal and not saved:
            await journal.save_investigation({"stop_reason": "unbound"})
        return {
            "investigation_route": "rejected",
            "rejected_tools": state["requested_tools"],
            "stop_reason": "unbound",
        }

    binding = sha256(context.model_dump_json().encode()).hexdigest()
    progress = (
        ReadProgress.model_validate(saved) if saved else ReadProgress(binding=binding)
    )
    if progress.binding != binding:
        raise LLMResponseValidationError("Investigation binding changed")
    session = (
        nullcontext(None)
        if progress.stop_reason
        else investigation_session(
            context.scope,
            context.fixture,
            error_type=context.error_type,
            stack_trace=context.stack_trace,
        )
    )
    async with session as client:
        return await _Reads(context, progress, journal, client).run(state)
