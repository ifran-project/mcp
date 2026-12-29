"""Tests of a network written by an agent: checked before it exists, then made the server's and brought up."""

import asyncio
import json
import shutil
from pathlib import Path

import pytest
import yaml
from ifran.deployment import BaseManagement
from ifran.models.k8s import K8SStatus
from mcp.client import Client

from ifran_mcp import IfranTools, build_server, fronthaul
from ifran_mcp import tools as mcp_tools

HERE = Path(__file__).parent
CALLS = []

# An OAI network split in CU-CP, CU-UP and two DUs, one UE on each, on three VMs.
METAMODEL = """
ric: {components: {}}
ran:
  components:
    cucp: {type: cu_cp}
    cuup: {type: cu_up, config: {cu_cp: cucp}}
    du1: {type: du, config: {gnbDuId: 1, nrCellId: 1, physicalCellId: 1, cu_cp: cucp, cu_up: cuup}}
    du2: {type: du, config: {gnbDuId: 2, nrCellId: 2, physicalCellId: 2, cu_cp: cucp, cu_up: cuup}}
ues:
  ue1: {config: {supi: '001010000000101', gnbs: [du1]}}
  ue2: {config: {supi: '001010000000102', gnbs: [du2]}}
"""
DEPLOYMENT_MODEL = """
nodes:
  vm-core: {roles: [core]}
  vm-ran: {roles: [ran]}
  vm-ues: {roles: [ue]}
ues:
  ue1: {type: containerized}
  ue2: {type: containerized}
"""

# OCUDU over ZMQ, as in IFRAN's example: a CU-CP, a CU-UP and a DU, with separate simulated RUs for the DU and the UE.
ZMQ_METAMODEL = """
ric: {components: {}}
rus:
  sim_ru_du: {txGainDB: 0, rxGainDB: 0}
  sim_ru_ue: {txGainDB: 50, rxGainDB: 40}
ran:
  components:
    cucp: {type: cu_cp}
    cuup: {type: cu_up, config: {cu_cp: cucp}}
    du:
      type: du
      config:
        ru: sim_ru_du
        cu_cp: cucp
        cu_up: cuup
        radioConfiguration: {nrBand: 3, downlinkArfcn: 368500, channelBandwidthMhz: 10, subcarrierSpacingKhz: 15}
ues:
  ue1: {config: {supi: '001010000000101', nrBands: [3], ru: sim_ru_ue, gnbs: [du]}}
  ue2: {config: {supi: '001010000000102', nrBands: [3], ru: sim_ru_ue, gnbs: [du]}}
"""
ZMQ_DEPLOYMENT_MODEL = """
nodes:
  vm-core: {roles: [core]}
  vm-ran: {roles: [ran]}
  vm-ues: {roles: [ue]}
ran: {implementation: ocudu}
ues:
  ue1: {type: containerized, implementation: srsue}
  ue2: {type: containerized, implementation: srsue}
"""


class FakeProvisioner(BaseManagement):
    async def provision(self, **kwargs):
        CALLS.append("provision")
        for node in self.deployment_model.nodes.values():
            node.is_provisioned = True


def fake_layer(layer):
    class Fake(BaseManagement):
        async def deploy(self, **kwargs):
            CALLS.append(layer)

    return Fake


@pytest.fixture
def empty(tmp_path, monkeypatch):
    """A server started with no network: neither file exists yet."""
    monkeypatch.setattr(mcp_tools, "ProvisioningManagement", FakeProvisioner)
    for layer in mcp_tools.LAYERS:
        monkeypatch.setitem(mcp_tools.MANAGERS, layer, fake_layer(layer))
    CALLS.clear()
    return IfranTools.from_files(tmp_path / "metamodel.yaml", tmp_path / "deployment_model.yaml")


@pytest.fixture
def deployed(tmp_path):
    """A server on a network that is up: its nodes are provisioned and in the cluster."""
    for name in ("metamodel.yaml", "deployment_model.yaml"):
        shutil.copy(HERE / name, tmp_path / name)
    return IfranTools.from_files(tmp_path / "metamodel.yaml", tmp_path / "deployment_model.yaml")


async def check(client, metamodel=METAMODEL, deployment_model=DEPLOYMENT_MODEL):
    result = await client.call_tool(
        "ifran_check_network", {"metamodel": metamodel, "deployment_model": deployment_model}
    )
    assert not result.is_error, result.content[0].text
    return result.structured_content


def changed(text, old, new):
    assert old in text
    return text.replace(old, new)


async def test_a_network_ifran_can_deploy_is_ok_with_its_summary(empty):
    async with Client(build_server(empty)) as client:
        result = await check(client)
    assert result["ok"], result["problems"]
    assert result["problems"] == []
    assert result["warnings"] == []
    nodes = {node["name"]: node for node in result["summary"]["nodes"]}
    assert nodes["vm-core"]["can_run"] == ["every core component (10)"]
    assert nodes["vm-ran"]["can_run"] == ["every ran component (4)"]
    assert nodes["vm-ues"]["can_run"] == ["ue1", "ue2"]
    assert nodes["vm-ran"]["flavor"] == "large"  # BI's default
    components = {c["name"]: c for c in result["summary"]["components"]}
    assert components["du1"]["connects_to"] == ["cucp", "cuup", "sim_ru"]
    assert components["du1"]["implementation"] == "oai"
    assert components["ue2"]["connects_to"] == ["du2", "sim_ru"]
    assert components["du1"]["radio"] == (  # every default shown: what the cell will be
        "n78, 40 MHz, 30 kHz spacing, TDD 5 ms: DDDDDDDSUU (7 DL slots, special 6 DL + 4 UL symbols, 2 UL slots)"
    )
    assert components["cucp"]["radio"] is None


async def test_parsing_problems_name_their_path_in_the_file(empty):
    async with Client(build_server(empty)) as client:
        result = await check(client, deployment_model=changed(DEPLOYMENT_MODEL, "roles: [core]", "rols: [core]"))
        invalid = await check(client, metamodel="ran: [")
    assert not result["ok"]
    assert result["summary"] is None
    assert "deployment_model: nodes.vm-core.rols: Extra inputs are not permitted" in result["problems"]
    assert invalid["problems"][0].startswith("metamodel: not valid YAML")


async def test_a_wrong_reference_in_the_ran_is_found_before_anything_is_deployed(empty):
    async with Client(build_server(empty)) as client:
        result = await check(client, metamodel=changed(METAMODEL, "cu_up: cuup}}\n    du2", "cu_up: cuupx}}\n    du2"))
    assert not result["ok"]
    assert result["problems"] == ["ran: RAN component 'du1' references undefined 'cu_up' 'cuupx'."]
    assert result["warnings"] == ["ues not checked yet: fix ran first"]


async def test_identities_roles_and_provisioners_are_checked(empty):
    metamodel = changed(
        METAMODEL, "gnbDuId: 2, nrCellId: 2, physicalCellId: 2", "gnbDuId: 1, nrCellId: 2, physicalCellId: 1"
    )
    deployment_model = changed(DEPLOYMENT_MODEL, "vm-ues: {roles: [ue]}", "vm-ues: {roles: [ric], provisioner: slices}")
    async with Client(build_server(empty)) as client:
        result = await check(client, metamodel, deployment_model)
    assert not result["ok"]
    assert "DUs of cucp must differ in gnbDuId: du1, du2 share 1" in result["problems"]
    assert "ue1 (ues containerized): no node has the roles ['ue']; give them to a node" in result["problems"]
    assert any(
        p.startswith("vm-ues: NODE 'vm-ues' references undefined provisioner 'slices'") for p in result["problems"]
    )
    assert "cells must differ in physicalCellId: du1, du2 share 1" in result["warnings"]
    assert any(w.startswith("vm-ues runs nothing with the roles ['ric']") for w in result["warnings"])


async def test_gnbs_with_the_same_id_are_a_warning(empty):
    metamodel = changed(METAMODEL, "    cucp: {type: cu_cp}\n", "    cucp: {type: cu_cp}\n    gnb: {type: gnb}\n")
    async with Client(build_server(empty)) as client:
        result = await check(client, metamodel)
    assert result["ok"], result["problems"]
    assert "gNBs, CUs and CU-CPs must differ in gnbId: cucp, gnb share 1" in result["warnings"]


async def test_ocudu_over_zmq_takes_one_ue_per_du_and_bigger_vms(empty):
    async with Client(build_server(empty)) as client:
        two = await check(client, ZMQ_METAMODEL, ZMQ_DEPLOYMENT_MODEL)
        one_ue = ZMQ_METAMODEL.split("  ue2:", maxsplit=1)[0]
        xlarge = "params: {provisioning: {flavor: xlarge}}\n" + ZMQ_DEPLOYMENT_MODEL.replace(
            "  ue2: {type: containerized, implementation: srsue}\n", ""
        )
        one = await check(client, one_ue, xlarge)
    assert any(p.startswith("du is an OCUDU du over ZMQ with 2 UEs (ue1, ue2)") for p in two["problems"])
    assert any("it may run on vm-ran (large)" in w for w in two["warnings"])
    assert one["ok"], one["problems"]
    assert one["warnings"] == []


async def test_with_no_network_yet_the_tools_say_how_to_write_one(empty):
    async with Client(build_server(empty)) as client:
        status = await client.call_tool("ifran_get_status", {})
        deployment = json.loads((await client.read_resource("ifran://deployment")).contents[0].text)
        guide = (await client.read_resource("ifran://guide/networks")).contents[0].text
        prompts = (await client.list_prompts()).prompts
        prompt = await client.get_prompt("new_network", {"request": "OCUDU ZMQ with 2 DUs"})
    assert status.structured_content["next"].startswith("No network yet: read ifran://guide/networks")
    assert status.structured_content["nodes"] == status.structured_content["components"] == []
    assert deployment["network"] is None
    assert guide.startswith("# Writing a network for IFRAN")
    assert [p.name for p in prompts] == ["new_network"]
    assert prompt.messages[0].content.text.startswith("I want this network: OCUDU ZMQ with 2 DUs")


async def test_a_new_network_is_saved_then_brought_up_from_its_machines(empty):
    async with Client(build_server(empty)) as client:
        refused = await client.call_tool(
            "ifran_new_network", {"metamodel": METAMODEL.replace("cuup}}", "nothing}}"), "deployment_model": ""}
        )
        made = await client.call_tool(
            "ifran_new_network", {"metamodel": METAMODEL, "deployment_model": DEPLOYMENT_MODEL}
        )
        started = await client.call_tool("ifran_deploy", {"layer": "network"})
        ended = await client.call_tool(
            "ifran_get_actions", {"action": started.structured_content["action"], "wait_seconds": 5}
        )
        status = (await client.call_tool("ifran_get_status", {})).structured_content
    assert refused.is_error
    assert "ifran_check_network finds problems: ran:" in refused.content[0].text
    assert made.structured_content["state"] == "done"
    assert set(made.structured_content["output"]) == {"metamodel", "deployment_model"}
    assert yaml.safe_load(empty.metamodel_file.read_text())["ran"]["components"]["du2"]["config"]["gnbDuId"] == 2
    assert "vm-ran" in empty.deployment_model_file.read_text()
    (action,) = ended.structured_content["actions"]
    assert action["state"] == "done"
    assert CALLS == ["provision", "kubernetes", "core", "ran", "ues"]  # the RIC was left out
    assert all(node["provisioned"] for node in status["nodes"])


async def test_a_new_network_waits_until_the_current_one_is_down_and_keeps_its_files(deployed, tmp_path):
    async with Client(build_server(deployed)) as client:
        refused = await client.call_tool(
            "ifran_new_network", {"metamodel": METAMODEL, "deployment_model": DEPLOYMENT_MODEL}
        )
    assert refused.is_error
    assert "The current network is still up (node1 is provisioned; node2 is provisioned" in refused.content[0].text
    for node in deployed.deployment_model.nodes.values():
        node.k8s_status = K8SStatus.NOT_CONFIGURED
        node.provisioner = None  # existing machines: nothing to unprovision
    for layer in ("core", "ran"):
        for component in getattr(deployed.deployment_model, layer).components.values():
            component.is_installed = False
    for ue in deployed.deployment_model.ues.values():
        ue.is_installed = False
    async with Client(build_server(deployed)) as client:
        made = await client.call_tool(
            "ifran_new_network", {"metamodel": METAMODEL, "deployment_model": DEPLOYMENT_MODEL}
        )
    assert not made.is_error, made.content[0].text
    assert kept(made.structured_content["output"]["previous"], tmp_path) == ["metamodel", "deployment_model"]


def kept(previous, folder):
    """The names of the previous network's files, which must still be in ``folder``."""
    paths = [Path(path) for path in previous.split(", ")]
    assert all(path.parent == folder and path.exists() for path in paths)
    return [path.name.split(".")[0] for path in paths]


async def test_get_actions_waits_for_an_action_to_end(empty):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()

    action = empty.actions.start("deploy", {}, slow)
    async with Client(build_server(empty)) as client:
        still = await client.call_tool("ifran_get_actions", {"action": action.action, "wait_seconds": 1})
        asyncio.get_running_loop().call_later(0.1, gate.set)
        ended = await client.call_tool("ifran_get_actions", {"action": action.action, "wait_seconds": 60})
        alone = await client.call_tool("ifran_get_actions", {"wait_seconds": 5})
        too_long = await client.call_tool("ifran_get_actions", {"action": action.action, "wait_seconds": 3600})
    assert still.structured_content["actions"][0]["state"] == "running"
    assert ended.structured_content["actions"][0]["state"] == "done"
    assert alone.is_error
    assert "wait_seconds needs an action" in alone.content[0].text
    assert too_long.is_error


async def test_read_only_has_the_check_but_no_new_network_nor_its_prompt(empty):
    async with Client(build_server(empty, read_only=True)) as client:
        names = [tool.name for tool in (await client.list_tools()).tools]
        prompts = (await client.list_prompts()).prompts
    assert "ifran_check_network" in names
    assert "ifran_new_network" not in names
    assert prompts == []


async def test_components_pinned_to_a_node_need_its_roles_and_an_unused_ric_is_pointed_out(empty):
    metamodel = METAMODEL.replace("ric: {components: {}}\n", "")  # IFRAN's default RIC, which nothing uses
    deployment_model = DEPLOYMENT_MODEL + (
        "ran:\n"
        "  components:\n"
        "    cucp: {type: cu_cp, force_type_scheduling: true}\n"
        "    du1: {type: du, node_name: vm-core}\n"
        "    du2: {type: du, node_name: vm-gpu}\n"
    )
    async with Client(build_server(empty)) as client:
        result = await check(client, metamodel, deployment_model)
    assert "cucp (ran cu_cp): no node has the roles ['cu_cp', 'ran']; give them to a node" in result["problems"]
    assert "du1: its node 'vm-core' needs the roles ['ran']" in result["problems"]
    assert any(p.startswith("du2: node_name 'vm-gpu' is not a node") for p in result["problems"])
    assert any(
        w.startswith("The RIC (ric) is deployed, but no RAN component connects to it") for w in result["warnings"]
    )


async def test_ifran_s_default_ric_with_no_ric_node_is_a_problem_that_says_how_to_leave_it_out(empty):
    metamodel = METAMODEL.replace("ric: {components: {}}\n", "")  # IFRAN's default metamodel keeps its RIC
    async with Client(build_server(empty)) as client:
        result = await check(client, metamodel, DEPLOYMENT_MODEL)
    (problem,) = [p for p in result["problems"] if p.startswith("ric (ric")]
    assert problem.endswith("or leave the RIC out with ric: {components: {}} in the metamodel")


def tdd(du: str, pattern: str) -> str:
    """The test network with this TDD pattern on a DU."""
    config = "{gnbDuId: 1, nrCellId: 1, physicalCellId: 1, cu_cp: cucp, cu_up: cuup"
    return changed(
        METAMODEL,
        f"    {du}: {{type: du, config: {config}}}}}",
        f"    {du}: {{type: du, config: {config}, radioConfiguration: {{tddConfiguration: {pattern}}}}}}}",
    )


async def test_a_tdd_pattern_written_in_part_is_completed_by_defaults_that_may_not_fit(empty):
    async with Client(build_server(empty)) as client:
        result = await check(client, tdd("du1", "{nrofUplinkSlots: 4}"))
    (problem,) = result["problems"]
    assert problem.startswith("du1: radioConfiguration.tddConfiguration: 7 DL slots + 1 special + 4 UL slots = 12, ")
    assert "a 5 ms period at 30 kHz has 10 slots; write all five fields" in problem
    components = {c["name"]: c for c in result["summary"]["components"]}
    assert ": DDDDDDDSUUUU (" in components["du1"]["radio"]  # what the defaults made of it


async def test_tdd_patterns_must_fit_whole_slots_and_14_symbols_and_carry_both_directions(empty):
    cases = {
        "{periodicityMilliseconds: 0.625}": "a 0.625 ms period is not a whole number of slots at 30 kHz (1.25)",
        "{nrofDownlinkSymbols: 10, nrofUplinkSymbols: 6}": "16 DL + UL symbols in the special slot, which has 14",
        "{nrofDownlinkSlots: 0, nrofDownlinkSymbols: 6, nrofUplinkSlots: 2, nrofUplinkSymbols: 4}": "no full downlink",
        "{nrofDownlinkSlots: 7, nrofDownlinkSymbols: 6, nrofUplinkSlots: 0, nrofUplinkSymbols: 0}": "no uplink at all",
    }
    async with Client(build_server(empty)) as client:
        for pattern, expected in cases.items():
            problems = (await check(client, tdd("du1", pattern)))["problems"]
            assert any(expected in problem for problem in problems), (pattern, problems)
        shorter = "{periodicityMilliseconds: 2.5, nrofDownlinkSlots: 3, nrofDownlinkSymbols: 6, nrofUplinkSymbols: 4, "
        result = await check(client, tdd("du1", shorter + "nrofUplinkSlots: 1}"))
        assert result["ok"], result["problems"]
        components = {c["name"]: c for c in result["summary"]["components"]}
        assert ": DDDSU (" in components["du1"]["radio"]
        flexible = await check(client, tdd("du1", shorter + "nrofUplinkSlots: 0}"))
        assert any("1 of the 5 slots are neither downlink nor uplink" in w for w in flexible["warnings"])


# Two slices, as in the agent trial: the UE on the new slice is not served while the slice lists keep their defaults.
SLICED = """
ric: {components: {}}
slices:
  internet: {sst: 1, sd: 0xFFFFFF, dnns: {internet: {}}}
  mcp: {sst: 1, sd: 0x000001, dnns: {mcp: {}}}
ues:
  sim_ue: {config: {supi: '001010000000101', subscriptions: [{snssai: mcp, dnn: mcp}]}}
"""
SERVED = """
core:
  components:
    amf: {type: amf, config: {plmnList: [{snssaiList: [internet, mcp]}]}}
    amf2:
      type: amf
      config: {plmnList: [{snssaiList: [internet]}], guamiList: [{amfRegionId: 3}]}
    ausf: {type: ausf}
    bsf: {type: bsf}
    nssf: {type: nssf, config: {nsiInfoList: [{snssai: internet}, {snssai: mcp}]}}
    nrf: {type: nrf}
    pcf: {type: pcf}
    smf: {type: smf, config: {snssaiList: [internet, mcp]}}
    upf: {type: upf, config: {snssaiList: [internet, mcp]}}
    udm: {type: udm}
    udr: {type: udr}
ran:
  components:
    gnb: {type: gnb, config: {plmnList: [{snssaiList: [internet, mcp]}]}}
"""
ONE_NODE = "nodes:\n  vm: {roles: [core, ran, ue]}\n"


async def test_a_ue_slice_not_served_along_its_path_and_shared_identities_are_warned_about(empty):
    async with Client(build_server(empty)) as client:
        unserved = await check(client, SLICED, ONE_NODE)
        served = await check(
            client, SLICED.replace("dnns: {mcp: {}}", "dnns: {mcp: {ipv4Network: 11.1.2.0/24}}") + SERVED, ONE_NODE
        )
        no_upf = await check(
            client,
            SLICED + SERVED.replace("upf: {type: upf, config: {snssaiList: [internet, mcp]}}", "upf: {type: upf}"),
            ONE_NODE,
        )
        shared = await check(client, SLICED + SERVED.replace(", guamiList: [{amfRegionId: 3}]", ""), ONE_NODE)
        pointer = await check(client, SLICED + SERVED.replace("amfRegionId: 3", "amfPointer: 3"), ONE_NODE)
        oai_core = await check(  # OAI CN has no BSF
            client, SLICED + SERVED.replace("    bsf: {type: bsf}\n", ""), ONE_NODE + "core: {implementation: oai}\n"
        )
    assert unserved["ok"]  # a warning: a rejection can be tested on purpose
    (slice_warning,) = [w for w in unserved["warnings"] if "slice" in w]
    assert slice_warning.startswith(
        "UE sim_ue subscribes to slice 'mcp', which these do not serve, so it cannot register or get a session: "
        "gnb (plmnList.snssaiList), amf (plmnList.snssaiList), nssf (nsiInfoList.snssai), every SMF (smf: snssaiList)"
    )
    assert any("DNNs internet/internet and mcp/mcp share UE addresses" in w for w in unserved["warnings"])
    (unused,) = served["warnings"]  # amf2 does not serve mcp, but the UE's gNB does not use it either
    assert unused.startswith("AMF amf2: no gNB, CU or CU-CP connects to it")
    assert no_upf["warnings"][0].endswith(
        "the UPFs of smf (snssaiList). Every slice list defaults to [internet]: add mcp to each"
    )
    for result in (shared, pointer):  # IFRAN leaves the pointer out of Open5GS's configuration
        assert any(w.startswith("AMFs amf, amf2 share the GUAMI") for w in result["warnings"])
    (oai_warning,) = [w for w in oai_core["warnings"] if "subscribes to slice" in w]  # OAI's NSSF reads more fields
    assert (
        "nssf (taInfoList.snssaiList), nssf (amfInfoList.amfList.supportedNssaiAvailabilityData.snssaiList)"
        in oai_warning
    )


async def test_the_summary_shows_provisioner_settings_with_defaults_and_unknown_ones_are_warned_about(empty):
    deployment = (
        DEPLOYMENT_MODEL + "provisioners:\n  bi: {type: bi, params: {extra_path: /opt/slices/bin, flavour: xl}}\n"
    )
    async with Client(build_server(empty)) as client:
        result = await check(client, deployment_model=deployment)
    settings = result["summary"]["nodes"][0]["provisioning"]
    assert settings["project"] == "post5g-beta"  # BI's default, which the saved model leaves out
    assert settings["extra_path"] == "/opt/slices/bin"
    assert any(w.startswith("provisioner bi: IFRAN ignores the parameters ['flavour']") for w in result["warnings"])


async def test_a_deployed_network_takes_new_components_but_not_changes_to_installed_ones(deployed, tmp_path):
    current = deployed.metamodel_file.read_text()
    new_ue = "  sim_ue3:\n    config:\n      supi: '001010000000103'\n"
    async with Client(build_server(deployed)) as client:
        added = await client.call_tool("ifran_update_network", {"metamodel": current + new_ue})
        status = (await client.call_tool("ifran_get_status", {})).structured_content
        changed_gnb = await client.call_tool(
            "ifran_update_network",
            {
                "metamodel": current
                + new_ue
                + "ran:\n  components:\n    gnb: {type: gnb, config: {physicalCellId: 7}}\n"
            },
        )
        new_slice = await client.call_tool(
            "ifran_update_network",
            {"metamodel": current + new_ue + "slices:\n  internet: {}\n  mcp: {sd: 0x000001, dnns: {mcp: {}}}\n"},
        )
    assert added.structured_content["state"] == "done", added.structured_content
    assert kept(added.structured_content["output"]["previous"], tmp_path) == ["metamodel", "deployment_model"]
    states = {c["name"]: c["state"] for c in status["components"]}
    assert states["sim_ue3"] == "not_installed"
    assert states["sim_ue"] == states["gnb"] == "installed"  # what runs is kept
    assert all(node["provisioned"] for node in status["nodes"])
    assert "Installed components would change (gnb would change): ifran_remove(layer='ran') first" in (
        changed_gnb.content[0].text
    )
    assert "ifran_remove(layer='ues'), then ifran_remove(layer='ran'), then ifran_remove(layer='core') first" in (
        new_slice.content[0].text
    )


async def test_the_network_is_read_again_when_its_files_change_on_disk(deployed):
    async with Client(build_server(deployed)) as client:
        await client.call_tool("ifran_get_status", {})
        deployed.metamodel_file.write_text(
            deployed.metamodel_file.read_text() + "  sim_ue3:\n    config:\n      supi: '001010000000103'\n"
        )
        deployment = yaml.safe_load(deployed.deployment_model_file.read_text())
        deployment["ues"]["sim_ue3"] = {"type": "containerized"}
        deployed.deployment_model_file.write_text(yaml.safe_dump(deployment))
        status = (await client.call_tool("ifran_get_status", {})).structured_content
        deployed.metamodel_file.write_text("ues: [")
        broken = await client.call_tool("ifran_get_status", {})
    assert "sim_ue3" in {c["name"] for c in status["components"]}
    assert broken.is_error
    assert "The network's files changed on disk and do not read" in broken.content[0].text


def test_a_notebook_keeps_its_models_over_older_files_next_to_its_deployment_model_file(deployed, tmp_path):
    metamodel, model = deployed.metamodel, deployed.deployment_model
    (tmp_path / "metamodel.yaml").write_text(metamodel.model_copy(update={"ues": {}}).to_yaml())
    (tmp_path / "deployment_model.yaml").write_text(model.to_yaml())
    notebook = IfranTools(metamodel, model, tmp_path / "deployment_model.yaml")
    assert set(notebook.metamodel.ues) == set(metamodel.ues)


def test_ansible_runs_next_to_the_deployment_model_file_unless_it_names_a_folder(deployed, tmp_path):
    assert deployed.deployment_model.params.ansible.runner_path == str(tmp_path.resolve() / "ansible-runner")
    deployment = yaml.safe_load(deployed.deployment_model_file.read_text())
    deployment.setdefault("params", {})["ansible"] = {"runner_path": "/data/ansible-runner"}
    deployed.deployment_model_file.write_text(yaml.safe_dump(deployment))
    assert deployed.deployment_model.params.ansible.runner_path == "/data/ansible-runner"


def benetel_example():
    """The metamodel and the deployment model of the network served as an example."""
    return [(fronthaul.FILES / f"{name}.yaml").read_text() for name in mcp_tools.MODELS]


async def test_a_real_ru_needs_its_model_its_fronthaul_and_a_whole_login(empty, monkeypatch):
    monkeypatch.setenv("R2LAB_EMAIL", "me@example.org")
    monkeypatch.setenv("R2LAB_PASSWORD", "hunter2")
    metamodel, deployment_model = benetel_example()
    login = "      reservation_params: {email: "
    async with Client(build_server(empty)) as client:
        by_default = await check(client, metamodel, changed(deployment_model, ", vendor: benetel, model: ran550", ""))
        no_fronthaul = await check(client, metamodel, changed(deployment_model, 'local_rf: "no"', 'local_rf: "yes"'))
        partial = changed(deployment_model, login, "      token_params: {input_body: {email: x}}\n" + login)
        no_slice = await check(client, metamodel, partial)
        no_login = await check(client, metamodel, changed(deployment_model, login, "      unknown: {email: "))
    assert "RU benetel2: vendor or model not written, so IFRAN takes it for a usrp b210" in by_default["warnings"]
    assert any("its advanced_config needs local_rf: no" in problem for problem in no_fronthaul["problems"])
    assert any("R2Lab's login lacks password, slice" in problem for problem in no_slice["problems"])
    assert any("write r2lab_slice and reservation_params" in problem for problem in no_login["problems"])


async def test_a_wrong_role_lists_every_role_once_and_a_node_may_have_none(empty):
    async with Client(build_server(empty)) as client:
        wrong = await check(client, deployment_model=changed(DEPLOYMENT_MODEL, "[core]", "[monitoring]"))
        none = await check(
            client, deployment_model=changed(DEPLOYMENT_MODEL, "nodes:", "nodes:\n  vm-monitoring: {roles: []}")
        )
    (problem,) = wrong["problems"]
    assert "nodes.vm-core.roles.0: Input should be one of 'core', 'ran', 'ue', 'ric', 'amf'" in problem
    assert none["ok"], none["problems"]
    assert not none["warnings"]


async def test_the_model_ifran_saved_has_no_unknown_parameter(empty):
    deployment_model = DEPLOYMENT_MODEL + "provisioners: {pos: {type: pos, params: {end_time: '2026-12-24T15:00'}}}\n"
    deployment_model = changed(deployment_model, "vm-core: {", "vm-core: {provisioner: pos, ").replace(
        "vm-ran: {", "vm-ran: {provisioner: pos, "
    )
    async with Client(build_server(empty)) as client:
        result = await check(client, deployment_model=deployment_model)
    assert not [warning for warning in result["warnings"] if "end_time" in warning]


async def test_every_undefined_slice_is_reported_at_once_with_its_field(empty):
    metamodel = METAMODEL + "slices: {one: {sst: 1, sd: 0x000001}}\n"
    async with Client(build_server(empty)) as client:
        problems = (await check(client, metamodel, DEPLOYMENT_MODEL))["problems"]
    for place in (
        "core: nssf: config.nsiInfoList.snssai",
        "core: nssf: config.taInfoList.snssaiList",
        "core: nssf: config.amfInfoList.amfList.supportedNssaiAvailabilityData.snssaiList",
        "core: nrf: config.plmnList.snssaiList",
        "ran: cucp: config.plmnList.snssaiList",
    ):
        assert f"{place}: undefined slices ['internet'] (its default); slices: one" in problems
    assert "ues: ue1: subscriptions: undefined slice 'internet'; slices: one" in problems


async def test_the_guide_s_slices_without_internet_pass_the_check(empty):
    guide = (Path(mcp_tools.__file__).parent / "networks.md").read_text()
    lists = yaml.safe_load(guide.split("```yaml\nnssf:")[1].split("```")[0].join(["nssf:", ""]))
    core = {name: {"type": name} for name in ("ausf", "bsf", "pcf", "udm", "udr")} | lists
    served = ["slice1", "slice2"]
    core["amf"] = {"type": "amf", "config": {"plmnList": [{"snssaiList": served}]}}
    core["smf"] = {"type": "smf", "config": {"snssaiList": served}}
    core["upf"] = {"type": "upf", "config": {"snssaiList": served}}
    metamodel = {
        "ric": {"components": {}},
        "slices": {name: {"sst": 1, "sd": sd, "dnns": {"internet": {}}} for sd, name in enumerate(served, 1)},
        "core": {"components": core},
        "ran": {"components": {"gnb": {"type": "gnb", "config": {"plmnList": [{"snssaiList": served}]}}}},
        "ues": {"ue1": {"config": {"subscriptions": [{"snssai": "slice1", "dnn": "internet"}]}}},
    }
    deployment_model = DEPLOYMENT_MODEL.replace("  ue2: {type: containerized}\n", "")
    async with Client(build_server(empty)) as client:
        result = await check(client, yaml.safe_dump(metamodel), deployment_model)
    assert result["ok"], result["problems"]
    assert not any("subscribes to slice" in warning for warning in result["warnings"])
