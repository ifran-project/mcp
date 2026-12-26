"""Tests of what an action finds out: why each machine failed, whether the pods stay up, what a restart interrupted."""

import json
from pathlib import Path

import pytest
from ifran.deployment import BaseManagement, ProvisioningManagement
from ifran.models.deployment import DeploymentModel
from ifran.utils import provisioning
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError

from ifran_mcp import IfranTools, build_server, pods
from ifran_mcp import tools as mcp_tools
from ifran_mcp.actions import ActionRunner

HERE = Path(__file__).parent
provision_machines, failing_pods = mcp_tools.provision_machines, mcp_tools.failing_pods  # conftest replaces them


async def test_provisioning_says_why_each_machine_failed_and_keeps_the_others(monkeypatch):
    async def role(*, role, inputs, **options):
        name = inputs.get("resource_name")
        if name in ("node1", "node2"):
            raise RuntimeError(f"\x1b[31mno calendar event for {name}\x1b[0m")
        return {"ssh_info": {"hostname": "192.0.2.1"}}

    monkeypatch.setattr(provisioning, "run_ansible_role", role)
    model = DeploymentModel.model_validate({"nodes": {f"node{i}": {"provisioner": "bi"} for i in (1, 2, 3)}})
    base = BaseManagement(metamodel=IfranTools.from_files(*files()).metamodel, deployment_model=model)
    manager = ProvisioningManagement(preceding=base)
    with pytest.raises(ToolError) as failure:
        await provision_machines(manager)
    assert str(failure.value) == (
        "NODE 'node1' provisioning failed.\nno calendar event for node1\n\n"
        "NODE 'node2' provisioning failed.\nno calendar event for node2"
    )
    assert manager.deployment_model.nodes["node3"].is_provisioned


def files():
    """The test network's two files."""
    return HERE / "metamodel.yaml", HERE / "deployment_model.yaml"


@pytest.fixture
def kubectl(monkeypatch):
    """What kubectl prints, one text per call; the commands are kept."""
    printed, commands = [], []

    class FakeNodes(BaseManagement):
        async def run_node_command(self, command, nodes, **options):
            commands.append((command, nodes))
            return printed.pop(0)

    monkeypatch.setattr(pods, "ProvisioningManagement", FakeNodes)
    monkeypatch.setattr(pods, "SETTLE_SECONDS", 0)
    return printed, commands


async def test_pods_that_restart_or_are_not_ready_are_found_and_the_others_are_not(kubectl):
    printed, commands = kubectl
    printed += [
        "gnb-1 true 0 <none> <none>\ncu-1 true,true 1,2 <none> Error\ndu-1 true 0 <none> <none>",
        "gnb-1 true 1 <none> Error\ncu-1 true,true 1,2 <none> Error\ndu-1 false 3 CrashLoopBackOff Error",
    ]
    base = IfranTools.from_files(*files())._build_manager(BaseManagement)
    assert await failing_pods(base, base.deployment_model.ran.components) == [
        "gnb-1 (ready, 1 restarts, Error)",
        "du-1 (not ready, 3 restarts, CrashLoopBackOff, Error)",
    ]
    command, nodes = commands[0]
    assert "app.kubernetes.io/name in (oai-gnb)" in command
    assert nodes == [base.deployment_model.params.k8s.master_node]


async def test_a_layer_whose_pods_do_not_stay_up_is_a_failed_action(tmp_path, monkeypatch):
    class FakeRAN(BaseManagement):
        async def deploy(self, **kwargs):
            for component in self.deployment_model.ran.components.values():
                component.is_installed = True

    async def failing(base, components):
        return ["oai-gnb-1 (not ready, 4 restarts, CrashLoopBackOff)"]

    monkeypatch.setitem(mcp_tools.MANAGERS, "ran", FakeRAN)
    monkeypatch.setattr(mcp_tools, "failing_pods", failing)
    for file in files():
        (tmp_path / file.name).write_text(file.read_text())
    tools = IfranTools.from_files(tmp_path / "metamodel.yaml", tmp_path / "deployment_model.yaml")
    async with Client(build_server(tools)) as client:
        handle = (await client.call_tool("ifran_deploy", {"layer": "ran"})).structured_content["action"]
        ended = await client.call_tool("ifran_get_actions", {"action": handle, "wait_seconds": 5})
    (action,) = ended.structured_content["actions"]
    assert action["state"] == "failed"
    assert "oai-gnb-1 (not ready, 4 restarts, CrashLoopBackOff)" in action["error"]
    assert tools.deployment_model.ran.components["gnb"].is_installed  # its Helm release is there: it can be removed


async def test_the_actions_of_before_a_restart_are_still_known(tmp_path):
    file = tmp_path / "actions.jsonl"

    async def work():
        return {"deploy": "core"}

    before = ActionRunner("ifran", file)
    done = await before.run("deploy", {"layer": "core"}, work)
    running = done.model_copy(update={"action": "action-2", "state": "running", "seconds": None, "output": None})
    with file.open("a") as f:
        f.write(json.dumps(running.model_dump(mode="json")) + '\n{"action": "cut sh')
    after = ActionRunner("ifran", file)
    assert after.get(done.action) == done
    interrupted = after.get("action-2")
    assert (interrupted.state, interrupted.error) == ("failed", "The server stopped during the action")
    assert after.running() is None
