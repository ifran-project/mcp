"""Checking a network an agent writes before anything is created, as IFRAN would and beyond.

IFRAN resolves a layer's references only when it deploys that layer, so ``check_models`` builds every layer's manager
at once, each on models where the layers before it are marked installed. It adds what IFRAN checks late or never.
"""

import ipaddress
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml
from ifran.deployment import BaseManagement, CoreManagement, RANManagement, RICManagement, UEManagement
from ifran.models.deployment import DeploymentModel
from ifran.models.provisioning import ProvisionableUE
from ifran.utils.provisioning import resolve_provisioner
from ifran.utils.utils import ReferenceNotFoundError
from metamodel_3gpp.models.metamodel import MetaModel
from metamodel_3gpp.models.ran import RANComponentType
from metamodel_3gpp.models.ru import RUType
from metamodel_3gpp.models.ue import UEType
from pydantic import BaseModel, ValidationError

from ifran_mcp import credentials, fronthaul
from ifran_mcp.results import NetworkCheck, NetworkSummary, PlannedComponent, PlannedNode

# The address a component is given while it is marked installed for the check (TEST-NET-1, never routed).
PLACEHOLDER_ADDRESS = ipaddress.ip_address("192.0.2.1")
LAYER_MANAGERS = (("core", CoreManagement), ("ric", RICManagement), ("ran", RANManagement), ("ues", UEManagement))
HELM_LAYERS = ("core", "ric", "ran")
LAYER_ROLE = {"core": "core", "ric": "ric", "ran": "ran", "ues": "ue"}  # the node role each layer is scheduled on
AMF_CLIENTS = (RANComponentType.GNB, RANComponentType.CU, RANComponentType.CU_CP)  # what connects to the AMF
CELL_TYPES = (RANComponentType.GNB, RANComponentType.DU)
MAX_PARSE_ERRORS = 20
R2LAB_LOGIN = "write r2lab_slice and reservation_params: {email: ..., password: ...} in its params"
ENUM_CHOICE = re.compile(r"^str-enum\[")  # pydantic's name, in an error's path, for each enum a field accepts


def read_deployment_model(file: Path) -> DeploymentModel:
    """A deployment model file, with Ansible's runs kept next to it."""
    return run_ansible_next_to(DeploymentModel.from_yaml_file(str(file)), file)


def run_ansible_next_to(model: DeploymentModel, file: Path) -> DeploymentModel:
    """Keep Ansible's runs in an ansible-runner folder next to the model's file, unless the model names a folder."""
    ansible = model.params.ansible
    if "runner_path" not in ansible.model_fields_set:
        ansible.runner_path = str(file.resolve().parent / "ansible-runner")
    return model


def layer_components(model: MetaModel | DeploymentModel, layer: str) -> dict[str, Any]:
    """The components of the core, the RIC or the RAN, in a metamodel or a deployment model."""
    return {"core": model.core, "ric": model.ric, "ran": model.ran}[layer].components


def check_yaml(metamodel: str, deployment_model: str) -> tuple[NetworkCheck, MetaModel | None, DeploymentModel | None]:
    """Parse the two models (YAML) with IFRAN, then check them with ``check_models``."""
    parsed_metamodel, metamodel_problems = _parse_model(MetaModel, metamodel, "metamodel")
    parsed_deployment, deployment_problems = _parse_model(DeploymentModel, deployment_model, "deployment_model")
    if parsed_metamodel is None or parsed_deployment is None:
        problems = metamodel_problems + deployment_problems
        return NetworkCheck(ok=False, problems=problems, warnings=[], summary=None), None, None
    assert isinstance(parsed_metamodel, MetaModel)
    assert isinstance(parsed_deployment, DeploymentModel)
    result = check_models(parsed_metamodel, parsed_deployment)
    result.warnings += _unknown_provisioner_params(parsed_deployment, yaml.safe_load(deployment_model) or {})
    return result, parsed_metamodel, parsed_deployment


def check_models(metamodel: MetaModel, deployment_model: DeploymentModel) -> NetworkCheck:
    """IFRAN's own checks of every layer, then ours, and what the network would be."""
    try:
        base = BaseManagement(metamodel=metamodel, deployment_model=deployment_model)
        # The metamodel's components are now in the deployment model: check them against their implementation.
        DeploymentModel.model_validate(base.deployment_model.model_dump(mode="json"))
    except (ValidationError, ValueError) as exc:
        return NetworkCheck(ok=False, problems=[f"deployment_model: {_one_line(exc)}"], warnings=[], summary=None)
    fronthaul.use_chart(base.metamodel, base.deployment_model)
    undefined = _undefined_slices(base.metamodel)
    if undefined:  # IFRAN would stop at the first one
        problems, warnings = undefined, ["the other references are not checked yet: fix the slices first"]
    else:
        problems, warnings = _dry_run_layers(base)
    nodes, placement_problems = _place_components(base.metamodel, base.deployment_model)
    own_problems, own_warnings = _extra_checks(base.metamodel, base.deployment_model, nodes)
    problems += placement_problems + own_problems
    warnings += own_warnings + _idle_nodes(nodes)
    _shorten_can_run(nodes, base.metamodel)
    summary = NetworkSummary(nodes=nodes, components=_planned_components(base.metamodel, base.deployment_model))
    return NetworkCheck(ok=not problems, problems=problems, warnings=warnings, summary=summary)


def _parse_model(model: type[BaseModel], text: str, name: str) -> tuple[BaseModel | None, list[str]]:
    """The model IFRAN parses from ``text``, or the problems, each with its path in the file."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        return None, [f"{name}: not valid YAML: {exc}"]
    if not isinstance(data, dict):
        return None, [f"{name}: the YAML must be a mapping, such as 'ran: ...'"]
    try:
        return model.model_validate(data), []
    except ValidationError as exc:
        problems = [f"{name}: {error}" for error in _validation_errors(exc)]
        if len(problems) > MAX_PARSE_ERRORS:
            problems = [*problems[:MAX_PARSE_ERRORS], f"{name}: and {len(problems) - MAX_PARSE_ERRORS} more"]
        return None, problems


def _dry_run_layers(base: BaseManagement) -> tuple[list[str], list[str]]:
    """Build each layer's manager in deployment order, as if the layers before it were installed."""
    previous = base
    for index, (layer, manager_class) in enumerate(LAYER_MANAGERS):
        if layer == "ran":  # RUs are provisioned before; _check_provisioners checks that they can be
            for ru in previous.deployment_model.rus.values():
                ru.is_provisioned = True
        try:
            previous = manager_class(preceding=previous)
        except Exception as exc:  # IFRAN's error names the component and the reference
            skipped = [name for name, _ in LAYER_MANAGERS[index + 1 :]]
            later = [f"{', '.join(skipped)} not checked yet: fix {layer} first"] if skipped else []
            return [f"{layer}: {_one_line(exc)}"], later
        if layer in HELM_LAYERS:
            _mark_installed(layer_components(previous.deployment_model, layer))
    return [], []


def _mark_installed(components: dict[str, Any]) -> None:
    """Mark the components installed, with a placeholder address, as the next layer's manager expects them."""
    for name, component in components.items():
        if not component.is_installed:
            address = component.network_info or ([] if component.multus.enabled else PLACEHOLDER_ADDRESS)
            components[name] = component.model_copy(update={"is_installed": True, "network_info": address})


def _place_components(metamodel: MetaModel, model: DeploymentModel) -> tuple[list[PlannedNode], list[str]]:
    """The nodes with what each may run (by role, type or node_name), and the components no node may run."""
    roles = {name: {str(role) for role in node.roles} for name, node in model.nodes.items()}
    can_run: dict[str, list[str]] = defaultdict(list)
    problems = []
    for layer, name, kind, deployed in scheduled_components(metamodel, model):
        needed = {LAYER_ROLE[layer]} | ({kind} if deployed.force_type_scheduling else set())
        if deployed.node_name is not None:
            pinned = deployed.node_name
            if pinned not in roles:
                problems.append(f"{name}: node_name {pinned!r} is not a node; nodes: {sorted(roles)}")
            elif not needed <= roles[pinned]:
                problems.append(f"{name}: its node {pinned!r} needs the roles {sorted(needed - roles[pinned])}")
            else:
                can_run[pinned].append(name)
            continue
        hosts = [node for node, held in roles.items() if needed <= held]
        if not hosts:
            fix = "give them to a node"
            if layer == "ric":  # IFRAN's default metamodel has a RIC, which ifran_deploy(layer="network") deploys
                fix += ", or leave the RIC out with ric: {components: {}} in the metamodel"
            problems.append(f"{name} ({layer} {kind}): no node has the roles {sorted(needed)}; {fix}")
        for node in hosts:
            can_run[node].append(name)
    nodes = [
        PlannedNode(
            name=name,
            roles=sorted(roles[name]),
            provisioner=node.provisioner,
            flavor=_vm_flavor(model, name),
            provisioning=_provisioning_summary(model, name),
            can_run=can_run[name],
        )
        for name, node in model.nodes.items()
    ]
    return nodes, problems


def _idle_nodes(nodes: list[PlannedNode]) -> list[str]:
    """The nodes no component can run on: their roles match no component's."""
    return [
        f"{node.name} runs nothing with the roles {node.roles}: a component needs its layer's role (core, ric, ran, "
        "ue), and also its type (cu, du, upf...) with force_type_scheduling"
        for node in nodes
        if node.roles and not node.can_run  # with no role, a node is meant for something else, such as monitoring
    ]


def _shorten_can_run(nodes: list[PlannedNode], metamodel: MetaModel) -> None:
    """Name a whole layer a node can run, such as "every core component (10)", rather than each of its components."""
    layers = {layer: list(layer_components(metamodel, layer)) for layer in HELM_LAYERS}
    for node in nodes:
        for layer, names in layers.items():
            if len(names) > 3 and set(names) <= set(node.can_run):  # noqa: PLR2004 - a few names read well
                node.can_run = [f"every {layer} component ({len(names)})"] + [n for n in node.can_run if n not in names]


def scheduled_components(metamodel: MetaModel, model: DeploymentModel) -> Iterable[tuple[str, str, str, Any]]:
    """The components Kubernetes schedules: (layer, name, type, deployment entry)."""
    for layer in HELM_LAYERS:
        deployed = layer_components(model, layer)
        for name, component in layer_components(metamodel, layer).items():
            yield layer, name, str(component.type), deployed[name]
    for name, ue in metamodel.ues.items():
        if ue.type is UEType.CONTAINERIZED:
            yield "ues", name, str(ue.type), model.ues[name]


def _vm_flavor(model: DeploymentModel, node: str) -> str | None:
    """The VM flavor a BI provisioner would create for ``node``, merged as IFRAN merges it."""
    params = _provisioning_params(model, node)
    return getattr(params, "flavor", None) if params is not None else None


def _merged_params(model: DeploymentModel, resource: Any, provisioner: Any) -> dict[str, Any]:
    """A machine's provisioner parameters merged as IFRAN merges them: the global ones, its provisioner's, its own."""
    return (
        model.params.provisioning
        | provisioner.params.model_dump(mode="json", exclude_unset=True)
        | resource.provisioning_params
    )


def _provisioning_params(model: DeploymentModel, node: str) -> Any:
    """A node's provisioner parameters, as IFRAN resolves them, defaults included; None for a machine that exists."""
    resource = model.nodes[node]
    provisioner = model.provisioners.get(resource.provisioner or "")
    if provisioner is None:
        return None
    try:
        return type(provisioner.params).model_validate(_merged_params(model, resource, provisioner))
    except ValidationError:
        return None  # reported by _extra_checks


def _provisioning_summary(model: DeploymentModel, node: str) -> dict[str, Any] | None:
    """What a node's provisioner will use, defaults included (IFRAN's saved model leaves defaults out)."""
    params = _provisioning_params(model, node)
    if params is None:
        return None
    return credentials.hide_secrets(params.model_dump(mode="json"))


def _unknown_provisioner_params(model: DeploymentModel, raw: dict[str, Any]) -> list[str]:
    """Provisioner parameters, as written, that IFRAN does not know: it drops or ignores them without a word."""
    written: dict[str | None, set[str]] = defaultdict(set)  # by provisioner
    for name, provisioner in (raw.get("provisioners") or {}).items():
        written[name] |= set((provisioner or {}).get("params") or {})
    for node in (raw.get("nodes") or {}).values():
        written[(node or {}).get("provisioner")] |= set((node or {}).get("provisioning_params") or {})
    shared = set(((raw.get("params") or {}).get("provisioning")) or {})
    warnings, every = [], set()
    for name, provisioner in model.provisioners.items():
        params = type(provisioner.params)
        known = [*params.model_fields, *params.model_computed_fields]  # IFRAN's saved model holds the computed ones
        every |= set(known)
        unknown = sorted(written[name] - set(known))
        if unknown:
            warnings.append(f"provisioner {name}: IFRAN ignores the parameters {unknown}; it reads {', '.join(known)}")
    if shared - every:
        warnings.append(f"params.provisioning: no provisioner reads {sorted(shared - every)}")
    return warnings


def _extra_checks(
    metamodel: MetaModel, model: DeploymentModel, nodes: list[PlannedNode]
) -> tuple[list[str], list[str]]:
    """What IFRAN only checks while deploying, or not at all."""
    problems, warnings = [], []
    problems += _check_provisioners(model) + _check_r2lab_login(model)
    missing = credentials.missing_variables(model)
    if missing:
        problems.append(f"provisioners: {', '.join(missing)}: {credentials.HOW_TO_SET}")
    if credentials.provisioner_passwords(model):
        warnings.append(
            "provisioners: a password or token is written in clear, and is saved with the network; write ${NAME} and "
            "set the variable NAME in ifran-mcp's environment"
        )
    fronthaul_problems, fronthaul_warnings = fronthaul.check(metamodel, model)
    problems += fronthaul_problems
    warnings += fronthaul_warnings + _default_ru_models(model) + _default_sim_keys(metamodel)
    master = model.params.k8s.master_node
    if master is not None and master not in model.nodes:
        problems.append(f"params.k8s.master_node: {master!r} is not a node; nodes: {sorted(model.nodes)}")
    ran = metamodel.ran.components
    gnb_ids = {name: component.config.gnbId for name, component in ran.items() if component.type in AMF_CLIENTS}
    warnings += _shared_values("gNBs, CUs and CU-CPs", gnb_ids, "gnbId")
    dus_by_cu: dict[str, dict[str, Any]] = defaultdict(dict)
    for name, component in ran.items():
        if component.type is RANComponentType.DU:
            dus_by_cu[str(component.config.cu_cp)][name] = component.config  # type: ignore[union-attr]
    for cu, dus in dus_by_cu.items():
        problems += _shared_values(f"DUs of {cu}", {n: config.gnbDuId for n, config in dus.items()}, "gnbDuId")
        problems += _shared_values(f"DUs of {cu}", {n: config.nrCellId for n, config in dus.items()}, "nrCellId")
    cells = {name: component.config.physicalCellId for name, component in ran.items() if component.type in CELL_TYPES}  # type: ignore[union-attr]
    warnings += _shared_values("cells", cells, "physicalCellId")
    supis = {name: ue.config.supi for name, ue in metamodel.ues.items()}
    problems += _shared_values("UEs", supis, "supi")
    for name, component in ran.items():
        if component.type in CELL_TYPES:
            tdd_problems, tdd_warnings = _check_tdd(name, component.config.radioConfiguration)  # type: ignore[union-attr]
            problems += tdd_problems
            warnings += tdd_warnings
    zmq_problems, zmq_warnings = _check_ocudu_zmq(metamodel, model, nodes)
    problems += zmq_problems
    warnings += zmq_warnings + _unused_ric_warning(metamodel)
    warnings += _unserved_slices(metamodel, model) + _overlapping_dnns(metamodel)
    warnings += _unused_amfs(metamodel) + _shared_guamis(metamodel, model)
    return problems, warnings


def _listed_slices(config: Any, only: tuple[str, ...] = ()) -> dict[str, set[str]]:
    """The slices a component's config lists, by field (``plmnList.snssaiList``...); ``only`` keeps these top keys."""
    served: dict[str, set[str]] = defaultdict(set)

    def walk(value: Any, path: str) -> None:
        """Collect the slices under ``value``; list entries share their parent's path."""
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "restrictedSnssaiList" or (not path and only and key not in only):
                    continue
                field = f"{path}.{key}" if path else key
                if key == "snssaiList" and isinstance(item, list):
                    served[field].update(item)
                elif key == "snssai" and isinstance(item, str):
                    served[field].add(item)
                else:
                    walk(item, field)
        elif isinstance(value, list):
            for item in value:
                walk(item, path)

    walk(config.model_dump(mode="json"), "")
    return served


def _undefined_slices(metamodel: MetaModel) -> list[str]:
    """Every reference to a slice or a DNN that the metamodel does not define, with where it is."""
    defined = metamodel.slices
    slices = f"slices: {', '.join(defined)}"
    problems = []
    for layer in ("core", "ran"):
        for name, component in layer_components(metamodel, layer).items():
            for field, names in _listed_slices(component.config).items():
                unknown = sorted(names - defined.keys())
                if unknown:
                    written = field.split(".")[0] in component.config.model_fields_set
                    default = "" if written else " (its default)"
                    problems.append(f"{layer}: {name}: config.{field}: undefined slices {unknown}{default}; {slices}")
    for name, ue in metamodel.ues.items():
        for subscription in ue.config.subscriptions:
            if subscription.snssai not in defined:
                problems.append(f"ues: {name}: subscriptions: undefined slice {subscription.snssai!r}; {slices}")
            elif subscription.dnn not in defined[subscription.snssai].dnns:
                problems.append(f"ues: {name}: slice {subscription.snssai!r} has no DNN {subscription.dnn!r}")
    return problems


def _unserved_slices(metamodel: MetaModel, model: DeploymentModel) -> list[str]:
    """Each UE slice that a component on its path (gNB or CU-CP, AMF, NSSF, SMF, UPF) does not serve."""
    core = layer_components(metamodel, "core")
    ran = metamodel.ran.components
    by_type: dict[str, dict[str, Any]] = defaultdict(dict)
    for name, component in core.items():
        by_type[str(component.type)][name] = component.config
    # Open5GS's NSSF reads nsiInfoList only; OAI's and free5GC's also read taInfoList and amfInfoList.
    nssf_fields = ("nsiInfoList",) if str(model.core.implementation) == "open5gs" else ()
    warnings = []
    for ue_name, ue in metamodel.ues.items():
        cells = [name for name in ue.config.gnbs if name in ran]
        cus = [str(cu) for name in cells if (cu := getattr(ran[name].config, "cu_cp", None))]
        served_by = {name: ran[name].config for name in cells + cus if name in ran}
        amfs = {str(amf) for config in served_by.values() if (amf := getattr(config, "amf", None))}
        listing = served_by | {name: config for name, config in by_type["amf"].items() if name in amfs or not amfs}
        for slice_name in dict.fromkeys(s.snssai for s in ue.config.subscriptions):
            gaps = _lists_without_slice(slice_name, listing) + _lists_without_slice(
                slice_name, by_type["nssf"], nssf_fields
            )
            gaps += _missing_for_session(slice_name, by_type["smf"], core)
            if gaps:
                warnings.append(
                    f"UE {ue_name} subscribes to slice {slice_name!r}, which these do not serve, so it cannot "
                    f"register or get a session: {', '.join(gaps)}. Every slice list defaults to [internet]: add "
                    f"{slice_name} to each"
                )
    return warnings


def _lists_without_slice(slice_name: str, configs: dict[str, Any], only: tuple[str, ...] = ()) -> list[str]:
    """The slice lists of these configs that leave the slice out, such as ``gnb (plmnList.snssaiList)``."""
    return [
        f"{name} ({field})"
        for name, config in configs.items()
        for field, names in _listed_slices(config, only).items()
        if slice_name not in names
    ]


def _missing_for_session(slice_name: str, smfs: dict[str, Any], core: dict[str, Any]) -> list[str]:
    """What is missing for a session on the slice: an SMF that serves it, and one of its UPFs."""
    serving = [name for name, config in smfs.items() if slice_name in config.snssaiList]
    if not serving:
        return [f"every SMF ({', '.join(smfs)}: snssaiList)"]
    upfs = [upf for name in serving for upf in smfs[name].upfs if upf in core]
    if not any(slice_name in core[upf].config.snssaiList for upf in upfs):
        return [f"the UPFs of {', '.join(serving)} (snssaiList)"]
    return []


def _overlapping_dnns(metamodel: MetaModel) -> list[str]:
    """DNNs whose UE address pools overlap: every DNN's ipv4Network defaults to 11.1.1.0/24."""
    pools = [(f"{s}/{d}", dnn.ipv4Network) for s, sl in metamodel.slices.items() for d, dnn in sl.dnns.items()]
    return [
        f"DNNs {a} and {b} share UE addresses ({net_a}, {net_b}): give each its own ipv4Network, such as 11.1.2.0/24"
        for i, (a, net_a) in enumerate(pools)
        for b, net_b in pools[i + 1 :]
        if net_a.overlaps(net_b)
    ]


def ue_address_pools(metamodel: MetaModel, ue: str) -> list[ipaddress.IPv4Network]:
    """The address pools of the DNNs a UE subscribes to: its 5G sessions have their addresses there."""
    subscriptions = metamodel.ues[ue].config.subscriptions
    return [metamodel.slices[s.snssai].dnns[s.dnn].ipv4Network for s in subscriptions]


def _unused_amfs(metamodel: MetaModel) -> list[str]:
    """AMFs that no gNB, CU or CU-CP connects to: each of these connects to one AMF only."""
    used = {str(getattr(c.config, "amf", None)) for c in metamodel.ran.components.values() if c.type in AMF_CLIENTS}
    amfs = [name for name, c in layer_components(metamodel, "core").items() if str(c.type) == "amf"]
    return [
        f"AMF {name}: no gNB, CU or CU-CP connects to it. Each connects to one AMF (config.amf): with a single gNB, "
        "one AMF serves every slice, with an SMF and a UPF for each"
        for name in amfs
        if name not in used
    ]


def _shared_guamis(metamodel: MetaModel, model: DeploymentModel) -> list[str]:
    """AMFs with the same identity (GUAMI) once deployed: IFRAN's default one unless guamiList says otherwise."""
    ignores_pointer = str(model.core.implementation) == "open5gs"  # IFRAN leaves it out of Open5GS's configuration
    guamis: dict[tuple[Any, ...], list[str]] = defaultdict(list)
    for name, component in layer_components(metamodel, "core").items():
        for guami in getattr(component.config, "guamiList", None) or []:
            pointer = "not used" if ignores_pointer else guami.amfPointer
            key = (str(guami.plmnId.plmnId), guami.amfRegionId, guami.amfSetId, pointer)
            guamis[key].append(name)
    return [
        f"AMFs {', '.join(names)} share the GUAMI (region {key[1]}, set {key[2]}, pointer {key[3]}): give each its own "
        "amfSetId or amfRegionId in config.guamiList"
        for key, names in guamis.items()
        if len(names) > 1
    ]


SLOT_SYMBOLS = 14  # OFDM symbols in a slot (normal cyclic prefix)
TDD_DEFAULTS = "unset fields take their defaults: 5 ms, 7 DL slots, 6 DL symbols, 2 UL slots, 4 UL symbols"


def _tdd_slots(radio: Any) -> tuple[float, int, int]:
    """A cell's TDD period in slots, as computed (period x spacing / 15 kHz), and its slots used and special slots."""
    tdd = radio.tddConfiguration
    exact = float(tdd.periodicityMilliseconds.value) * int(radio.subcarrierSpacingKhz.value) / 15
    special = 1 if tdd.nrofDownlinkSymbols or tdd.nrofUplinkSymbols else 0
    return exact, tdd.nrofDownlinkSlots + special + tdd.nrofUplinkSlots, special


def _check_tdd(name: str, radio: Any) -> tuple[list[str], list[str]]:
    """Whether a cell's TDD pattern fits its period; IFRAN passes it as written, so a bad one fails at start."""
    tdd = radio.tddConfiguration
    if tdd is None:
        return [], []
    where = f"{name}: radioConfiguration.tddConfiguration"
    period, scs = float(tdd.periodicityMilliseconds.value), int(radio.subcarrierSpacingKhz.value)
    exact, used, special = _tdd_slots(radio)
    if exact != int(exact) or exact < 1:
        return [f"{where}: a {period:g} ms period is not a whole number of slots at {scs} kHz ({exact:g})"], []
    slots = int(exact)
    problems, warnings = [], []
    if used > slots:
        problems.append(
            f"{where}: {tdd.nrofDownlinkSlots} DL slots + {special} special + {tdd.nrofUplinkSlots} UL slots = {used}, "
            f"but a {period:g} ms period at {scs} kHz has {slots} slots; write all five fields ({TDD_DEFAULTS})"
        )
    symbols = tdd.nrofDownlinkSymbols + tdd.nrofUplinkSymbols
    if symbols > SLOT_SYMBOLS:
        problems.append(f"{where}: {symbols} DL + UL symbols in the special slot, which has {SLOT_SYMBOLS}")
    elif special and symbols == SLOT_SYMBOLS:
        warnings.append(f"{where}: no guard symbol in the special slot between downlink and uplink")
    if not tdd.nrofDownlinkSlots:
        problems.append(f"{where}: no full downlink slot; the SSB and the PDCCH need one")
    if not tdd.nrofUplinkSlots and not tdd.nrofUplinkSymbols:
        problems.append(f"{where}: no uplink at all")
    if not problems and used < slots:
        warnings.append(f"{where}: {slots - used} of the {slots} slots are neither downlink nor uplink (flexible)")
    return problems, warnings


def _describe_radio(radio: Any) -> str:
    """A cell's radio settings as IFRAN will configure them, defaults included: band, bandwidth, spacing, duplex."""
    text = f"n{radio.nrBand}, {radio.channelBandwidthMhz} MHz, {int(radio.subcarrierSpacingKhz.value)} kHz spacing"
    tdd = radio.tddConfiguration
    if tdd is None:
        return f"{text}, FDD"
    exact, used, special = _tdd_slots(radio)
    pattern = "D" * tdd.nrofDownlinkSlots + "S" * special + "U" * tdd.nrofUplinkSlots
    if exact == int(exact) and used < exact:
        pattern += "F" * (int(exact) - used)
    return (
        f"{text}, TDD {float(tdd.periodicityMilliseconds.value):g} ms: {pattern} ({tdd.nrofDownlinkSlots} DL slots, "
        f"special {tdd.nrofDownlinkSymbols} DL + {tdd.nrofUplinkSymbols} UL symbols, {tdd.nrofUplinkSlots} UL slots)"
    )


def _check_provisioners(model: DeploymentModel) -> list[str]:
    """IFRAN's own check of each machine's provisioner, which it otherwise runs when provisioning it."""
    problems = []
    resources = {**model.nodes, **model.rus}
    resources |= {name: ue for name, ue in model.ues.items() if isinstance(ue, ProvisionableUE)}
    for name, resource in resources.items():
        if resource.is_provisioned:
            continue
        try:
            provisioner = resolve_provisioner(name, resource, model.provisioners)  # type: ignore[arg-type]
            type(provisioner.params).model_validate(_merged_params(model, resource, provisioner))
        except (ReferenceNotFoundError, ValidationError, ValueError, TypeError) as exc:
            problems.append(f"{name}: {_one_line(exc)}")
    return problems


def _check_r2lab_login(model: DeploymentModel) -> list[str]:
    """What the R2Lab API refuses with a 422 error: a login without the email, the password or the slice."""
    problems = []
    for name, provisioner in model.provisioners.items():
        params: Any = provisioner.params
        if str(provisioner.type) != "r2lab" or params.token or not params.token_params:
            continue
        missing = [field for field in ("email", "password", "slice") if not params.token_params.input_body.get(field)]
        if missing:
            problems.append(f"provisioner {name}: R2Lab's login lacks {', '.join(missing)}; {R2LAB_LOGIN}")
    return problems


def _default_ru_models(model: DeploymentModel) -> list[str]:
    """RUs left to IFRAN's default vendor and model."""
    return [
        f"RU {name}: vendor or model not written, so IFRAN takes it for a {ru.vendor} {ru.model}"
        for name, ru in model.rus.items()
        if not {"vendor", "model"} <= ru.model_fields_set
    ]


def _default_sim_keys(metamodel: MetaModel) -> list[str]:
    """COTS UEs whose SIM keys are not written: the core then expects IFRAN's default ones."""
    names = [
        name
        for name, ue in metamodel.ues.items()
        if ue.type is UEType.COTS and "authenticationData" not in ue.config.model_fields_set
    ]
    if not names:
        return []
    warning = (
        f"COTS UEs {', '.join(names)}: no authenticationData, so the core registers IFRAN's default k and opc; a SIM "
        "with other keys cannot attach: ask the user"
    )
    return [warning]


def _shared_values(what: str, values: dict[str, Any], field: str) -> list[str]:
    """One line for each ``field`` value shared by several of ``what``."""
    counts = Counter(values.values())
    return [
        f"{what} must differ in {field}: {', '.join(n for n, v in values.items() if v == value)} share {value}"
        for value, count in counts.items()
        if count > 1
    ]


def _check_ocudu_zmq(
    metamodel: MetaModel, model: DeploymentModel, nodes: list[PlannedNode]
) -> tuple[list[str], list[str]]:
    """OCUDU with a simulated RU (ZMQ): IFRAN gives each gNB or DU a single UE address, and ZMQ needs CPU cores."""
    problems, warnings = [], []
    for name, component in metamodel.ran.components.items():
        if component.type not in CELL_TYPES or str(model.ran.components[name].implementation) != "ocudu":
            continue
        ru = metamodel.rus.get(str(component.config.ru))  # type: ignore[union-attr]
        if ru is None or ru.type is not RUType.SIMULATED:
            continue
        ues = [n for n, ue in metamodel.ues.items() if ue.type is UEType.CONTAINERIZED and name in ue.config.gnbs]
        if len(ues) > 1:
            problems.append(
                f"{name} is an OCUDU {component.type} over ZMQ with {len(ues)} UEs ({', '.join(ues)}): IFRAN gives it "
                "the address of a single UE, so give each UE its own DU or gNB"
            )
        small = [f"{n.name} ({n.flavor})" for n in nodes if name in n.can_run and n.flavor and "xlarge" not in n.flavor]
        if small:
            warnings.append(
                f"{name} is an OCUDU {component.type} over ZMQ, which needs more than 5 CPU cores (IFRAN's ZMQ example "
                f"uses the BI flavor xlarge); it may run on {', '.join(small)}"
            )
    return problems, warnings


def _unused_ric_warning(metamodel: MetaModel) -> list[str]:
    """A RIC no RAN component connects to is still deployed by ifran_deploy(layer='network')."""
    rics = list(metamodel.ric.components)
    used = any(getattr(c.config, "ric", None) for c in metamodel.ran.components.values())
    if rics and not used:
        names = ", ".join(rics)
        warning = (
            f"The RIC ({names}) is deployed, but no RAN component connects to it (config.ric); leave it out with "
            "ric: {components: {}} in the metamodel"
        )
        return [warning]
    return []


def _planned_components(metamodel: MetaModel, model: DeploymentModel) -> list[PlannedComponent]:
    """Each component, its implementation and what it references."""
    listed = []
    for layer in HELM_LAYERS:
        deployed = layer_components(model, layer)
        for name, component in layer_components(metamodel, layer).items():
            listed.append(
                PlannedComponent(
                    name=name,
                    layer=layer,
                    type=str(component.type),
                    implementation=str(deployed[name].implementation),
                    connects_to=_references(component.config),
                    radio=_describe_radio(component.config.radioConfiguration)
                    if component.type in CELL_TYPES
                    else None,  # type: ignore[union-attr]
                )
            )
    for name, ue in metamodel.ues.items():
        deployed = model.ues[name]
        implementation = None if isinstance(deployed, ProvisionableUE) else str(deployed.implementation)
        references = list(ue.config.gnbs) + ([str(ue.config.ru)] if ue.type is UEType.CONTAINERIZED else [])
        listed.append(
            PlannedComponent(
                name=name, layer="ues", type=str(ue.type), implementation=implementation, connects_to=references
            )
        )
    listed += [
        PlannedComponent(name=name, layer="rus", type=str(ru.type), implementation=None, connects_to=[])
        for name, ru in metamodel.rus.items()
    ]
    return listed


def _references(config: Any) -> list[str]:
    """The names a component's config references, in a stable order, each once."""
    names = [getattr(config, field, None) for field in ("amf", "cu_cp", "cu_up", "ru", "ric")]
    names += list(getattr(config, "upfs", None) or [])
    return list(dict.fromkeys(str(name) for name in names if isinstance(name, str)))


def _one_line(exc: BaseException) -> str:
    """An exception as one line: pydantic's errors with their paths, others as IFRAN wrote them."""
    if isinstance(exc, ValidationError):
        return "; ".join(_validation_errors(exc))
    return str(exc) or type(exc).__name__


def _validation_errors(exc: ValidationError) -> list[str]:
    """Pydantic's errors, each with its path: ``ran.components.gnb.config: Extra inputs are not permitted``."""
    messages: list[str] = []
    accepted: dict[str, list[str]] = defaultdict(list)  # by path: the values of every enum the field accepts
    for error in exc.errors(include_url=False):
        *parents, last = error["loc"] or ("(top)",)
        if error["type"] == "enum" and ENUM_CHOICE.match(str(last)):
            accepted[".".join(map(str, parents))].append(error.get("ctx", {})["expected"].replace(" or ", ", "))
            continue
        hint = f" {R2LAB_LOGIN}" if "token_params.input_body" in error["msg"] else ""
        messages.append(f"{'.'.join(map(str, [*parents, last]))}: {error['msg']}{hint}")
    return messages + [f"{path}: Input should be one of {', '.join(values)}" for path, values in accepted.items()]


def blocked_changes(old: MetaModel, new: MetaModel, model: DeploymentModel) -> dict[str, list[str]]:
    """What a new metamodel would change in installed components, by layer: these layers must be removed first."""
    installed: dict[str, set[str]] = {
        layer: {name for name, entry in layer_components(model, layer).items() if entry.is_installed}
        for layer in HELM_LAYERS
    }
    installed["ues"] = {name for name, ue in model.ues.items() if getattr(ue, "is_installed", False)}
    blocked: dict[str, list[str]] = defaultdict(list)
    for layer in (*HELM_LAYERS, "ues"):
        before = old.ues if layer == "ues" else layer_components(old, layer)
        after = new.ues if layer == "ues" else layer_components(new, layer)
        for name in sorted(installed[layer]):
            if name not in after:
                blocked[layer].append(f"{name} would be removed")
            elif name in before and before[name] != after[name]:
                blocked[layer].append(f"{name} would change")
    for part, layers in (("slices", ("core", "ran", "ues")), ("rus", ("ran", "ues"))):
        if getattr(old, part) != getattr(new, part):
            for layer in layers:
                if installed[layer]:
                    blocked[layer].append(f"{part} change, and {layer} runs with the current ones")
    return dict(blocked)


def phones_to_configure_again(old: MetaModel, new: MetaModel) -> list[str]:
    """The COTS UEs whose settings or slices differ in the new metamodel."""
    return [
        name
        for name, ue in new.ues.items()
        if ue.type is UEType.COTS
        and name in old.ues
        and (
            ue != old.ues[name]
            or any(old.slices.get(s.snssai) != new.slices[s.snssai] for s in ue.config.subscriptions)
        )
    ]
