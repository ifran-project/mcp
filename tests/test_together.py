"""Both servers at once: ifran-mcp acts on the network, nador-mcp monitors it, and the agent connects them."""

import asyncio
import json

from mcp.client import Client
from support import manager, network, options, profile

from ifran_mcp import IfranTools
from nador_mcp import NadorTools, build_server


async def call(server, tool, **arguments):
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    if result.is_error:
        raise AssertionError(result.content[0].text)
    return json.loads(result.content[0].text)


async def error(server, tool, **arguments):
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text


async def test_the_ran_settings_monitoring_needs_go_through_ifran_s_configure(tmp_path, ansible):
    net = network(ran="ocudu")
    ifran_file = tmp_path / "deployment_model.yaml"
    ifran = IfranTools(net.metamodel, net.deployment_model, ifran_file)
    net.deployment_model.to_yaml_file(str(ifran_file))
    monitoring = manager(profile(), net)
    await monitoring.deploy(quiet=True)
    nador_server = build_server(NadorTools(monitoring, runs=tmp_path, ifran_model_file=ifran_file))
    kpis = options("ran_kpis")

    needed = await call(nador_server, "get_ran_settings", metric="ran_kpis", options=kpis)
    assert needed["metrics"] == ["ran_kpis"]
    assert needed["satisfied"] is False
    assert needed["problems"] == []
    settings = needed["components"]["gnb"]
    assert set(settings) == {"advanced_config"}
    assert settings["advanced_config"]["metrics"]["enable_json"] is True
    refused = await error(nador_server, "deploy_metric", metric="ran_kpis", options=kpis)
    assert "get_ran_settings" in refused
    assert "IFRAN's configure (layer ran)" in refused

    # The agent gives them to IFRAN's server, which validates them, keeps them and saves its file ...
    action = await ifran.configure(layer="ran", components=needed["components"])
    for _ in range(100):
        if ifran.actions.get(action.action).state != "running":
            break
        await asyncio.sleep(0.01)
    assert ifran.actions.get(action.action).state == "done"

    # ... which NADOR reads again: nothing more is needed.
    again = await call(nador_server, "get_ran_settings", metric="ran_kpis", options=kpis)
    assert again == {"metrics": ["ran_kpis"], "satisfied": True, "components": {}, "problems": []}
