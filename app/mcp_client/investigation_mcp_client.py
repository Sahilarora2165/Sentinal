"""Use one local MCP subprocess for a bound investigation."""

import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from mcp import ClientSession, McpError, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

from app.core.redaction import redact_text
from app.investigation.contracts import (
    InvestigationScope,
    ToolName,
    ToolResult,
    bind_tool_request,
)
from evaluation.case_contract import CaseTelemetry
from mcp_servers.investigation.server import INPUT_FILENAME, InvestigationInput

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_TOOL_TIMEOUT_SECONDS = 2
_STARTUP_TIMEOUT_SECONDS = 5
_TOOLS = {"search_logs", "get_service_metrics", "list_deployments"}
_SESSION_ERRORS = (
    McpError,
    OSError,
    BrokenResourceError,
    ClosedResourceError,
    EndOfStream,
    RuntimeError,
    ValueError,
)


def _server_parameters(workspace: Path) -> StdioServerParameters:
    # The SDK adds only its platform-specific OS allowlist. The module search
    # path is fixed here, and the private cwd prevents loading a project .env.
    return StdioServerParameters(
        command=sys.executable,
        args=["-P", "-s", "-m", "mcp_servers.investigation.server"],
        cwd=workspace,
        env=get_default_environment() | {"PYTHONPATH": str(_PROJECT_ROOT)},
    )


class InvestigationClient:
    def __init__(self, scope: InvestigationScope) -> None:
        self._scope = scope
        self._session: ClientSession | None = None
        self.executed_tools: list[ToolName] = []

    async def call(self, payload: object) -> ToolResult:
        """Validate a planner request and return only validated structured evidence."""
        call = bind_tool_request(self._scope, payload)
        session = self._session
        if session is not None:
            try:
                async with asyncio.timeout(_TOOL_TIMEOUT_SECONDS):
                    self.executed_tools.append(call.request.tool)
                    response = await session.call_tool(
                        call.request.tool,
                        arguments=call.request.model_dump(
                            exclude={"tool"}, exclude_none=True
                        ),
                    )
                    if not response.isError:
                        return call.validate_result(response.structuredContent)
                    logger.warning(
                        "Investigation tool %s returned an error", call.request.tool
                    )
            except _SESSION_ERRORS as error:
                # Protocol exceptions can contain raw tool content.
                logger.warning(
                    "Investigation tool %s failed (%s)",
                    call.request.tool,
                    type(error).__name__,
                )
        return call.validate_result(
            {"tool": call.request.tool, "status": "unavailable"}
        )


@asynccontextmanager
async def investigation_session(
    scope: InvestigationScope,
    fixture: CaseTelemetry | None,
    *,
    error_type: str | None = None,
    stack_trace: str | None = None,
) -> AsyncIterator[InvestigationClient]:
    """Bind trusted inputs once and close the child when the investigation ends."""
    client = InvestigationClient(scope)
    stack = AsyncExitStack()
    try:
        try:
            workspace = Path(
                stack.enter_context(TemporaryDirectory(prefix="sentinel-mcp-"))
            )
            inputs = InvestigationInput(
                scope=scope,
                fixture=fixture,
                error_type=redact_text(error_type) if error_type else None,
                stack_trace=redact_text(stack_trace) if stack_trace else None,
            )
            (workspace / INPUT_FILENAME).write_text(
                inputs.model_dump_json(), encoding="utf-8"
            )
            read, write = await stack.enter_async_context(
                stdio_client(_server_parameters(workspace), errlog=sys.stderr)
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            async with asyncio.timeout(_STARTUP_TIMEOUT_SECONDS):
                await session.initialize()
                catalog = await session.list_tools()
                names = [tool.name for tool in catalog.tools]
                if (
                    catalog.nextCursor is not None
                    or len(names) != len(_TOOLS)
                    or set(names) != _TOOLS
                ):
                    raise ValueError("Unexpected investigation tool catalog")
                client._session = session
        except _SESSION_ERRORS as error:
            logger.warning(
                "Investigation MCP startup failed (%s)", type(error).__name__
            )
        yield client
    finally:
        client._session = None
        try:
            await stack.aclose()
        except (OSError, ExceptionGroup) as error:
            logger.warning(
                "Investigation MCP shutdown failed (%s)", type(error).__name__
            )
