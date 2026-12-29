"""Tests of the IFRAN MCP server: IFRAN's managers are replaced by fakes."""

import asyncio
import json
import os
import shutil
import sysconfig
from pathlib import Path

import pytest
from ifran.deployment import BaseManagement
from ifran.models.deployment import DeploymentModel
from ifran.models.k8s import K8SStatus
from mcp.client import Client
from pydantic import BaseModel

from ifran_mcp import IfranTools, build_server, serving
from ifran_mcp import server as mcp_server
from ifran_mcp import tools as mcp_tools
from ifran_mcp.actions import ActionRunner, write_atomically
from ifran_mcp.results import Action

HERE = Path(__file__).parent
GATE = asyncio.Event()
CALLS = []


class FakeCore(BaseManagement):
    """Deploys and removes the core in the deployment model only, once GATE opens."""

    async def deploy(self, **kwargs):
        CALLS.append(("deploy", kwargs))
        await GATE.wait()
        for component in self.deployment_model.core.components.values():
            component.is_installed = True

    async def remove(self, **kwargs):
        CALLS.append(("remove", kwargs))
        await GATE.wait()
        for component in self.deployment_model.core.components.values():
            component.is_installed = False
        raise RuntimeError("helm uninstall failed on node1")

    async def register_ues(self, **kwargs):
        CALLS.append(("register_ues", kwargs))


class FakeRAN(BaseManagement):
    async def deploy(self, **kwargs):
        CALLS.append(("deploy ran", kwargs))
        for component in self.deployment_model.ran.components.values():
            component.is_installed = True

    async def get_logs(self, components, since_seconds, flatten, **kwargs):
        CALLS.append(("get_logs", components, since_seconds, flatten))
        gnb = "\n".join(f"\x1b[0mline {i}\n" for i in range(500))  # OAI's colors, and a blank line after each
        return {components[0]: {"gnb": gnb, "tcpdump": "one"}}

    async def run_command(self, command, components, flatten, **kwargs):
        CALLS.append(("run_command ran", command, components, flatten))
        return dict.fromkeys(components, "PING 11.1.1.1: 0% packet loss")


@pytest.fixture
def tools(tmp_path, monkeypatch):
    shutil.copy(HERE / "deployment_model.yaml", tmp_path / "deployment_model.yaml")
    monkeypatch.setitem(mcp_tools.MANAGERS, "core", FakeCore)
    monkeypatch.setitem(mcp_tools.MANAGERS, "ran", FakeRAN)
    monkeypatch.setattr(mcp_tools, "CoreManagement", FakeCore)
    GATE.clear()
    CALLS.clear()
    for component in (
        tools := IfranTools.from_files(HERE / "metamodel.yaml", tmp_path / "deployment_model.yaml")
    ).deployment_model.core.components.values():
        component.is_installed = False
    return tools


async def until_ended(client, handle):
    for _ in range(100):
        (state,) = (await client.call_tool("ifran_get_actions", {"action": handle})).structured_content["actions"]
        if state["state"] != "running":
            return state
        await asyncio.sleep(0.01)
    raise AssertionError("the action never ended")


async def test_tools_are_listed_in_order_with_titles_schemas_and_annotations(tools):
    async with Client(build_server(tools, allow_commands=True)) as client:
        listed = (await client.list_tools()).tools
    expected = [f"ifran_{tool.function.__name__}" for tool in mcp_server.ifran_tools(tools, allow_commands=True)]
    assert [tool.name for tool in listed] == expected
    assert len(listed) == 16
    assert all(tool.title and tool.description and tool.output_schema for tool in listed)
    remove = next(tool for tool in listed if tool.name == "ifran_remove")
    assert remove.annotations.destructive_hint is True
    assert remove.input_schema["properties"]["layer"]["enum"] == ["network", "kubernetes", "core", "ric", "ran", "ues"]


async def test_read_only_leaves_out_the_tools_that_act(tools):
    async with Client(build_server(tools, read_only=True)) as client:
        names = [tool.name for tool in (await client.list_tools()).tools]
    assert names == ["ifran_get_status", "ifran_get_logs", "ifran_get_actions", "ifran_check_network"]


def test_a_server_started_outside_its_environment_finds_ansible_playbook(tools, monkeypatch):
    # An MCP client starts .../venv/bin/ifran-mcp without activating the venv: IFRAN's ansible-playbook is beside it
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    build_server(tools)
    scripts = sysconfig.get_path("scripts")
    assert os.environ["PATH"].split(os.pathsep) == [scripts, "/usr/bin", "/bin"]
    build_server(tools)  # once only
    assert os.environ["PATH"].split(os.pathsep).count(scripts) == 1


async def test_an_action_runs_in_the_background_and_updates_the_saved_model(tools):
    async with Client(build_server(tools)) as client:
        started = await client.call_tool("ifran_deploy", {"layer": "core"})
        handle = started.structured_content["action"]
        assert started.structured_content["state"] == "running"
        assert json.loads(started.content[0].text) == started.structured_content
        status = (await client.call_tool("ifran_get_status", {})).structured_content
        assert status["running_action"] == handle
        busy = await client.call_tool("ifran_remove", {"layer": "core"})
        assert busy.is_error
        assert "is still running" in busy.content[0].text
        GATE.set()
        ended = await until_ended(client, handle)
        status = (await client.call_tool("ifran_get_status", {})).structured_content
    assert ended["state"] == "done"
    assert ended["tool"] == "ifran_deploy"
    assert ended["seconds"] is not None
    assert CALLS == [("deploy", {"quiet": True})]
    core = {c["name"]: c["state"] for c in status["components"] if c["layer"] == "core"}
    assert set(core.values()) == {"installed"}
    saved = (tools.deployment_model_file).read_text()
    assert "is_installed: true" in saved
    lines = [json.loads(line) for line in tools.actions.record_file.read_text().splitlines()]
    assert [(line["action"], line["state"]) for line in lines] == [(handle, "running"), (handle, "done")]


def test_a_model_file_is_written_whole_or_not_at_all(tmp_path):
    path = tmp_path / "deployment_model.yaml"
    path.write_text("old")
    write_atomically(path, "new")
    assert path.read_text() == "new"
    assert [p.name for p in tmp_path.iterdir()] == ["deployment_model.yaml"]


async def test_a_failed_action_says_why_and_keeps_what_it_changed(tools):
    GATE.set()
    async with Client(build_server(tools)) as client:
        handle = (await client.call_tool("ifran_remove", {"layer": "core"})).structured_content["action"]
        ended = await until_ended(client, handle)
        listed = (await client.call_tool("ifran_get_actions", {})).structured_content
    assert ended["state"] == "failed"
    assert ended["error"] == "helm uninstall failed on node1"
    assert [action["action"] for action in listed["actions"]] == [handle]


async def test_inputs_outside_the_schema_are_refused(tools):
    async with Client(build_server(tools)) as client:
        layer = await client.call_tool("ifran_deploy", {"layer": "everything"})
        lines = await client.call_tool("ifran_get_logs", {"layer": "ran", "component": "gnb", "lines": 5000})
    assert layer.is_error
    assert lines.is_error
    assert "less than or equal to 1000" in lines.content[0].text


async def test_logs_come_in_pages_from_the_last_lines_of_each_container_without_colors_or_blank_lines(tools):
    gnb = {"layer": "ran", "component": "gnb", "lines": 3}
    async with Client(build_server(tools)) as client:
        last = (await client.call_tool("ifran_get_logs", gnb)).structured_content
        older = (await client.call_tool("ifran_get_logs", gnb | {"cursor": last["next_cursor"]})).structured_content
        first = (await client.call_tool("ifran_get_logs", gnb | {"cursor": "498"})).structured_content
        unknown = await client.call_tool("ifran_get_logs", {"layer": "ran", "component": "cu"})
        invalid = await client.call_tool("ifran_get_logs", gnb | {"cursor": "yesterday"})
    assert last["containers"] == {"gnb": "line 497\nline 498\nline 499", "tcpdump": "one"}
    assert last["next_cursor"] == "3"
    assert older["containers"] == {"gnb": "line 494\nline 495\nline 496", "tcpdump": ""}
    assert first["containers"]["gnb"] == "line 0\nline 1"
    assert first["next_cursor"] is None
    assert CALLS[0] == ("get_logs", ["gnb"], 3600, False)
    assert "Invalid cursor" in invalid.content[0].text
    assert "ran components: ['gnb']" in unknown.content[0].text


async def test_subscribers_and_ues_are_checked_by_name(tools):
    GATE.set()
    async with Client(build_server(tools)) as client:
        unknown = await client.call_tool("ifran_manage_subscribers", {"operation": "register", "ues": ["ghost"]})
        handle = (
            await client.call_tool("ifran_manage_subscribers", {"operation": "register", "ues": ["sim_ue"]})
        ).structured_content["action"]
        await until_ended(client, handle)
        cots = await client.call_tool("ifran_manage_ues", {"operation": "connect"})
    assert unknown.is_error
    assert "Unknown UEs: ['ghost']" in unknown.content[0].text
    assert ("register_ues", {"ues": ["sim_ue"], "quiet": True}) in CALLS
    assert cots.is_error
    assert "No COTS UEs" in cots.content[0].text


async def test_the_deployment_resource_hides_credentials(tools):
    async with Client(build_server(tools)) as client:
        text = (await client.read_resource("ifran://deployment")).contents[0].text
    deployment = json.loads(text)
    assert deployment["ues"]["sim_ue"]["config"]["authenticationData"] == "<hidden>"
    assert "fec86ba6eb707ed08905757b1bb44b8f" not in text


async def test_tool_calls_are_rate_limited(tools):
    async with Client(build_server(tools, max_calls_per_minute=2)) as client:
        await client.call_tool("ifran_get_status", {})
        await client.call_tool("ifran_get_actions", {})
        refused = await client.call_tool("ifran_get_status", {})
    assert refused.is_error
    assert "Too many tool calls: at most 2 a minute" in refused.content[0].text


class FakeMachines(BaseManagement):
    """Runs commands nowhere: records them and prints a long output."""

    async def run_command(self, **kwargs):
        CALLS.append(("run_command", kwargs))
        return dict.fromkeys(kwargs["resources"], "x" * 30000 + "end")


async def test_run_command_is_only_served_when_allowed(tools):
    async with Client(build_server(tools)) as client:
        default = [tool.name for tool in (await client.list_tools()).tools]
    async with Client(build_server(tools, allow_commands=True)) as client:
        allowed = {tool.name: tool for tool in (await client.list_tools()).tools}
    async with Client(build_server(tools, read_only=True, allow_commands=True)) as client:
        read_only = [tool.name for tool in (await client.list_tools()).tools]
    assert "ifran_run_command" not in default
    assert "ifran_run_command" not in read_only
    assert allowed["ifran_run_command"].annotations.destructive_hint is True


async def test_run_command_runs_as_an_action_and_keeps_the_end_of_the_output(tools, monkeypatch):
    monkeypatch.setattr(mcp_tools, "ProvisioningManagement", FakeMachines)
    async with Client(build_server(tools, allow_commands=True)) as client:
        unknown = await client.call_tool(
            "ifran_run_command", {"target": "nodes", "names": ["node9"], "command": ["ls"]}
        )
        empty = await client.call_tool("ifran_run_command", {"target": "nodes", "names": ["node1"], "command": []})
        started = await client.call_tool(
            "ifran_run_command",
            {"target": "nodes", "names": ["node1", "node2"], "command": ["ip", "addr"], "sudo": True},
        )
        ended = await until_ended(client, started.structured_content["action"])
    assert unknown.is_error
    assert "Unknown nodes: ['node9']" in unknown.content[0].text
    assert empty.is_error
    assert CALLS == [
        (
            "run_command",
            {
                "command": ["ip", "addr"],
                "resources": ["node1", "node2"],
                "become": True,
                "quiet": True,
                "retries": 1,
                "flatten": False,
            },
        )
    ]
    assert ended["state"] == "done"
    assert {name: (len(out), out[-3:]) for name, out in ended["output"].items()} == {
        "node1": (20_000, "end"),
        "node2": (20_000, "end"),
    }


class FakeProvisioner(BaseManagement):
    """Provisions nothing: records the calls and marks the nodes."""

    async def provision(self, resources, **kwargs):
        CALLS.append(("provision", resources, kwargs))
        for name in resources or self.deployment_model.nodes:
            self.deployment_model.nodes[name].is_provisioned = True

    async def reserve(self, resources, **kwargs):
        CALLS.append(("reserve", resources, kwargs))

    async def unprovision(self, resources, **kwargs):
        CALLS.append(("unprovision", resources, kwargs))


async def test_provision_and_unprovision_run_as_actions_on_known_machines(tools, monkeypatch):
    monkeypatch.setattr(mcp_tools, "ProvisioningManagement", FakeProvisioner)
    async with Client(build_server(tools)) as client:
        listed = {tool.name: tool for tool in (await client.list_tools()).tools}
        unknown = await client.call_tool("ifran_provision", {"operation": "provision", "resources": ["node9"]})
        everything = await client.call_tool("ifran_unprovision", {"resources": []})
        handle = (await client.call_tool("ifran_provision", {"operation": "reserve"})).structured_content["action"]
        await until_ended(client, handle)
        handle = (await client.call_tool("ifran_unprovision", {"resources": ["node2"]})).structured_content["action"]
        await until_ended(client, handle)
        status = (await client.call_tool("ifran_get_status", {})).structured_content
    assert listed["ifran_unprovision"].annotations.destructive_hint is True
    assert listed["ifran_provision"].annotations.destructive_hint is False
    assert unknown.is_error
    assert "Unknown provisionable resources: ['node9']" in unknown.content[0].text
    assert everything.is_error  # unprovision names its machines
    assert CALLS == [("reserve", None, {"quiet": True, "retries": 1}), ("unprovision", ["node2"], {"quiet": True})]
    assert {node["name"]: node["provisioner"] for node in status["nodes"]}["node1"] == "bi"


class Probes(BaseModel):
    nodes: list[str]


class Monitoring:
    """Another library's server, built with IFRAN's toolkit: it reads IFRAN's file and runs its own actions."""

    def __init__(self, ifran_file, record_file):
        self.ifran_file = ifran_file
        self.actions = ActionRunner("monitoring", record_file)

    def read_probes(self) -> Probes:
        """What the probes see, from IFRAN's deployment model file."""
        return Probes(nodes=sorted(DeploymentModel.from_yaml_file(str(self.ifran_file)).nodes))

    async def restart_probes(self) -> Action:
        """Restart the probes, as an action of this server."""

        async def work():
            CALLS.append("restart_probes")

        return self.actions.start("restart_probes", {}, work)

    def profile(self) -> dict:
        """The monitoring profile."""
        return {"metrics": ["rtt"]}


def monitoring_server(monitoring, **options):
    return serving.make_server(
        "ifran",  # an installed package, for the version and the tools' prefix; NADOR passes "nador"
        tools=[
            serving.Tool(monitoring.read_probes, "Probes", serving.READS),
            serving.Tool(monitoring.restart_probes, "Restart probes", serving.CHANGES),
        ],
        resources=[serving.Resource("monitoring://profile", monitoring.profile)],
        instructions="Monitoring only reads the network: IFRAN's server acts on it.",
        **options,
    )


async def test_another_server_built_with_the_toolkit_runs_alone_with_its_own_actions(tools, tmp_path):
    monitoring = Monitoring(tools.deployment_model_file, tmp_path / "monitoring_actions.jsonl")
    async with Client(monitoring_server(monitoring)) as client:
        names = [tool.name for tool in (await client.list_tools()).tools]
        resources = [str(resource.uri) for resource in (await client.list_resources()).resources]
        instructions = client.instructions
        probes = (await client.call_tool("ifran_read_probes", {})).structured_content
        handle = (await client.call_tool("ifran_restart_probes", {})).structured_content["action"]
        for _ in range(100):
            if monitoring.actions.get(handle).state != "running":
                break
            await asyncio.sleep(0.01)
    assert names == ["ifran_read_probes", "ifran_restart_probes"]  # none of IFRAN's tools
    assert resources == ["monitoring://profile"]
    assert instructions.startswith("Monitoring only reads")
    assert probes == {"nodes": ["node1", "node2", "node3", "node4"]}
    assert monitoring.actions.get(handle).state == "done"
    assert CALLS == ["restart_probes"]
    assert len(monitoring.actions.record_file.read_text().splitlines()) == 2
    assert not tools.actions.record_file.exists()  # IFRAN's record is untouched


async def test_both_servers_run_at_once_and_the_second_reads_what_ifran_saved(tools, tmp_path):
    GATE.set()
    monitoring = Monitoring(tools.deployment_model_file, tmp_path / "monitoring_actions.jsonl")
    async with Client(build_server(tools)) as ifran, Client(monitoring_server(monitoring)) as nador:
        handle = (await ifran.call_tool("ifran_deploy", {"layer": "core"})).structured_content["action"]
        await until_ended(ifran, handle)
        probes = await nador.call_tool("ifran_read_probes", {})
    assert not probes.is_error
    assert "is_installed: true" in tools.deployment_model_file.read_text()


async def test_read_only_leaves_out_the_tools_that_are_not_marked_read_only(tools, tmp_path):
    monitoring = Monitoring(tools.deployment_model_file, tmp_path / "actions.jsonl")
    async with Client(monitoring_server(monitoring, read_only=True)) as client:
        names = [tool.name for tool in (await client.list_tools()).tools]
    assert names == ["ifran_read_probes"]


async def test_two_tools_with_one_name_are_refused(tools):
    twice = [serving.Tool(tools.get_status, "Status", serving.READS)] * 2
    with pytest.raises(ValueError, match="Two tools are named 'ifran_get_status'"):
        serving.make_server("ifran", tools=twice)


async def test_a_notebook_serves_over_http_on_this_machine_only(tools):
    with pytest.raises(ValueError, match="loopback address only"):
        await serving.serve(build_server(tools), host="0.0.0.0")  # noqa: S104 - what is refused
    running = await serving.serve(build_server(tools, read_only=True), port=0)
    try:
        assert running.client_command().startswith("claude mcp add --transport http ifran http://127.0.0.1:")
        assert tools.actions.summary_lines() == "No action yet"
        async with Client(running.url) as client:
            names = [tool.name for tool in (await client.list_tools()).tools]
            status = (await client.call_tool("ifran_get_status", {})).structured_content
        assert "ifran_deploy" not in names
        assert status["master_node"] == "node1"
    finally:
        await running.stop()
    assert not running.running


async def test_configure_sets_validated_fields_of_components_that_are_not_installed(tools):
    tools.deployment_model.ran.components["gnb"].is_installed = False
    async with Client(build_server(tools)) as client:
        started = await client.call_tool(
            "ifran_configure", {"layer": "ran", "components": {"gnb": {"extra_env_vars": {"CSI_LOGGING_ENABLED": "1"}}}}
        )
        ended = await until_ended(client, started.structured_content["action"])
        unknown = await client.call_tool("ifran_configure", {"layer": "ran", "components": {"cu": {"image": {}}}})
        field = await client.call_tool("ifran_configure", {"layer": "ran", "components": {"gnb": {"no_such_field": 1}}})
        files = await client.call_tool(
            "ifran_configure", {"layer": "ran", "components": {"gnb": {"custom_chart_path": "/no/such/chart"}}}
        )
        tools.deployment_model.ran.components["gnb"].is_installed = True
        installed = await client.call_tool("ifran_configure", {"layer": "ran", "components": {"gnb": {"start": True}}})
    assert ended["state"] == "done"
    assert tools.deployment_model.ran.components["gnb"].extra_env_vars == {"CSI_LOGGING_ENABLED": "1"}
    assert "CSI_LOGGING_ENABLED" in tools.deployment_model_file.read_text()
    assert unknown.is_error
    assert "Unknown ran components: ['cu']" in unknown.content[0].text
    assert field.is_error
    assert "no_such_field" in field.content[0].text
    assert files.is_error
    assert "/no/such/chart" in files.content[0].text
    assert installed.is_error
    assert "ifran_remove(layer='ran') first" in installed.content[0].text


async def test_a_short_change_runs_inline_and_is_recorded_like_an_action(tmp_path):
    runner = ActionRunner("nador", tmp_path / "record" / "actions.jsonl")

    async def work():
        return {"before": "off", "after": "running"}

    async def broken():
        raise ValueError("rtt is not deployed")

    done = await runner.run("start_metric", {"metric": "rtt"}, work)
    with pytest.raises(ValueError, match="rtt is not deployed"):
        await runner.run("stop_metric", {"metric": "rtt"}, broken)
    assert done.state == "done"
    assert done.output == {"before": "off", "after": "running"}
    assert [(a.tool, a.state, a.error) for a in runner.page().actions] == [
        ("nador_stop_metric", "failed", "rtt is not deployed"),
        ("nador_start_metric", "done", None),
    ]
    assert len(runner.record_file.read_text().splitlines()) == 4


async def test_a_failed_action_logs_its_traceback(tmp_path, caplog):
    runner = ActionRunner("ifran", tmp_path / "actions.jsonl")

    async def broken():
        raise RuntimeError("helm failed")

    with pytest.raises(RuntimeError):
        await runner.run("deploy", {"layer": "core"}, broken)
    (failure,) = [record for record in caplog.records if record.levelname == "ERROR"]
    assert failure.exc_info is not None
    assert "ifran_deploy" in failure.getMessage()


async def test_actions_are_listed_newest_first_in_pages(tmp_path):
    runner = ActionRunner("nador", tmp_path / "actions.jsonl")

    async def work():
        return None

    for number in range(serving.PAGE + 5):
        await runner.run("start_metric", {"number": number}, work)
    first = runner.page()
    second = runner.page(cursor=first.next_cursor)
    assert [a.arguments["number"] for a in first.actions][:2] == [serving.PAGE + 4, serving.PAGE + 3]
    assert len(first.actions) == serving.PAGE
    assert [a.arguments["number"] for a in second.actions] == [4, 3, 2, 1, 0]
    assert second.next_cursor is None
    assert runner.page(first.actions[0].action).actions == [first.actions[0]]


class FakeRIC(BaseManagement):
    async def deploy(self, **kwargs):
        CALLS.append(("deploy ric", kwargs))
        for component in self.deployment_model.ric.components.values():
            component.is_installed = True


class BrokenRIC(BaseManagement):
    async def deploy(self, **kwargs):
        CALLS.append(("deploy ric", kwargs))
        raise RuntimeError("the RIC chart is missing")


async def test_the_network_is_deployed_layer_after_layer_as_one_action(tools, monkeypatch):
    GATE.set()
    monkeypatch.setitem(mcp_tools.MANAGERS, "ric", FakeRIC)
    tools.deployment_model.ran.components["gnb"].is_installed = False
    async with Client(build_server(tools)) as client:
        started = await client.call_tool("ifran_deploy", {"layer": "network"})
        ended = await until_ended(client, started.structured_content["action"])
        again = await client.call_tool("ifran_deploy", {"layer": "network"})
    assert ended["state"] == "done"
    assert ended["output"] == {"deploy": "core, ric, ran"}  # Kubernetes and the UEs are deployed already
    assert [call[0] for call in CALLS] == ["deploy", "deploy ric", "deploy ran"]
    assert tools.deployment_model.ran.components["gnb"].is_installed
    assert all(component.is_installed for component in tools.deployment_model.core.components.values())
    assert again.is_error
    assert "Every layer is deployed already" in again.content[0].text


async def test_deploying_the_network_stops_at_the_first_layer_that_fails_and_keeps_what_was_deployed(
    tools, monkeypatch
):
    GATE.set()
    monkeypatch.setitem(mcp_tools.MANAGERS, "ric", BrokenRIC)
    tools.deployment_model.ran.components["gnb"].is_installed = False
    async with Client(build_server(tools)) as client:
        started = await client.call_tool("ifran_deploy", {"layer": "network"})
        ended = await until_ended(client, started.structured_content["action"])
    assert ended["state"] == "failed"
    assert ended["error"] == "the RIC chart is missing"
    assert [call[0] for call in CALLS] == ["deploy", "deploy ric"]  # not the RAN
    assert "is_installed: true" in tools.deployment_model_file.read_text()  # the core, saved


def remover(layer):
    """A manager that removes one layer, in the deployment model only."""

    class Remover(BaseManagement):
        async def remove(self, **kwargs):
            CALLS.append(f"remove {layer}")
            if layer == "kubernetes":
                for node in self.deployment_model.nodes.values():
                    node.k8s_status = K8SStatus.CONFIGURED
            else:
                for component in components_of(self.deployment_model, layer):
                    component.is_installed = False

    return Remover


def components_of(model, layer):
    return model.ues.values() if layer == "ues" else getattr(model, layer).components.values()


async def test_the_network_is_removed_in_the_reverse_order(tools, monkeypatch):
    for layer in mcp_tools.LAYERS:
        monkeypatch.setitem(mcp_tools.MANAGERS, layer, remover(layer))
    async with Client(build_server(tools)) as client:
        started = await client.call_tool("ifran_remove", {"layer": "network"})
        ended = await until_ended(client, started.structured_content["action"])
        again = await client.call_tool("ifran_remove", {"layer": "network"})
    assert ended["output"] == {"remove": "ues, ran, kubernetes"}  # the core and the RIC are not installed
    assert CALLS == ["remove ues", "remove ran", "remove kubernetes"]
    assert "Every layer is removed already" in again.content[0].text


def test_the_files_default_to_one_folder_and_options_name_others(monkeypatch, tmp_path):
    opened = []
    monkeypatch.setenv("IFRAN_MCP_FILES", str(tmp_path / "files"))
    monkeypatch.setattr(mcp_server.IfranTools, "from_files", lambda *files: opened.append(files))
    monkeypatch.setattr(mcp_server, "build_server", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_server, "run_server", lambda server, args: None)
    mcp_server.main([])
    mcp_server.main(["--deployment-model", str(tmp_path / "other.yaml")])
    folder = tmp_path / "files"
    assert folder.is_dir()  # made on first start
    assert opened == [
        (folder / "metamodel.yaml", folder / "deployment_model.yaml"),
        (folder / "metamodel.yaml", str(tmp_path / "other.yaml")),
    ]


async def test_logs_keep_only_the_lines_that_contain_a_text(tools):
    async with Client(build_server(tools)) as client:
        found = await client.call_tool("ifran_get_logs", {"layer": "ran", "component": "gnb", "contains": "LINE 49"})
    lines = ["line 49", *(f"line {i}" for i in range(490, 500))]  # case ignored
    assert found.structured_content["containers"] == {"gnb": "\n".join(lines), "tcpdump": ""}


class FakeUEs(BaseManagement):
    async def run_command(self, command, components, flatten, **kwargs):
        CALLS.append(("run_command ues", command, components, flatten))
        return dict.fromkeys(components, "5 packets transmitted, 5 received")


class FakePings(BaseManagement):
    """IFRAN's UE manager when only ``sim_ue`` gets replies: the command fails on the others."""

    async def run_command(self, **kwargs):
        CALLS.append(("ping", kwargs))
        if kwargs["components"] != ["sim_ue"]:
            raise RuntimeError("ping: SO_BINDTODEVICE oaitun_ue1: No such device")
        return {"sim_ue": "5 received"}


async def test_ping_needs_no_allowed_commands_and_reports_each_ue(tools, monkeypatch):
    monkeypatch.setitem(mcp_tools.MANAGERS, "ues", FakePings)
    monkeypatch.setattr(tools, "_command_targets", lambda _target, names: ([], {"ues": names}))
    arguments = {"ues": ["sim_ue", "sim_ue2"], "destination": "11.1.1.1", "interface": "oaitun_ue1"}
    async with Client(build_server(tools)) as client:
        started = await client.call_tool("ifran_ping", arguments)
        ended = await until_ended(client, started.structured_content["action"])
    command = ["ping", "-I", "oaitun_ue1", "-c", "5", "11.1.1.1"]
    options = {"command": command, "flatten": False, "quiet": True, "retries": 1}
    assert [("ping", {"components": [ue], **options}) for ue in ("sim_ue", "sim_ue2")] == CALLS
    assert ended["state"] == "done"
    assert ended["output"]["sim_ue"] == "5 received"
    assert ended["output"]["sim_ue2"] == "failed: ping: SO_BINDTODEVICE oaitun_ue1: No such device"


async def test_ping_takes_options(tools, monkeypatch):
    monkeypatch.setitem(mcp_tools.MANAGERS, "ues", FakePings)
    monkeypatch.setattr(tools, "_command_targets", lambda _target, names: ([], {"ues": names}))
    options = {"interval": 0.2, "size": 1000, "quiet": True}
    arguments = {"ues": ["sim_ue"], "destination": "11.1.1.1", "interface": "tun0", "count": 1000, "options": options}
    async with Client(build_server(tools)) as client:
        started = await client.call_tool("ifran_ping", arguments)
        await until_ended(client, started.structured_content["action"])
    ((_, called),) = CALLS
    assert called["command"] == ["ping", "-I", "tun0", "-c", "1000", "-q", "-i", "0.2", "-s", "1000", "11.1.1.1"]


ADDRESSES = """\
1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever
3: eth0    inet 10.244.1.7/24 brd 10.244.1.255 scope global eth0\\       valid_lft forever preferred_lft forever
"""


async def test_ping_finds_the_interface_of_each_ue_s_session(tools, monkeypatch):
    class FakeSessions(BaseManagement):
        """IFRAN's UE manager when only ``sim_ue`` has a session."""

        async def run_command(self, command, components, **_):
            CALLS.append(command)
            (ue,) = components
            session = "4: tun_srsue    inet 11.1.1.2/24 scope global tun_srsue\n" if ue == "sim_ue" else ""
            return {ue: ADDRESSES + session if command[0] == "ip" else "5 received"}

    monkeypatch.setitem(mcp_tools.MANAGERS, "ues", FakeSessions)
    monkeypatch.setattr(tools, "_command_targets", lambda _target, names: ([], {"ues": names}))
    tools.metamodel.ues["sim_ue2"] = tools.metamodel.ues["sim_ue"].model_copy(deep=True)
    async with Client(build_server(tools)) as client:
        started = await client.call_tool("ifran_ping", {"ues": ["sim_ue", "sim_ue2"], "destination": "11.1.1.1"})
        ended = await until_ended(client, started.structured_content["action"])
    assert ended["output"]["sim_ue"] == "5 received"
    assert ended["output"]["sim_ue2"] == "failed: no 5G session: no interface has an address in 11.1.1.0/24"
    assert [command for command in CALLS if command[0] == "ping"] == [
        ["ping", "-I", "tun_srsue", "-c", "5", "11.1.1.1"]
    ]


@pytest.mark.parametrize(
    "wrong",
    [
        {"ues": ["ue9"]},
        {"destination": "-f"},
        {"destination": "11.1.1.1 -f"},
        {"destination": "11.1.1.1;reboot"},
        {"interface": "-f"},
        {"interface": "tun0 -f"},
        {"count": 1001},
        {"count": 301},
        {"count": 100, "options": {"interval": 10}},
        {"options": {"interval": "0.2 -f"}},
        {"options": {"flood": True}},
    ],
)
async def test_ping_refuses_unknown_ues_and_anything_but_a_ping(tools, wrong):
    arguments = {"ues": ["sim_ue"], "destination": "11.1.1.1", "interface": "oaitun_ue1"} | wrong
    async with Client(build_server(tools)) as client:
        refused = await client.call_tool("ifran_ping", arguments)
    assert refused.is_error
    assert CALLS == []


async def test_run_command_runs_in_the_pods_of_installed_components_and_ues(tools, monkeypatch):
    monkeypatch.setitem(mcp_tools.MANAGERS, "ues", FakeUEs)
    ping = ["ping", "-c", "5", "-I", "oaitun_ue1", "11.1.1.1"]
    async with Client(build_server(tools, allow_commands=True)) as client:
        unknown = await client.call_tool(
            "ifran_run_command", {"target": "components", "names": ["gnb9"], "command": ["ls"]}
        )
        not_installed = await client.call_tool(
            "ifran_run_command", {"target": "components", "names": ["amf"], "command": ["ls"]}
        )
        started = await client.call_tool(
            "ifran_run_command", {"target": "components", "names": ["gnb"], "command": ping}
        )
        in_gnb = await until_ended(client, started.structured_content["action"])
        started = await client.call_tool("ifran_run_command", {"target": "ues", "names": ["sim_ue"], "command": ping})
        in_ue = await until_ended(client, started.structured_content["action"])
    assert "Unknown components: ['gnb9']" in unknown.content[0].text
    assert "Not installed: ['amf']" in not_installed.content[0].text  # the fixture's core is not installed
    calls = [("run_command ran", ping, ["gnb"], False), ("run_command ues", ping, ["sim_ue"], False)]
    assert calls == CALLS
    assert in_gnb["output"] == {"gnb": "PING 11.1.1.1: 0% packet loss"}
    assert in_ue["output"] == {"sim_ue": "5 packets transmitted, 5 received"}  # a containerized UE: in its pod
