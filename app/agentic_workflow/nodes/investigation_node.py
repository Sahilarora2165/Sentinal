from langchain_core.runnables import RunnableConfig

from app.agentic_workflow.state.incident_state import IncidentState
from app.mcp_client.investigation_mcp_client import investigation_session
from mcp_servers.investigation.server import InvestigationInput


async def investigate(state: IncidentState, config: RunnableConfig):
    # Only the caller can bind telemetry. Extracted log fields never grant scope.
    context = (config.get("configurable") or {}).get("investigation")
    tools = state["requested_tools"]
    if not isinstance(context, InvestigationInput) or (
        context.fixture is not None
        and context.fixture.case_id != context.scope.fixture_id
    ):
        return {"investigation_route": "rejected", "rejected_tools": tools}

    async with investigation_session(
        context.scope,
        context.fixture,
        error_type=context.error_type,
        stack_trace=context.stack_trace,
    ) as client:
        results = [await client.call({"tool": tool}) for tool in tools]
    return {
        "executed_tools": client.executed_tools,
        "tool_results": results,
        "evidence_ids": [
            item.evidence_id for result in results for item in result.observations
        ],
    }
