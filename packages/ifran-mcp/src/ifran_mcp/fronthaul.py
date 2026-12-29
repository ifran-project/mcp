"""O-RAN 7.2 fronthaul: what a Benetel RU, its machine and its gNB or DU need, as IFRAN's examples/benetel does it.

The settings are in the deployment model, under ``miscellaneous.fronthaul``, by RU. ``prepare`` runs the example's
Ansible roles with what it derives from them and from the network; the chart then reads ``derived_fhi72_params``.

TEMPORARY: this method will change. The preparation is here, with a copy of the example's roles, only because IFRAN's
package does not have it; it leaves this server once IFRAN has a design for it.
"""

from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

from ifran.deployment import MiscellaneousManagement
from ifran.models.deployment import DeploymentModel
from ifran.models.k8s import K8SStatus
from ifran.utils.radio import RADIO_TYPE_BY_RU, get_rbs, nr_arfcn_to_frequency_hz
from mcp.server.mcpserver.exceptions import ToolError
from metamodel_3gpp.models.metamodel import MetaModel
from pydantic import BaseModel, ConfigDict, Field, ValidationError

FILES = Path(str(files("ifran_mcp"))) / "fronthaul_files"
CHART = FILES / "chart"
ROLES = FILES / "roles"
MIN_CPUS = 7  # the chart pins six threads, and leaves the others to OAI's thread pool
MIMO_MODES = {(4, 4): "1_2_3_4_4x4", (4, 2): "1_2_3_4_4x2"}  # by the RU's transmit and receive ports
MAX_TDD_SLOTS = 5  # a Benetel RU takes ten slots, and the pattern is written twice
SLOT_SYMBOLS = 14
SRIOV_RESOURCES = {"U": "ruvfiou", "C": "ruvfioc"}  # by plane, in the order of OAI's fhi_72.dpdk_devices
# What OAI needs in its advanced_config to drive an O-RAN 7.2 RU: IFRAN sets it for AW2S RUs only.
OAI_SETTINGS = {"local_rf": "no", "tr_preference": "raw_if4p5"}


class Fronthaul(BaseModel):
    """An RU's entry in ``miscellaneous.fronthaul``: its link to the machine of its gNB or DU, and its power."""

    model_config = ConfigDict(extra="forbid")

    interface: str = Field(description="The machine's interface to the RU")
    vlan: int = Field(ge=1, le=4094)
    ptp_interface: str = Field(description="The machine's interface that receives PTP")
    irq_pattern: str | None = Field(default=None, description="The interrupts to pin; the two interfaces' by default")
    c_plane_mac: str = "00:11:22:33:44:67"
    u_plane_mac: str = "00:11:22:33:44:66"
    tx_power_dbm: float = 24.0
    downlink_scaling: Literal[0, 6, 12, 18] = 0


def cells(metamodel: MetaModel, model: DeploymentModel) -> Iterator[tuple[str, Any, Any]]:
    """The gNBs and DUs that drive an O-RAN 7.2 RU: (name, metamodel entry, deployment entry)."""
    for name, component in metamodel.ran.components.items():
        ru = model.rus.get(str(getattr(component.config, "ru", None)))
        if ru is not None and RADIO_TYPE_BY_RU.get(ru.vendor, {}).get(ru.model) == "fhi72":
            yield name, component, model.ran.components[name]


def use_chart(metamodel: MetaModel, model: DeploymentModel) -> None:
    """Give our chart to each OAI gNB or DU that drives an O-RAN 7.2 RU without a chart of its own."""
    for _, _, deployed in cells(metamodel, model):
        if str(deployed.implementation) == "oai" and not deployed.custom_chart_path and not deployed.is_installed:
            deployed.custom_chart_path = str(CHART)
            deployed.custom_rendered_files = [str(FILES / "values.yaml.j2")]


def has_our_chart(deployed: Any) -> bool:
    """Whether a component is deployed with our chart."""
    return deployed.custom_chart_path == str(CHART)


def check(metamodel: MetaModel, model: DeploymentModel) -> tuple[list[str], list[str]]:
    """What stops the gNBs and DUs of O-RAN 7.2 RUs from working, and what remains to do before they are deployed."""
    problems, warnings = [], []
    for name, component, deployed in cells(metamodel, model):
        ru = component.config.ru
        missing = _missing_settings(deployed)
        if missing:
            problems.append(
                f"{name}: its RU {ru} is an O-RAN 7.2 one, which IFRAN does not configure by itself; its "
                f"advanced_config needs {', '.join(missing)}"
            )
        if str(deployed.implementation) != "oai" and not deployed.custom_chart_path:
            warnings.append(f"{name}: IFRAN's {deployed.implementation} chart has no O-RAN 7.2 fronthaul: it needs one")
        if has_our_chart(deployed):
            problems += [f"{name}: {problem}" for problem in _machine_problems(model, deployed)]
        if ru in settings_by_ru(model):
            try:
                host_params(metamodel, model, ru)
                ru_config(metamodel, model, ru)
            except ToolError as error:
                problems.append(str(error))
            warnings.append(
                f"{name}: call ifran_prepare_fronthaul(ru={ru!r}) once Kubernetes is deployed and before the RAN is; "
                "it changes the machine's network and reboots the RU, so ask the user first"
            )
        elif has_our_chart(deployed):
            problems.append(
                f"{name}: miscellaneous.fronthaul.{ru} is missing: ifran_prepare_fronthaul reads interface, vlan and "
                "ptp_interface there (ifran://examples/benetel)"
            )
        else:
            warnings.append(
                f"{name}: ifran_prepare_fronthaul cannot prepare the RU {ru} and its machine without "
                f"miscellaneous.fronthaul.{ru}: ask the user whether they are prepared"
            )
    return problems, warnings


def not_prepared(metamodel: MetaModel, model: DeploymentModel) -> list[str]:
    """The RUs to prepare before the RAN is deployed: never prepared, or prepared before their settings changed."""
    return [
        component.config.ru
        for _, component, deployed in cells(metamodel, model)
        if has_our_chart(deployed)
        and not deployed.is_installed
        and not _is_prepared(metamodel, model, component.config.ru)
    ]


def _is_prepared(metamodel: MetaModel, model: DeploymentModel, ru: str) -> bool:
    """Whether ``prepare`` succeeded for the RU, with the settings that the network has now."""
    done = model.miscellaneous or {}
    try:
        node = _cell_of(metamodel, model, ru)[2].node_name
        return (
            node in (done.get("derived_fhi72_params") or {})
            and done["fhi72_params"][node] == host_params(metamodel, model, ru)
            and done["ru_config"][ru] == ru_config(metamodel, model, ru)
        )
    except (ToolError, KeyError):  # settings that prepare refuses, or that it never saved
        return False


def forget_preparation(model: DeploymentModel, nodes: list[str]) -> None:
    """Forget that these nodes were prepared: they were released, or their Kubernetes cluster was removed."""
    prepared = (model.miscellaneous or {}).get("derived_fhi72_params") or {}
    for node in nodes:
        prepared.pop(node, None)


async def prepare(manager: MiscellaneousManagement, ru: str) -> dict[str, str]:
    """Set up the RU's machine (SR-IOV, PTP, CPUs, network), then configure and reboot the RU through it."""
    metamodel, model = manager.metamodel, manager.deployment_model
    name, _, deployed = _cell_of(metamodel, model, ru)
    node = deployed.node_name
    machine, radio = model.nodes[node], model.rus[ru]
    if machine.k8s_status is not K8SStatus.IN_CLUSTER:
        raise ToolError(f"{node} is not in the Kubernetes cluster: ifran_deploy(layer='kubernetes') first")
    if not radio.is_provisioned:
        raise ToolError(f"{ru} is not provisioned: ifran_provision it first")
    forget_preparation(model, [node])  # until this one succeeds
    kept = model.miscellaneous or {}
    model.miscellaneous = kept | {
        "fhi72_params": (kept.get("fhi72_params") or {}) | {node: host_params(metamodel, model, ru)},
        "ru_config": (kept.get("ru_config") or {}) | {ru: ru_config(metamodel, model, ru)},
    }
    has_netplan = (ROLES / "netplan" / "files" / f"{node}.netplan.yaml").is_file()  # R2Lab's machines
    roles = ["fhi72", *(["netplan"] if has_netplan else [])]
    plays = [{"hosts": node, "roles": [role]} for role in roles]
    await manager.run_playbook(plays, roles_paths=[str(ROLES)], quiet=True, retries=2)  # a try takes minutes

    # The RU has no Python, and is reached through its machine. With an address, IFRAN would take it for a USRP.
    radio.ssh_info.jumphost = machine.ssh_info
    radio.ssh_info.extra_ansible_vars = {"ansible_python_interpreter": ""}
    radio.ips = []
    ru_roles = ["benetel/configure", "benetel/reboot", "benetel/wait"]
    play = {"hosts": ru, "gather_facts": False, "roles": ru_roles}
    await manager.run_playbook([play], roles_paths=[str(ROLES)], quiet=True, retries=1)

    resources = [f"openshift.io/{resource}" for resource in SRIOV_RESOURCES.values()]
    model.miscellaneous["derived_fhi72_params"] = (kept.get("derived_fhi72_params") or {}) | {
        node: {
            "sriov_resources": resources,
            "pci_device_env_vars": [f"PCIDEVICE_OPENSHIFT_IO_{name.upper()}" for name in SRIOV_RESOURCES.values()],
            "hugepages_1gi": "8Gi",
        }
    }
    done = {"machine": f"{node} is ready for {name}", "ru": f"{ru} is configured and its radio is up"}
    if not has_netplan:
        done["network"] = f"{node}'s network was left as it is: only R2Lab's sopnode-f3 and f4 have a netplan file here"
    return done


def settings_by_ru(model: DeploymentModel) -> dict[str, Any]:
    """The entries of ``miscellaneous.fronthaul``."""
    return (model.miscellaneous or {}).get("fronthaul") or {}


def host_params(metamodel: MetaModel, model: DeploymentModel, ru: str) -> dict[str, Any]:
    """The ``fhi72_params`` of the RU's machine, as the fhi72 role reads them."""
    link = _settings(model, ru)
    name, _, deployed = _cell_of(metamodel, model, ru)
    reserved = _kubelet_params(model, deployed.node_name).get("reserved_system_cpus")
    if not reserved:
        raise ToolError(f"{deployed.node_name}: k8s_params.kubelet_params needs reserved_system_cpus, for {name}")
    macs = {"U": link.u_plane_mac, "C": link.c_plane_mac}
    return {
        "fronthaul_interface": link.interface,
        "mtu": 9216,
        "vfs": [
            {"resource_name": resource, "plane": plane, "mac": macs[plane], "vlan": link.vlan}
            for plane, resource in SRIOV_RESOURCES.items()
        ],
        "resource_prefix": "openshift.io",
        "hugepages_1g": 0,  # allocated at boot
        "ring_size": 8160,
        "reserved_cpus": reserved,
        "irq_pattern": link.irq_pattern,
        "ptp": {
            "interface": link.ptp_interface,
            "domain_number": 24,
            "network_transport": "L2",
            "log_announce_interval": 1,
            "log_sync_interval": -4,
            "linuxptp_version": "v4.4",
        },
        "device_plugin_image": "ghcr.io/k8snetworkplumbingwg/sriov-network-device-plugin:v3.9.0",
    }


def ru_config(metamodel: MetaModel, model: DeploymentModel, ru: str) -> dict[str, str]:
    """The settings of the Benetel RU's configuration file, from its link and from the radio of its gNB or DU."""
    link = _settings(model, ru)
    _, component, _ = _cell_of(metamodel, model, ru)
    if str(model.rus[ru].vendor) != "benetel":
        raise ToolError(f"{ru}: ifran_prepare_fronthaul configures Benetel RUs only, not {model.rus[ru].vendor}")
    ports = (metamodel.rus[ru].numberOfTxPorts, metamodel.rus[ru].numberOfRxPorts)
    if ports not in MIMO_MODES:
        raise ToolError(f"{ru}: a Benetel RU runs 4T4R or 4T2R, not {ports[0]}T{ports[1]}R")
    radio = component.config.radioConfiguration
    spacing = int(radio.subcarrierSpacingKhz)
    width_hz = get_rbs(radio.subcarrierSpacingKhz, radio.channelBandwidthMhz) * 12 * spacing * 1000
    vlan = f"{link.vlan:x}"
    return {
        "mimo_mode": MIMO_MODES[ports],
        "downlink_scaling": str(link.downlink_scaling),
        "prach_format": "short",
        "compression": "static_compressed",
        "c_plane_du_mac": link.c_plane_mac.lower(),
        "u_plane_du_mac": link.u_plane_mac.lower(),
        "u_plane_du_vlan_uplink": vlan,
        "u_plane_du_vlan_downlink": vlan,
        "c_plane_du_vlan": vlan,
        "bandwidth_hz": str(radio.channelBandwidthMhz * 1_000_000),
        "centre_frequency_hz": str(nr_arfcn_to_frequency_hz(radio.pointAFrequencyArfcn) + width_hz // 2),
        "tx_power_dbm": f"{link.tx_power_dbm:.6f}",
        **_ru_tdd(ru, radio),
    }


def _kubelet_params(model: DeploymentModel, node: str) -> dict[str, Any]:
    """A node's kubelet parameters: the global ones, then its own."""
    own = model.nodes[node].k8s_params.get("kubelet_params") or {}
    return model.params.k8s.kubelet_params.model_dump() | own


def _ru_tdd(ru: str, radio: Any) -> dict[str, str]:
    """The TDD pattern as a Benetel RU takes it."""
    tdd = radio.tddConfiguration
    if tdd is None:
        raise ToolError(f"{ru}: a Benetel RU needs a TDD band")
    slots = round(float(tdd.periodicityMilliseconds) * int(radio.subcarrierSpacingKhz) / 15)
    downlink, uplink = tdd.nrofDownlinkSymbols, tdd.nrofUplinkSymbols
    pattern = "D" * tdd.nrofDownlinkSlots + ("S" if downlink or uplink else "") + "U" * tdd.nrofUplinkSlots
    if len(pattern) != slots or slots > MAX_TDD_SLOTS:
        raise ToolError(
            f"{ru}: a Benetel RU takes a TDD pattern of at most {MAX_TDD_SLOTS} slots that fills its period; "
            f"{pattern} has {len(pattern)}, and its period {slots}"
        )
    symbols = "D" * downlink + "G" * (SLOT_SYMBOLS - downlink - uplink) + "U" * uplink
    return {"tdd_pattern_1": pattern, "tdd_pattern_2": pattern, "special_slots_symbols": symbols}


def _settings(model: DeploymentModel, ru: str) -> Fronthaul:
    """The RU's entry in ``miscellaneous.fronthaul``."""
    entry = settings_by_ru(model).get(ru)
    if entry is None:
        raise ToolError(f"miscellaneous.fronthaul.{ru} is missing in the deployment model (ifran://examples/benetel)")
    try:
        return Fronthaul.model_validate(entry)
    except ValidationError as error:
        wrong = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
        raise ToolError(f"miscellaneous.fronthaul.{ru}: {wrong}") from error


def _cell_of(metamodel: MetaModel, model: DeploymentModel, ru: str) -> tuple[str, Any, Any]:
    """The one gNB or DU that drives this O-RAN 7.2 RU, on its node."""
    driving = [cell for cell in cells(metamodel, model) if cell[1].config.ru == ru]
    if len(driving) != 1:
        raise ToolError(f"{ru}: one gNB or DU must drive this O-RAN 7.2 RU, not {len(driving)}")
    if driving[0][2].node_name not in model.nodes:
        raise ToolError(f"{driving[0][0]}: node_name must name the machine wired to {ru}")
    return driving[0]


def _missing_settings(deployed: Any) -> list[str]:
    """What the advanced_config of a gNB or DU lacks to drive its RU."""
    settings: Any = deployed.advanced_config
    if str(deployed.implementation) != "oai":
        return [] if getattr(settings, "ru_ofh", None) else ["ru_ofh: {...}"]
    missing = [f"{key}: {value}" for key, value in OAI_SETTINGS.items() if getattr(settings, key) != value]
    return missing + ([] if settings.fhi_72 else ["fhi_72: {...}"])


def _machine_problems(model: DeploymentModel, deployed: Any) -> list[str]:
    """What our chart needs and the machine or the resources lack: CPUs of its own, and hugepages."""
    problems = []
    resources = deployed.resources
    requests = resources.requests.nf if resources.requests else None
    limits = resources.limits.nf if resources.limits else None
    cpus = limits.cpu if limits else None
    if not resources.define or requests != limits or not str(cpus).isdigit() or int(str(cpus)) < MIN_CPUS:
        problems.append(
            f"resources needs define: true and the same requests and limits for nf, with at least {MIN_CPUS} whole CPUs"
        )
    node = model.nodes.get(deployed.node_name or "")
    if node is None:
        return problems  # _cell_of says that node_name is missing
    if _kubelet_params(model, node.name).get("cpu_manager_policy") != "static":
        problems.append(f"{node.name} needs k8s_params.kubelet_params with cpu_manager_policy: static")
    provisioner = model.provisioners.get(node.provisioner or "")
    params = (provisioner.params.model_dump() if provisioner else {}) | node.provisioning_params
    if provisioner and "hugepagesz=1G" not in str(params.get("boot_params")):
        problems.append(f"{node.name} needs 1 GiB hugepages: hugepagesz=1G hugepages=... in its boot_params")
    return problems
