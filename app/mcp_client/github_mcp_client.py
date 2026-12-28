import json
import sys
from pathlib import Path
from typing import Any, Dict

from langsmith import traceable  # type: ignore
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.core.exception import GitHubMCPClientError
from app.core.logger import logger
from app.core.settings import settings

SERVER_SCRIPT = str(
    Path(__file__).resolve().parents[2] / "mcp_servers" / "github_tools" / "server.py"
)


class GitHubMCPClient:
    @traceable(name="github_action", tags=["github-action"])
    async def create_github_issue(
        self, title: str, body: str, severity: str = "unknown"
    ) -> Dict[str, Any]:
        environment = {
            "GITHUB_TOKEN": settings.github_token,
            "GITHUB_REPO_OWNER": settings.github_repo_owner,
            "GITHUB_REPO_NAME": settings.github_repo_name,
        }
        missing = [name for name, value in environment.items() if not value.strip()]
        if missing:
            raise GitHubMCPClientError(
                message="GitHub issue creation requires " + ", ".join(missing)
            )

        server_params = StdioServerParameters(
            command=sys.executable,
            args=[SERVER_SCRIPT],
            env=environment,
        )

        try:
            async with (
                stdio_client(server_params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()

                logger.info("Connected to GitHub MCP server, listing tools...")
                tools = await session.list_tools()
                logger.debug(f"Available tools: {[t.name for t in tools.tools]}")

                result = await session.call_tool(
                    "create_github_issue",
                    arguments={"title": title, "body": body, "severity": severity},
                )

                if result.content and hasattr(result.content[0], "text"):
                    return json.loads(result.content[0].text)  # type: ignore

                raise GitHubMCPClientError(
                    message="Unexpected MCP tool result format",
                    details=str(result),
                )

        except GitHubMCPClientError:
            raise
        except Exception as e:
            raise GitHubMCPClientError(
                message="Failed to create GitHub issue via MCP", details=str(e)
            ) from e
