"""Checking a network before it exists: the metamodel and deployment model an agent writes, before anything is created.

IFRAN checks a network in two steps. Parsing the two models catches unknown fields and wrong values, with their path.
The references between components (a DU's CU-CP, a UE's DU, a gNB's AMF...) are only resolved when a layer's manager
is built, and the RAN's and UEs' managers also want the layers they use to be installed already. So a wrong reference
in the RAN is only seen after the machines, Kubernetes and the core are up.

``check`` runs these same checks of IFRAN at once: it builds each layer's manager in turn, as a notebook does, on copies
of the models where each layer is marked installed before the next one is built (with a placeholder address). Then it
adds the checks IFRAN only meets while deploying (provisioners, roles that let Kubernetes place each component) or not
at all (identities that must differ, OCUDU ZMQ's single UE per DU).
"""

import ipaddress
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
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

from ifran_mcp.results import NetworkCheck, NetworkSummary, PlannedComponent, PlannedNode

# The address a component is given while it is marked installed for the check (TEST-NET-1, never routed).
PLACEHOLDER = ipaddress.ip_address("192.0.2.1")
REHEARSED = (("core", CoreManagement), ("ric", RICManagement), ("ran", RANManagement), ("ues", UEManagement))
HELM_LAYERS = ("core", "ric", "ran")
ROLE = {"core": "core", "ric": "ric", "ran": "ran", "ues": "ue"}  # the node role each layer is scheduled on
N2 = (RANComponentType.GNB, RANComponentType.CU, RANComponentType.CU_CP)  # what connects to the AMF
CELLS = (RANComponentType.GNB, RANComponentType.DU)
MAX_PARSE_ERRORS = 20
SECRET = re.compile(r"password|token|secret|passphrase|key", re.IGNORECASE)  # provisioner settings not shown


def components(model: MetaModel | DeploymentModel, layer: str) -> dict[str, Any]:
    """The components of the core, the RIC or the RAN, in a metamodel or a deployment model."""
    return {"core": model.core, "ric": model.ric, "ran": model.ran}[layer].components


def check_yaml(metamodel: str, deployment_model: str) -> tuple[NetworkCheck, MetaModel | None, DeploymentModel | None]:
    """Parse the two models (YAML) with IFRAN, then check them as ``check`` does."""
    parsed_metamodel, metamodel_problems = _parse(MetaModel, metamodel, "metamodel")
    parsed_deployment, deployment_problems = _parse(DeploymentModel, deployment_model, "deployment_model")
    if parsed_metamodel is None or parsed_deployment is None:
        problems = metamodel_problems + deployment_problems
        return NetworkCheck(ok=False, problems=problems, warnings=[], summary=None), None, None
    assert isinstance(parsed_metamodel, MetaModel)
    assert isinstance(parsed_deployment, DeploymentModel)
    result = check(parsed_metamodel, parsed_deployment)
    result.warnings += _unknown_params(parsed_deployment, yaml.safe_load(deployment_model) or {})
    return result, parsed_metamodel, parsed_deployment


def check(metamodel: MetaModel, deployment_model: DeploymentModel) -> NetworkCheck:
    """IFRAN's own checks of every layer, then ours, and what the network would be."""
    try:
        base = BaseManagement(metamodel=metamodel, deployment_model=deployment_model)
        # The metamodel's components are now in the deployment model: check them against their implementation.
        DeploymentModel.model_validate(base.deployment_model.model_dump(mode="json"))
    except (ValidationError, ValueError) as exc:
        return NetworkCheck(ok=False, problems=[f"deployment_model: {_error(exc)}"], warnings=[], summary=None)
    problems, warnings = _rehearse(base)
    nodes, placement_problems = _placement(base.metamodel, base.deployment_model)
    own_problems, own_warnings = _own_checks(base.metamodel, base.deployment_model, nodes)
    problems += placement_problems + own_problems
    warnings += own_warnings + _idle(nodes)
    _shorten(nodes, base.metamodel)
    summary = NetworkSummary(nodes=nodes, components=_components(base.metamodel, base.deployment_model))
    return NetworkCheck(ok=not problems, problems=problems, warnings=warnings, summary=summary)


def _parse(model: type[BaseModel], text: str, name: str) -> tuple[BaseModel | None, list[str]]:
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
        errors = exc.errors(include_url=False)
        problems = [f"{name}: {'.'.join(str(part) for part in e['loc']) or '(top)'}: {e['msg']}" for e in errors]
        if len(problems) > MAX_PARSE_ERRORS:
            problems = [*problems[:MAX_PARSE_ERRORS], f"{name}: and {len(problems) - MAX_PARSE_ERRORS} more"]
        return None, problems


def _rehearse(base: BaseManagement) -> tuple[list[str], list[str]]:
    """Build each layer's manager in deployment order, as if the layers before it were installed."""
    carrier = base
    for index, (layer, manager) in enumerate(REHEARSED):
        try:
            carrier = manager(preceding=carrier)
        except Exception as exc:  # IFRAN's error names the component and the reference
            skipped = [name for name, _ in REHEARSED[index + 1 :]]
            later = [f"{', '.join(skipped)} not checked yet: fix {layer} first"] if skipped else []
            return [f"{layer}: {_error(exc)}"], later
        if layer in HELM_LAYERS:
            _mark_installed(components(carrier.deployment_model, layer))
    return [], []


def _mark_installed(components: dict[str, Any]) -> None:
    """Mark the components installed, with a placeholder address, as the next layer's manager expects them."""
    for name, component in components.items():
        if not component.is_installed:
            address = component.network_info or ([] if component.multus.enabled else PLACEHOLDER)
            components[name] = component.model_copy(update={"is_installed": True, "network_info": address})


def _placement(metamodel: MetaModel, model: DeploymentModel) -> tuple[list[PlannedNode], list[str]]:
    """The nodes, with what each may run, and the components no node may run.

    A component runs on a node whose roles hold its layer's role (core, ric, ran, ue), and its type too (du, upf...)
    with force_type_scheduling; node_name pins it to one node.
    """
    roles = {name: {str(role) for role in node.roles} for name, node in model.nodes.items()}
    can_run: dict[str, list[str]] = defaultdict(list)
    problems = []
    for layer, name, kind, deployed in scheduled(metamodel, model):
        needed = {ROLE[layer]} | ({kind} if deployed.force_type_scheduling else set())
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
            flavor=_flavor(model, name),
            provisioning=_settings(model, name),
            can_run=can_run[name],
        )
        for name, node in model.nodes.items()
    ]
    return nodes, problems


def _idle(nodes: list[PlannedNode]) -> list[str]:
    """The nodes no component can run on: their roles match no component's."""
    return [
        f"{node.name} runs nothing with the roles {node.roles}: a component needs its layer's role (core, ric, ran, "
        "ue), and also its type (cu, du, upf...) with force_type_scheduling"
        for node in nodes
        if not node.can_run
    ]


def _shorten(nodes: list[PlannedNode], metamodel: MetaModel) -> None:
    """Name a whole layer a node can run, such as "every core component (10)", rather than each of its components."""
    layers = {layer: list(components(metamodel, layer)) for layer in HELM_LAYERS}
    for node in nodes:
        for layer, names in layers.items():
            if len(names) > 3 and set(names) <= set(node.can_run):  # noqa: PLR2004 - a few names read well
                node.can_run = [f"every {layer} component ({len(names)})"] + [n for n in node.can_run if n not in names]


def scheduled(metamodel: MetaModel, model: DeploymentModel) -> Iterable[tuple[str, str, str, Any]]:
    """The components Kubernetes schedules: (layer, name, type, deployment entry)."""
    for layer in HELM_LAYERS:
        deployed = components(model, layer)
        for name, component in components(metamodel, layer).items():
            yield layer, name, str(component.type), deployed[name]
    for name, ue in metamodel.ues.items():
        if ue.type is UEType.CONTAINERIZED:
            yield "ues", name, str(ue.type), model.ues[name]


def _flavor(model: DeploymentModel, node: str) -> str | None:
    """The VM flavor a BI provisioner would create for ``node``, merged as IFRAN merges it."""
    params = _provisioning_params(model, node)
    return getattr(params, "flavor", None) if params is not None else None


def _merged_params(model: DeploymentModel, node: str) -> tuple[type[BaseModel], dict[str, Any]] | None:
    """A node's provisioner parameter model, and its parameters merged as IFRAN merges them: the global ones, its
    provisioner's, then its own; None for a machine that already exists.
    """  # noqa: D205
    resource = model.nodes[node]
    provisioner = model.provisioners.get(resource.provisioner or "")
    if provisioner is None:
        return None
    merged = (
        model.params.provisioning
        | provisioner.params.model_dump(mode="json", exclude_unset=True)
        | resource.provisioning_params
    )
    return type(provisioner.params), merged


def _provisioning_params(model: DeploymentModel, node: str) -> Any:
    """A node's provisioner parameters, as IFRAN resolves them, defaults included."""
    found = _merged_params(model, node)
    if found is None:
        return None
    try:
        return found[0].model_validate(found[1])
    except ValidationError:
        return None  # reported by _own_checks


def _settings(model: DeploymentModel, node: str) -> dict[str, Any] | None:
    """What a node's provisioner will use, defaults included (IFRAN's saved model leaves defaults out)."""
    params = _provisioning_params(model, node)
    if params is None:
        return None
    return {
        key: "<hidden>" if SECRET.search(key) and value is not None else value
        for key, value in params.model_dump(mode="json").items()
    }


def _unknown_params(model: DeploymentModel, raw: dict[str, Any]) -> list[str]:
    """Provisioner parameters, as written, that IFRAN does not know: it drops or ignores them without a word."""
    written: dict[str | None, set[str]] = defaultdict(set)  # by provisioner
    for name, provisioner in (raw.get("provisioners") or {}).items():
        written[name] |= set((provisioner or {}).get("params") or {})
    for node in (raw.get("nodes") or {}).values():
        written[(node or {}).get("provisioner")] |= set((node or {}).get("provisioning_params") or {})
    shared = set(((raw.get("params") or {}).get("provisioning")) or {})
    warnings, every = [], set()
    for name, provisioner in model.provisioners.items():
        known = type(provisioner.params).model_fields
        every |= set(known)
        unknown = sorted(written[name] - set(known))
        if unknown:
            warnings.append(f"provisioner {name}: IFRAN ignores the parameters {unknown}; it reads {', '.join(known)}")
    if shared - every:
        warnings.append(f"params.provisioning: no provisioner reads {sorted(shared - every)}")
    return warnings


def _own_checks(metamodel: MetaModel, model: DeploymentModel, nodes: list[PlannedNode]) -> tuple[list[str], list[str]]:
    """What IFRAN only checks while deploying, or not at all."""
    problems, warnings = [], []
    problems += _provisioners(model)
    master = model.params.k8s.master_node
    if master is not None and master not in model.nodes:
        problems.append(f"params.k8s.master_node: {master!r} is not a node; nodes: {sorted(model.nodes)}")
    ran = metamodel.ran.components
    problems += _same("gNBs, CUs and CU-CPs", {n: c.config.gnbId for n, c in ran.items() if c.type in N2}, "gnbId")
    dus_by_cu: dict[str, dict[str, Any]] = defaultdict(dict)
    for name, component in ran.items():
        if component.type is RANComponentType.DU:
            dus_by_cu[str(component.config.cu_cp)][name] = component.config  # type: ignore[union-attr]
    for cu, dus in dus_by_cu.items():
        problems += _same(f"DUs of {cu}", {n: config.gnbDuId for n, config in dus.items()}, "gnbDuId")
        problems += _same(f"DUs of {cu}", {n: config.nrCellId for n, config in dus.items()}, "nrCellId")
    cells = {name: component.config.physicalCellId for name, component in ran.items() if component.type in CELLS}  # type: ignore[union-attr]
    warnings += _same("cells", cells, "physicalCellId")
    supis = {name: ue.config.supi for name, ue in metamodel.ues.items()}
    problems += _same("UEs", supis, "supi")
    for name, component in ran.items():
        if component.type in CELLS:
            tdd_problems, tdd_warnings = _tdd(name, component.config.radioConfiguration)  # type: ignore[union-attr]
            problems += tdd_problems
            warnings += tdd_warnings
    zmq_problems, zmq_warnings = _ocudu_zmq(metamodel, model, nodes)
    problems += zmq_problems
    warnings += zmq_warnings + _unused_ric(metamodel)
    warnings += _unserved_slices(metamodel, model) + _overlapping_dnns(metamodel) + _shared_guamis(metamodel)
    return problems, warnings


def _served(config: Any, only: tuple[str, ...] = ()) -> dict[str, set[str]]:
    """The slices a component's config lists, by field (``plmnList.snssaiList``...), restricted slices left out.

    A field repeated in a list (one entry per PLMN or tracking area) serves the slices of any of its entries. With
    ``only``, just the fields under these top-level keys.
    """
    served: dict[str, set[str]] = defaultdict(set)

    def walk(value: Any, path: str) -> None:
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


def _unserved_slices(metamodel: MetaModel, model: DeploymentModel) -> list[str]:
    """Each UE slice that a component on its path does not list: the UE is then rejected when it registers.

    Every slice list of IFRAN's models defaults to ["internet"], so a new slice must be added to the gNB (and the
    CU-CP of a DU), every AMF, an SMF and one of its UPFs, and the NSSF fields the core reads.
    """
    core = components(metamodel, "core")
    ran = metamodel.ran.components
    by_type: dict[str, dict[str, Any]] = defaultdict(dict)
    for name, component in core.items():
        by_type[str(component.type)][name] = component.config
    # Open5GS's NSSF reads nsiInfoList only; OAI's and free5GC's also read taInfoList and amfInfoList.
    nssf_fields = ("nsiInfoList",) if str(model.core.implementation) == "open5gs" else ()
    warnings = []
    for ue_name, ue in metamodel.ues.items():
        cells = list(ue.config.gnbs)
        cells += [str(cu) for c in cells if c in ran and (cu := getattr(ran[c].config, "cu_cp", None))]
        for slice_name in dict.fromkeys(s.snssai for s in ue.config.subscriptions):
            gaps = [
                f"{name} ({field})"
                for name, config in [*((c, ran[c].config) for c in cells if c in ran), *by_type["amf"].items()]
                for field, names in _served(config).items()
                if slice_name not in names
            ]
            gaps += [
                f"{name} ({field})"
                for name, config in by_type["nssf"].items()
                for field, names in _served(config, nssf_fields).items()
                if slice_name not in names
            ]
            smfs = {name: config for name, config in by_type["smf"].items() if slice_name in config.snssaiList}
            if not smfs:
                gaps.append(f"every SMF ({', '.join(by_type['smf'])}: snssaiList)")
            elif not any(
                slice_name in core[upf].config.snssaiList for c in smfs.values() for upf in c.upfs if upf in core
            ):
                gaps.append(f"the UPFs of {', '.join(smfs)} (snssaiList)")
            if gaps:
                warnings.append(
                    f"UE {ue_name} subscribes to slice {slice_name!r}, which these do not serve, so it cannot "
                    f"register or get a session: {', '.join(gaps)}. Every slice list defaults to [internet]: add "
                    f"{slice_name} to each"
                )
    return warnings


def _overlapping_dnns(metamodel: MetaModel) -> list[str]:
    """DNNs whose UE address pools overlap: every DNN's ipv4Network defaults to 11.1.1.0/24."""
    pools = [(f"{s}/{d}", dnn.ipv4Network) for s, sl in metamodel.slices.items() for d, dnn in sl.dnns.items()]
    return [
        f"DNNs {a} and {b} share UE addresses ({net_a}, {net_b}): give each its own ipv4Network, such as 11.1.2.0/24"
        for i, (a, net_a) in enumerate(pools)
        for b, net_b in pools[i + 1 :]
        if net_a.overlaps(net_b)
    ]


def _shared_guamis(metamodel: MetaModel) -> list[str]:
    """AMFs with the same identity (GUAMI): each AMF gets IFRAN's default one unless guamiList says otherwise."""
    guamis: dict[tuple[Any, ...], list[str]] = defaultdict(list)
    for name, component in components(metamodel, "core").items():
        for guami in getattr(component.config, "guamiList", None) or []:
            key = (str(guami.plmnId.plmnId), guami.amfRegionId, guami.amfSetId, guami.amfPointer)
            guamis[key].append(name)
    return [
        f"AMFs {', '.join(names)} share the GUAMI (region {key[1]}, set {key[2]}, pointer {key[3]}): give each its own "
        "config.guamiList"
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


def _tdd(name: str, radio: Any) -> tuple[list[str], list[str]]:
    """A TDD pattern that fits its period: whole slots, at most 14 symbols in the special slot, downlink and uplink.

    IFRAN passes the pattern to OAI and OCUDU as written; one that does not fit fails when the gNB or DU starts.
    """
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


def _radio(radio: Any) -> str:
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


def _provisioners(model: DeploymentModel) -> list[str]:
    """IFRAN's own check of each machine's provisioner, which it otherwise runs when provisioning it."""
    problems = []
    resources = {**model.nodes, **model.rus}
    resources |= {name: ue for name, ue in model.ues.items() if isinstance(ue, ProvisionableUE)}
    for name, resource in resources.items():
        if resource.is_provisioned:
            continue
        try:
            provisioner = resolve_provisioner(name, resource, model.provisioners)  # type: ignore[arg-type]
            type(provisioner.params).model_validate(
                model.params.provisioning
                | provisioner.params.model_dump(mode="json", exclude_unset=True)
                | resource.provisioning_params
            )
        except (ReferenceNotFoundError, ValidationError, ValueError, TypeError) as exc:
            problems.append(f"{name}: {_error(exc)}")
    return problems


def _same(what: str, values: dict[str, Any], field: str) -> list[str]:
    """One line for each ``field`` value shared by several of ``what``."""
    counts = Counter(values.values())
    return [
        f"{what} must differ in {field}: {', '.join(n for n, v in values.items() if v == value)} share {value}"
        for value, count in counts.items()
        if count > 1
    ]


def _ocudu_zmq(metamodel: MetaModel, model: DeploymentModel, nodes: list[PlannedNode]) -> tuple[list[str], list[str]]:
    """OCUDU with a simulated RU (ZMQ): IFRAN gives each gNB or DU a single UE address, and ZMQ needs CPU cores."""
    problems, warnings = [], []
    for name, component in metamodel.ran.components.items():
        if component.type not in CELLS or str(model.ran.components[name].implementation) != "ocudu":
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


def _unused_ric(metamodel: MetaModel) -> list[str]:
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


def _components(metamodel: MetaModel, model: DeploymentModel) -> list[PlannedComponent]:
    """Each component, its implementation and what it references."""
    listed = []
    for layer in HELM_LAYERS:
        deployed = components(model, layer)
        for name, component in components(metamodel, layer).items():
            listed.append(
                PlannedComponent(
                    name=name,
                    layer=layer,
                    type=str(component.type),
                    implementation=str(deployed[name].implementation),
                    connects_to=_references(component.config),
                    radio=_radio(component.config.radioConfiguration) if component.type in CELLS else None,  # type: ignore[union-attr]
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


def _error(exc: BaseException) -> str:
    """An exception as one line: pydantic's errors with their paths, others as IFRAN wrote them."""
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in e['loc']) or '(top)'}: {e['msg']}" for e in exc.errors(include_url=False)
        )
    return str(exc) or type(exc).__name__


def blocked_changes(old: MetaModel, new: MetaModel, model: DeploymentModel) -> dict[str, list[str]]:
    """What a new metamodel would change in installed components, by layer: IFRAN cannot update an installed
    component, so its layer must be removed first. New components, and changes to components not installed, are free.
    """  # noqa: D205
    installed: dict[str, set[str]] = {
        layer: {name for name, entry in components(model, layer).items() if entry.is_installed} for layer in HELM_LAYERS
    }
    installed["ues"] = {name for name, ue in model.ues.items() if getattr(ue, "is_installed", False)}
    blocked: dict[str, list[str]] = defaultdict(list)
    for layer in (*HELM_LAYERS, "ues"):
        before = old.ues if layer == "ues" else components(old, layer)
        after = new.ues if layer == "ues" else components(new, layer)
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
