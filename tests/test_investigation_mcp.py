import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS
from pydantic import ValidationError

from app.investigation.contracts import InvestigationScope
from app.mcp_client import investigation_mcp_client as client_module
from app.mcp_client.investigation_mcp_client import investigation_session
from evaluation.case_contract import CaseTelemetry

TOOL_NAMES = {"search_logs", "get_service_metrics", "list_deployments"}


@pytest.fixture
def scope():
    return InvestigationScope(
        fixture_id="case-stdio",
        service="checkout",
        environment="test-us",
        incident_at=datetime(2026, 12, 1, 12, tzinfo=UTC),
    )


@pytest.fixture
def telemetry(scope):
    fields = {
        "timestamp": scope.incident_at,
        "service": scope.service,
        "environment": scope.environment,
        "source": "synthetic-observer",
    }
    return CaseTelemetry.model_validate(
        {
            "case_id": scope.fixture_id,
            "records": [
                fields
                | {
                    "kind": "log",
                    "evidence_id": "log-a",
                    "level": "warning",
                    "message": "Synthetic warning",
                },
                fields
                | {
                    "kind": "log",
                    "evidence_id": "log-b",
                    "level": "error",
                    "message": "TimeoutError",
                },
                fields
                | {
                    "kind": "request_sample",
                    "evidence_id": "sample-a",
                    "is_error": True,
                    "latency_ms": 15,
                },
                fields
                | {
                    "kind": "deployment",
                    "evidence_id": "deploy-a",
                    "deployment_version": "v3",
                    "state": "rolled_back",
                    "summary": "Restored prior release.",
                },
            ],
        }
    )


@pytest.fixture
def spawned_processes(monkeypatch):
    # Track only the process started by the real SDK transport.
    open_process = anyio.open_process
    processes = []

    async def record_process(*args, **kwargs):
        process = await open_process(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(anyio, "open_process", record_process)
    return processes


async def test_real_server_calls_all_three_in_one_session(
    scope, telemetry, spawned_processes
):
    async with investigation_session(
        scope, telemetry, error_type="TimeoutError"
    ) as client:
        log = await client.call({"tool": "search_logs", "limit": 1})
        metric = await client.call({"tool": "get_service_metrics"})
        deployment = await client.call({"tool": "list_deployments"})

        assert len(spawned_processes) == 1
        assert spawned_processes[0].returncode is None
        assert log.tool == "search_logs"
        assert metric.tool == "get_service_metrics"
        assert deployment.tool == "list_deployments"
        assert log.status == metric.status == deployment.status == "ok"
        assert log.observations[0].evidence_id == "log-b"
        assert log.truncated is True
        assert metric.observations[1].value.p95_latency_ms == 15
        assert deployment.observations[0].value.state == "rolled_back"

    assert spawned_processes[0].returncode is not None
    assert (await client.call({"tool": "search_logs"})).status == "unavailable"


async def test_request_cannot_override_bound_scope(scope, telemetry):
    async with investigation_session(scope, telemetry) as client:
        for payload in (
            {"tool": "search_logs", "fixture_id": "case-other"},
            {"tool": "list_deployments", "limit": 4},
            {"tool": "create_github_issue"},
        ):
            with pytest.raises(ValidationError):
                await client.call(payload)
        assert (await client.call({"tool": "search_logs"})).status == "ok"


async def test_server_discovery_and_process_environment(
    scope, telemetry, tmp_path, monkeypatch, capfd
):
    canaries = {
        "GOOGLE_API_KEY": "synthetic-parent-google",
        "GITHUB_TOKEN": "synthetic-parent-github",
        "LANGCHAIN_API_KEY": "synthetic-parent-langchain",
        "LANGSMITH_API_KEY": "synthetic-parent-langsmith",
        "OPENAI_API_KEY": "synthetic-parent-openai",
        "SENTINEL_REVIEWER_KEY": "synthetic-parent-reviewer",
        "DATABASE_URL": "synthetic-parent-database",
        "CUSTOM_CREDENTIAL": "synthetic-parent-custom",
        "PYTHONPATH": str(tmp_path / "untrusted-python-path"),
    }
    monkeypatch.chdir(tmp_path)
    for name, value in canaries.items():
        monkeypatch.setenv(name, value)
    (tmp_path / ".env").write_text("GOOGLE_API_KEY=synthetic-parent-dotenv\n")
    probe_file = tmp_path / "environment-probe.json"
    server_parameters = client_module._server_parameters

    def probe_directory(workspace):
        params = server_parameters(workspace)
        assert params.env is not None
        assert set(params.env) <= set(DEFAULT_INHERITED_ENV_VARS) | {"PYTHONPATH"}
        code = """
import json
import os
import runpy
import sys
from pathlib import Path

from app.core.settings import settings

Path(sys.argv[2]).write_text(json.dumps({
    "names": list(os.environ),
    "pythonpath": os.environ.get("PYTHONPATH"),
    "dotenv_key_present": bool(settings.google_api_key),
}))
print("investigation stderr probe", file=sys.stderr, flush=True)
runpy.run_module(sys.argv[1], run_name="__main__")
"""
        assert params.args[-2] == "-m"
        params.args = [*params.args[:-2], "-c", code, params.args[-1], str(probe_file)]
        return params

    # Read discovery through the protocol while launching the actual server with a
    # probe around the same production command and per-investigation bootstrap.
    monkeypatch.setattr(client_module, "_server_parameters", probe_directory)
    tool_names = set()
    discovery = ClientSession.list_tools

    async def list_tools(session, *args, **kwargs):
        result = await discovery(session, *args, **kwargs)
        tool_names.update(tool.name for tool in result.tools)
        assert all(
            tool.annotations and tool.annotations.readOnlyHint for tool in result.tools
        )
        assert all(tool.outputSchema for tool in result.tools)
        return result

    monkeypatch.setattr(ClientSession, "list_tools", list_tools)
    async with investigation_session(scope, telemetry) as client:
        assert (await client.call({"tool": "search_logs"})).status == "ok"

    assert tool_names == TOOL_NAMES
    probe = json.loads(probe_file.read_text())
    assert set(probe["names"]).isdisjoint(canaries.keys() - {"PYTHONPATH"})
    assert probe["pythonpath"] != canaries["PYTHONPATH"]
    assert probe["dotenv_key_present"] is False
    output = capfd.readouterr()
    assert output.out == ""
    assert "investigation stderr probe" in output.err


FAULTY_SERVER = """
import json
import sys
import time

failure = sys.argv[1]
names = ("search_logs", "get_service_metrics", "list_deployments")
if failure == "startup-exit":
    sys.exit(3)
if failure == "unexpected-tool":
    names += ("create_github_issue",)

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    response = {"jsonrpc": "2.0", "id": request.get("id")}
    if method == "initialize":
        version = request["params"]["protocolVersion"]
        if failure == "unsupported-protocol":
            version = "unsupported"
        response["result"] = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "synthetic-faults", "version": "1"},
        }
    elif method == "tools/list":
        response["result"] = {
            "tools": [{"name": name, "inputSchema": {"type": "object"}} for name in names]
        }
    elif method == "tools/call":
        if failure == "early-exit":
            sys.exit(3)
        elif failure == "timeout":
            time.sleep(60)
        elif failure == "rpc-error":
            response["error"] = {"code": -32603, "message": "synthetic error"}
        elif failure == "tool-error":
            response["result"] = {"content": [], "isError": True}
        elif failure == "missing-structured":
            response["result"] = {
                "content": [{"type": "text", "text": '{"tool":"search_logs","status":"empty"}'}]
            }
        elif failure == "malformed-structured":
            response["result"] = {
                "content": [],
                "structuredContent": {"tool": "search_logs", "status": "ok"},
            }
        elif failure == "unexpected-tool":
            response["result"] = {
                "content": [],
                "structuredContent": {"tool": "search_logs", "status": "empty"},
            }
        else:
            response["result"] = {
                "content": [],
                "structuredContent": {
                    "tool": "search_logs",
                    "status": "ok",
                    "observations": [{
                        "fixture_id": "case-other",
                        "service": "checkout",
                        "environment": "test-us",
                        "evidence_id": "wrong-scope",
                        "timestamp": "2026-12-01T12:00:00Z",
                        "source": "synthetic",
                        "excerpt": "Out-of-scope observation",
                    }],
                },
            }
    else:
        continue
    print(json.dumps(response), flush=True)
"""


@pytest.mark.parametrize(
    "failure",
    [
        "wrong-scope",
        "malformed-structured",
        "missing-structured",
        "tool-error",
        "rpc-error",
        "timeout",
        "early-exit",
        "startup-exit",
        "unsupported-protocol",
        "unexpected-tool",
    ],
)
async def test_real_faults_return_unavailable_and_reap_process(
    scope, telemetry, failure, monkeypatch, spawned_processes
):
    def parameters(workspace: Path) -> StdioServerParameters:
        return StdioServerParameters(
            command=sys.executable,
            args=["-I", "-c", FAULTY_SERVER, failure],
            cwd=workspace,
        )

    monkeypatch.setattr(client_module, "_server_parameters", parameters)
    async with investigation_session(scope, telemetry) as client:
        started = monotonic()
        result = await client.call({"tool": "search_logs"})
        elapsed = monotonic() - started

    assert result.tool == "search_logs"
    assert result.status == "unavailable"
    assert result.observations == ()
    assert len(spawned_processes) == 1
    assert spawned_processes[0].returncode is not None
    if failure == "timeout":
        assert 1.9 <= elapsed < 3


async def test_empty_and_unavailable_remain_distinct(scope):
    async with investigation_session(
        scope, CaseTelemetry(case_id=scope.fixture_id, records=())
    ) as client:
        assert (await client.call({"tool": "list_deployments"})).status == "empty"

    async with investigation_session(scope, None) as client:
        assert (await client.call({"tool": "list_deployments"})).status == "unavailable"


async def test_start_failure_returns_unavailable(scope, monkeypatch):
    def parameters(workspace: Path) -> StdioServerParameters:
        return StdioServerParameters(
            command=str(workspace / "missing-python"), cwd=workspace
        )

    monkeypatch.setattr(client_module, "_server_parameters", parameters)
    async with investigation_session(scope, None) as client:
        assert (
            await client.call({"tool": "get_service_metrics"})
        ).status == "unavailable"
