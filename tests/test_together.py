"""Both servers at once: ifran-mcp acts on the network, nador-mcp monitors it, and the agent connects them."""

import asyncio
import json
import re

from mcp.client import Client
from support import manager, network, options, profile

from ifran_mcp import IfranTools
from ifran_mcp import build_server as ifran_server
from nador_mcp import NadorTools
from nador_mcp import build_server as nador_server


async def call(server, tool, **arguments):
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    if result.is_error:
        raise AssertionError(result.content[0].text)
    return json.loads(result.content[0].text)


async def ended(server, tool, action):
    """The action once it ended, as the agent checks it, with the server's get_actions."""
    for _ in range(200):
        (state,) = (await call(server, tool, action=action["action"]))["actions"]
        if state["state"] != "running":
            return state
        await asyncio.sleep(0.01)
    raise AssertionError("the action never ended")


async def test_the_ran_settings_a_metric_needs_go_through_ifran_s_configure(tmp_path, ansible):
    net = network(ran="ocudu")
    ifran_file = tmp_path / "deployment_model.yaml"
    net.deployment_model.to_yaml_file(str(ifran_file))
    ifran = ifran_server(IfranTools(net.metamodel, net.deployment_model, ifran_file), max_calls_per_minute=1000)
    monitoring = manager(profile(), net)
    await monitoring.deploy(quiet=True)
    tools = NadorTools(monitoring, runs=tmp_path, ifran_model_file=ifran_file)
    nador = nador_server(tools, max_calls_per_minute=1000)
    nador_read_only = nador_server(tools, read_only=True)
    kpis = options("ran_kpis")

    # NADOR refuses the metric, with the exact call to make on IFRAN's server ...
    async with Client(nador) as client:
        refused = (await client.call_tool("nador_set_metric", {"metric": "ran_kpis", "options": kpis})).content[0].text
    assert "ran_kpis needs settings in the RAN first: ifran_configure with " in refused
    settings = json.loads(re.search(r"ifran_configure with (\{.*\}), then ifran_deploy", refused).group(1))
    assert settings["layer"] == "ran"
    assert set(settings["components"]["gnb"]) == {"advanced_config"}
    assert settings["components"]["gnb"]["advanced_config"]["metrics"]["enable_json"] is True

    # ... the same arguments, read without trying, also in read-only mode ...
    needed = await call(nador_read_only, "nador_get_ran_settings", metric="ran_kpis", options=kpis)
    assert needed["ifran_configure"] == settings
    assert (needed["satisfied"], needed["problems"]) == (False, [])

    # ... which IFRAN validates, keeps and saves to its file ...
    configured = await ended(ifran, "ifran_get_actions", await call(ifran, "ifran_configure", **settings))
    assert configured["state"] == "done"

    # ... which NADOR reads again: the metric is deployed.
    assert (await call(nador, "nador_get_ran_settings", metric="ran_kpis", options=kpis))["satisfied"] is True
    started = await call(nador, "nador_set_metric", metric="ran_kpis", options=kpis)
    deployed = await ended(nador, "nador_get_actions", started)
    assert (deployed["state"], deployed["output"]) == ("done", {"before": "off", "after": "running"})
    # Ansible's runs go next to IFRAN's file, as ifran-mcp's do.
    assert tools.monitoring.deployment_model.params.ansible.runner_path == str(tmp_path.resolve() / "ansible-runner")
