"""Tests of an O-RAN 7.2 RU: the example network, the preparation of its machine and RU, and the chart."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from ifran.deployment import MiscellaneousManagement, UEManagement
from ifran.models.k8s import K8SStatus
from ifran.models.provisioning import SSHInfo, UEConnectionStatus
from mcp.client import Client

from ifran_mcp import IfranTools, build_server, fronthaul
from ifran_mcp import tools as mcp_tools


@pytest.fixture(autouse=True)
def login(monkeypatch):
    """The environment of ifran-mcp."""
    monkeypatch.setenv("R2LAB_EMAIL", "me@example.org")
    monkeypatch.setenv("R2LAB_PASSWORD", "hunter2")


@pytest.fixture
def playbooks(monkeypatch):
    """The plays run, with the miscellaneous data they read."""
    runs = []

    async def run_playbook(self, playbook, **options):
        jumphost = self.deployment_model.rus["benetel2"].ssh_info.jumphost
        data = json.loads(json.dumps(self.deployment_model.miscellaneous))
        runs.append((playbook, data, jumphost.hostname if jumphost else None))

    monkeypatch.setattr(MiscellaneousManagement, "run_playbook", run_playbook)
    return runs


async def example(client):
    """The network served as an example, as two YAML texts."""
    text = (await client.read_resource("ifran://examples/benetel")).contents[0].text
    return text.split("---\n")


def example_files():
    """The example's two files."""
    return [(fronthaul.FILES / f"{name}.yaml").read_text() for name in ("metamodel", "deployment_model")]


async def check(metamodel, deployment_model, tmp_path):
    """What ifran_check_network answers."""
    async with Client(build_server(IfranTools(None, None, tmp_path / "deployment_model.yaml"))) as client:
        arguments = {"metamodel": metamodel, "deployment_model": deployment_model}
        return (await client.call_tool("ifran_check_network", arguments)).structured_content


async def ended(client, tool, **arguments):
    """The action a tool started, once it ended."""
    started = await client.call_tool(tool, arguments)
    assert not started.is_error, started.content[0].text
    handle = started.structured_content["action"]
    actions = await client.call_tool("ifran_get_actions", {"action": handle, "wait_seconds": 5})
    return actions.structured_content["actions"][0]


async def test_the_example_is_prepared_before_its_ran_is_deployed(tmp_path, playbooks):
    tools = IfranTools(None, None, tmp_path / "deployment_model.yaml")
    async with Client(build_server(tools)) as client:
        metamodel, deployment_model = await example(client)
        result = await check(metamodel, deployment_model, tmp_path)
        assert result["ok"], result["problems"]
        assert [warning.split(":")[0] for warning in result["warnings"]] == ["du", "COTS UEs qhat01"]
        await client.call_tool("ifran_new_network", {"metamodel": metamodel, "deployment_model": deployment_model})
        for layer in ("ran", "network"):
            refused = await client.call_tool("ifran_deploy", {"layer": layer})
            assert "O-RAN 7.2 RUs not prepared with the network's settings: benetel2" in refused.content[0].text
        early = await ended(client, "ifran_prepare_fronthaul", ru="benetel2")
        assert "sopnode-f4 is not in the Kubernetes cluster" in early["error"]

        model = tools.deployment_model
        machine, ru = model.nodes["sopnode-f4"], model.rus["benetel2"]
        machine.k8s_status, machine.ssh_info = K8SStatus.IN_CLUSTER, SSHInfo(hostname="172.28.2.95")
        ru.is_provisioned, ru.ips = True, ["192.168.233.102"]
        done = await ended(client, "ifran_prepare_fronthaul", ru="benetel2")
    assert done["state"] == "done", done["error"]
    (host_play, data, _), (ru_play, _, jumphost) = playbooks
    assert host_play == [{"hosts": "sopnode-f4", "roles": [role]} for role in ("fhi72", "netplan")]
    assert ru_play[0]["roles"] == ["benetel/configure", "benetel/reboot", "benetel/wait"]
    assert jumphost == "172.28.2.95"
    # The values that IFRAN's example ran with, in its output_deployment_model.yaml.
    assert data["ru_config"]["benetel2"] == {
        "mimo_mode": "1_2_3_4_4x4",
        "downlink_scaling": "0",
        "prach_format": "short",
        "compression": "static_compressed",
        "c_plane_du_mac": "00:11:22:33:44:67",
        "u_plane_du_mac": "00:11:22:33:44:66",
        "u_plane_du_vlan_uplink": "322",
        "u_plane_du_vlan_downlink": "322",
        "c_plane_du_vlan": "322",
        "bandwidth_hz": "100000000",
        "centre_frequency_hz": "3748800000",
        "tx_power_dbm": "24.000000",
        "tdd_pattern_1": "DDDSU",
        "tdd_pattern_2": "DDDSU",
        "special_slots_symbols": "DDDDDDGGGGUUUU",
    }
    assert data["fhi72_params"]["sopnode-f4"]["reserved_cpus"] == "0-5"
    saved = tools.deployment_model
    assert saved.rus["benetel2"].ips == []
    assert fronthaul.not_prepared(tools.metamodel, saved) == []
    fronthaul.forget_preparation(saved, ["sopnode-f4"])
    assert fronthaul.not_prepared(tools.metamodel, saved) == ["benetel2"]


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ("cpu_manager_policy: static", "cpu_manager_policy: none", "cpu_manager_policy: static"),
        ("hugepagesz=1G ", "", "1 GiB hugepages"),
        ("limits: {nf: {cpu: 14", "limits: {nf: {cpu: 15", "the same requests and limits"),
        ("  fronthaul:", "  other:", "miscellaneous.fronthaul.benetel2 is missing"),
        ("      vlan: 802\n", "", "miscellaneous.fronthaul.benetel2: vlan: Field required"),
    ],
)
async def test_the_check_refuses_a_machine_that_cannot_drive_the_ru(tmp_path, old, new, problem):
    metamodel, deployment_model = [
        (fronthaul.FILES / f"{name}.yaml").read_text() for name in ("metamodel", "deployment_model")
    ]
    assert old in deployment_model
    if old.startswith("cpu_manager"):
        deployment_model = deployment_model.replace(
            '        cpu_manager_policy_options: {full-pcpus-only: "true"}\n', ""
        )
    result = await check(metamodel, deployment_model.replace(old, new), tmp_path)
    assert any(problem in found for found in result["problems"]), result["problems"]


async def test_a_ru_refuses_a_tdd_pattern_or_antennas_it_cannot_run(tmp_path):
    metamodel, deployment_model = [
        (fronthaul.FILES / f"{name}.yaml").read_text() for name in ("metamodel", "deployment_model")
    ]
    ports = await check(metamodel.replace("RxPorts: 4", "RxPorts: 1"), deployment_model, tmp_path)
    long = metamodel.replace("Milliseconds: 2.5", "Milliseconds: 5").replace("DownlinkSlots: 3", "DownlinkSlots: 8")
    slots = await check(long, deployment_model, tmp_path)
    assert any("4T4R or 4T2R, not 4T1R" in problem for problem in ports["problems"])
    assert any("at most 5 slots" in problem for problem in slots["problems"])


async def test_a_ru_is_prepared_again_after_its_radio_settings_change(tmp_path, playbooks, monkeypatch):
    tools = IfranTools(None, None, tmp_path / "deployment_model.yaml")

    async def not_prepared():
        """The RUs to prepare, for a server that starts now, from the saved files."""
        restarted = IfranTools.from_files(tools.metamodel_file, tools.deployment_model_file)
        return fronthaul.not_prepared(restarted.metamodel, restarted.deployment_model)

    async with Client(build_server(tools)) as client:
        metamodel, deployment_model = await example(client)
        await client.call_tool("ifran_new_network", {"metamodel": metamodel, "deployment_model": deployment_model})
        tools.deployment_model.nodes["sopnode-f4"].k8s_status = K8SStatus.IN_CLUSTER
        tools.deployment_model.rus["benetel2"].is_provisioned = True
        assert (await ended(client, "ifran_prepare_fronthaul", ru="benetel2"))["state"] == "done"
        assert await not_prepared() == []
        same_radio = metamodel.replace("prachConfigurationIndex: 152", "prachConfigurationIndex: 151")
        await ended(client, "ifran_update_network", metamodel=same_radio)
        assert await not_prepared() == []  # the RU's configuration does not hold it
        fewer_antennas = metamodel.replace("numberOfRxPorts: 4", "numberOfRxPorts: 2")
        await ended(client, "ifran_update_network", metamodel=fewer_antennas)
        assert await not_prepared() == ["benetel2"]
        refused = await client.call_tool("ifran_deploy", {"layer": "ran"})
        assert "not prepared with the network's settings: benetel2" in refused.content[0].text

        async def broken(self, playbook, **options):
            raise RuntimeError("unreachable")

        with monkeypatch.context() as patch:
            patch.setattr(MiscellaneousManagement, "run_playbook", broken)
            assert (await ended(client, "ifran_prepare_fronthaul", ru="benetel2"))["state"] == "failed"
        assert await not_prepared() == ["benetel2"]  # a preparation that fails does not count
        assert (await ended(client, "ifran_prepare_fronthaul", ru="benetel2"))["state"] == "done"
        assert await not_prepared() == []


async def test_the_status_leads_through_every_step_up_to_the_phones(tmp_path, playbooks):
    tools = IfranTools(None, None, tmp_path / "deployment_model.yaml")

    async with Client(build_server(tools)) as client:

        async def next_step():
            return (await client.call_tool("ifran_get_status", {})).structured_content["next"]

        metamodel, deployment_model = await example(client)
        await client.call_tool("ifran_new_network", {"metamodel": metamodel, "deployment_model": deployment_model})
        model = tools.deployment_model
        steps = [await next_step()]
        for machine in (*model.nodes.values(), *model.rus.values(), *model.ues.values()):
            machine.is_provisioned = True
        steps.append(await next_step())
        for node in model.nodes.values():
            node.k8s_status = K8SStatus.IN_CLUSTER
        steps.append(await next_step())
        for component in model.core.components.values():
            component.is_installed = True
        steps.append(await next_step())
        await ended(client, "ifran_prepare_fronthaul", ru="benetel2")
        model = tools.deployment_model
        steps.append(await next_step())
        for component in model.ran.components.values():
            component.is_installed = True
        steps.append(await next_step())
        for phone in model.ues.values():
            phone.connection_status = UEConnectionStatus.CONNECTED
        assert await next_step() is None
    calls = ["ifran_provision", "ifran_deploy(layer='kubernetes')", "ifran_deploy(layer='core')"]
    calls += ["ifran_prepare_fronthaul", "ifran_deploy(layer='ran')", "ifran_manage_ues(operation='configure')"]
    for step, called in zip(steps, calls, strict=True):
        assert called in step
    assert steps[-1].startswith("NADOR's monitoring first")


async def test_phones_are_configured_again_after_a_change_and_never_connected_before(tmp_path, monkeypatch):
    forced = []

    async def configure(self, *, ues, quiet, force=False):
        forced.append(force)
        for phone in self.deployment_model.ues.values():
            phone.connection_status = UEConnectionStatus.CONFIGURED

    monkeypatch.setattr(UEManagement, "configure", configure)
    tools = IfranTools(None, None, tmp_path / "deployment_model.yaml")
    async with Client(build_server(tools)) as client:
        metamodel, deployment_model = await example(client)
        await client.call_tool("ifran_new_network", {"metamodel": metamodel, "deployment_model": deployment_model})
        early = await client.call_tool("ifran_manage_ues", {"operation": "configure"})
        assert "Not provisioned: qhat01" in early.content[0].text
        tools.deployment_model.ues["qhat01"].is_provisioned = True
        early = await client.call_tool("ifran_manage_ues", {"operation": "connect"})
        assert "Not configured: qhat01" in early.content[0].text
        assert (await ended(client, "ifran_manage_ues", operation="configure"))["output"] == {"qhat01": "configured"}
        changed = await ended(client, "ifran_update_network", metamodel=metamodel.replace("000006", "000007"))
    assert changed["state"] == "done", changed["error"]
    assert "configure, then connect, qhat01" in changed["output"]["next"]
    assert tools.deployment_model.ues["qhat01"].connection_status is UEConnectionStatus.NOT_CONFIGURED
    assert forced == [True]


async def test_r2lab_is_booked_from_now_and_never_while_it_is_in_use(tmp_path, monkeypatch):
    booked = []

    async def reserve(self, **options):
        params = self.deployment_model.provisioners["r2lab"].params
        booked.append((params.attempt_reservation, params.start_time > datetime.now(UTC) - timedelta(minutes=1)))

    monkeypatch.setattr(mcp_tools.ProvisioningManagement, "reserve", reserve)
    tools = IfranTools(None, None, tmp_path / "deployment_model.yaml")
    async with Client(build_server(tools)) as client:
        metamodel, deployment_model = await example(client)
        await client.call_tool("ifran_new_network", {"metamodel": metamodel, "deployment_model": deployment_model})
        params = tools.deployment_model.provisioners["r2lab"].params
        params.start_time, params.attempt_reservation = datetime(2026, 1, 1, tzinfo=UTC), False
        done = await ended(client, "ifran_provision", operation="reserve", resources=["benetel2"])
        assert done["state"] == "done", done["error"]
        tools.deployment_model.ues["qhat01"].is_provisioned = True
        refused = await client.call_tool("ifran_provision", {"operation": "reserve", "resources": ["benetel2"]})
    assert "would cut qhat01" in refused.content[0].text
    assert booked == [(True, True)]
