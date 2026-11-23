"""``nador-mcp`` as an MCP client starts it: a process on stdio, restoring a saved deployment."""

import json
import sys

import pytest
import yaml
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from support import manager, options, profile


@pytest.mark.integration
async def test_the_command_serves_a_saved_deployment_on_stdio(tmp_path):
    monitoring = manager(profile(metrics={"rtt": options("rtt")}))
    metamodel, model = tmp_path / "metamodel.yaml", tmp_path / "model.yaml"
    metamodel.write_text(yaml.safe_dump(monitoring.metamodel.model_dump(mode="json")))
    model.write_text(yaml.safe_dump(monitoring.deployment_model.model_dump(mode="json")))
    command = "from nador.mcp.server import main; main()"
    arguments = ["-c", command, "--metamodel", str(metamodel), "--model", str(model), "--runs", str(tmp_path)]
    async with Client(StdioServerParameters(command=sys.executable, args=arguments)) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}
        status = await client.call_tool("probe_status", {})
    assert {"query_metric", "handover_report", "start_experiment"} <= tools
    assert [metric["metric"] for metric in json.loads(status.content[0].text)["metrics"]] == ["rtt"]
