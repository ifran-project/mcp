"""The server as clients reach it: ``nador-mcp`` started on stdio, and ``serve`` from a notebook over HTTP."""

import json
import sys

import pytest
import yaml
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from support import manager, options, profile

from nador_mcp import NadorTools, build_server, serve


@pytest.mark.integration
async def test_the_command_serves_a_saved_deployment_on_stdio(tmp_path):
    monitoring = manager(profile(metrics={"rtt": options("rtt")}))
    metamodel, model = tmp_path / "metamodel.yaml", tmp_path / "model.yaml"
    metamodel.write_text(yaml.safe_dump(monitoring.metamodel.model_dump(mode="json")))
    model.write_text(yaml.safe_dump(monitoring.deployment_model.model_dump(mode="json")))
    command = "from nador_mcp.server import main; main()"
    arguments = ["-c", command, "--metamodel", str(metamodel), "--model", str(model), "--runs", str(tmp_path)]
    files = {"IFRAN_MCP_FILES": str(tmp_path / "files")}  # its default folder, not the home folder
    async with Client(StdioServerParameters(command=sys.executable, args=arguments, env=files)) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}
        deployed = yaml.safe_load((await client.read_resource("nador://profile")).contents[0].text)
    assert {"nador_query_metric", "nador_get_handover_report", "nador_start_experiment"} <= tools
    assert deployed["metrics"]["e2e"]["rtt"]


@pytest.mark.integration
async def test_a_notebook_serves_its_live_deployment_over_http(tmp_path):
    tools = NadorTools(manager(profile(metrics={"rtt": options("rtt")})), runs=tmp_path)
    running = await serve(build_server(tools, read_only=True), port=0)
    try:
        assert running.client_command() == f"claude mcp add --transport http nador {running.url}"
        assert tools.actions.summary_lines() == "No action yet"
        async with Client(running.url) as client:
            tools = {tool.name for tool in (await client.list_tools()).tools}
            actions = await client.call_tool("nador_get_actions", {})
        assert "nador_start_experiment" not in tools
        assert json.loads(actions.content[0].text) == {"actions": [], "next_cursor": None}
    finally:
        await running.stop()
    assert not running.running


async def test_the_server_only_listens_on_this_machine():
    with pytest.raises(ValueError, match="loopback address only"):
        await serve(build_server(NadorTools(manager(profile()))), host="0.0.0.0")  # noqa: S104 - what is refused


@pytest.mark.integration
async def test_a_busy_port_is_reported():
    first = await serve(build_server(NadorTools(manager(profile()))), port=0)
    try:
        port = int(first.url.rsplit(":", 1)[1].split("/")[0])
        with pytest.raises(OSError, match=f"Cannot serve on 127.0.0.1:{port}"):
            await serve(build_server(NadorTools(manager(profile()))), port=port)
    finally:
        await first.stop()
