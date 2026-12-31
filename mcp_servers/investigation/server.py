"""Serve three read-only tools for one pre-bound synthetic investigation."""

import sys
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.investigation.contracts import (
    DEPLOYMENT_LIMIT,
    LOG_LIMIT,
    METRIC_LIMIT,
    InvestigationScope,
    ListDeploymentsResult,
    SearchLogsResult,
    ServiceMetricsResult,
    bind_tool_request,
)
from evaluation.case_contract import CaseTelemetry
from mcp_servers.investigation.deployments import list_deployments
from mcp_servers.investigation.logs import search_logs
from mcp_servers.investigation.metrics import get_service_metrics

INPUT_FILENAME = "investigation.json"


class InvestigationInput(BaseModel):
    """Private bootstrap data written by the application before the child starts."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    scope: InvestigationScope
    fixture: CaseTelemetry | None
    error_type: str | None = None
    stack_trace: str | None = None


def create_server(inputs: InvestigationInput) -> FastMCP:
    server = FastMCP("sentinel-investigation")
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    scope = inputs.scope
    fixtures = {scope.fixture_id: inputs.fixture} if inputs.fixture is not None else {}

    @server.tool(name="search_logs", annotations=read_only)
    def logs(
        limit: Annotated[int, Field(strict=True, ge=1, le=LOG_LIMIT)] | None = None,
    ) -> SearchLogsResult:
        """Find relevant log excerpts in the incident's preceding 15 minutes."""
        call = bind_tool_request(scope, {"tool": "search_logs", "limit": limit})
        return search_logs(
            call, fixtures, error_type=inputs.error_type, stack_trace=inputs.stack_trace
        )

    @server.tool(name="get_service_metrics", annotations=read_only)
    def metrics(
        limit: Annotated[int, Field(strict=True, ge=1, le=METRIC_LIMIT)] | None = None,
    ) -> ServiceMetricsResult:
        """Compare the incident's last five minutes of traffic to the preceding ten."""
        call = bind_tool_request(scope, {"tool": "get_service_metrics", "limit": limit})
        return get_service_metrics(call, fixtures)

    @server.tool(name="list_deployments", annotations=read_only)
    def deployments(
        limit: Annotated[int, Field(strict=True, ge=1, le=DEPLOYMENT_LIMIT)]
        | None = None,
    ) -> ListDeploymentsResult:
        """List deployments in the incident's preceding 60 minutes."""
        call = bind_tool_request(scope, {"tool": "list_deployments", "limit": limit})
        return list_deployments(call, fixtures)

    return server


def main() -> None:
    try:
        inputs = InvestigationInput.model_validate_json(
            Path(INPUT_FILENAME).read_bytes()
        )
    except (OSError, ValidationError):
        print("Could not load the bound investigation input.", file=sys.stderr)
        raise SystemExit(1) from None

    create_server(inputs).run(transport="stdio")


if __name__ == "__main__":
    main()
