"""IFRAN's tools: each public method of ``IfranTools`` is one tool; its docstring is what the agent reads.

Each action builds an IFRAN manager from the server's two models, as a notebook does, and saves what it changed.
"""

import asyncio
import logging
import re
import traceback
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from importlib.resources import files
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar, cast

import yaml
from ifran.deployment import (
    BaseManagement,
    CoreManagement,
    K8SManagement,
    MiscellaneousManagement,
    ProvisioningManagement,
    RANManagement,
    RICManagement,
    UEManagement,
)
from ifran.models.deployment import DeploymentModel
from ifran.models.k8s import K8SStatus
from ifran.models.provisioning import ProvisionableUE, UEConnectionStatus
from ifran.utils.provisioning import (
    get_provisionable_resources,
    run_parallel_provisioning_action,
    run_parallel_reservation_action,
)
from ifran.utils.utils import deep_merge
from mcp.server.mcpserver.exceptions import ToolError
from metamodel_3gpp.models.metamodel import MetaModel
from metamodel_3gpp.models.ue import UEType
from pydantic import BaseModel, ConfigDict, Field

from ifran_mcp import credentials, fronthaul, networks
from ifran_mcp.actions import ActionRunner, archive_with_time, why_it_failed, write_atomically
from ifran_mcp.pods import SETTLE_SECONDS, failing_pods
from ifran_mcp.results import Action, ActionList, Component, Logs, NetworkCheck, Node, Status
from ifran_mcp.serving import Cursor, WaitSeconds, log_lines, next_cursor, read_cursor

log = logging.getLogger(__name__)

LAYERS = ("kubernetes", "core", "ric", "ran", "ues")  # in the order they are deployed
Layer = Literal["network", "kubernetes", "core", "ric", "ran", "ues"]
HelmLayer = Literal["core", "ric", "ran", "ues"]
MANAGERS: dict[str, type[BaseManagement]] = {
    "kubernetes": K8SManagement,
    "core": CoreManagement,
    "ric": RICManagement,
    "ran": RANManagement,
    "ues": UEManagement,
}
MODELS = ("metamodel", "deployment_model")
MAX_PING_SECONDS = 300  # one action runs at a time: a ping must not hold the others for long
MAX_OUTPUT = 20_000  # characters of a command's output kept for each machine
UENames = Annotated[list[str] | None, Field(default=None, description="The UEs to act on; all of them when not given")]
MetamodelYAML = Annotated[str, Field(description="The metamodel (YAML): what the network is")]
DeploymentModelYAML = Annotated[str, Field(description="The deployment model (YAML): how and where it is deployed")]
Manager = TypeVar("Manager", bound=BaseManagement)
NO_NETWORK = (
    "No network yet: read ifran://guide/networks, write a metamodel and a deployment model, check them with "
    "ifran_check_network, then make them the network with ifran_new_network"
)


class PingOptions(BaseModel):
    """Options of ping that a UE's ping may set."""

    model_config = ConfigDict(extra="forbid")

    interval: float | None = Field(
        default=None, ge=0.01, le=10, description="Seconds between requests, 1 by default; below 0.2 may need root"
    )
    size: int | None = Field(default=None, ge=0, le=65507, description="Bytes of data in each request, 56 by default")
    timeout: int | None = Field(default=None, ge=1, le=60, description="Seconds to wait for a reply")
    ttl: int | None = Field(default=None, ge=1, le=255, description="Time to live of the packets")
    tos: int | None = Field(default=None, ge=0, le=255, description="Type of service: 4 times the DSCP value")
    quiet: bool = Field(default=False, description="Only the summary: loss, and min, average, max round-trip time")

    def arguments(self) -> list[str]:
        """The options as ping takes them on its command line."""
        flags = {"interval": "-i", "size": "-s", "timeout": "-W", "ttl": "-t", "tos": "-Q"}
        arguments = ["-q"] if self.quiet else []
        for name, value in self.model_dump(exclude_none=True, exclude={"quiet"}).items():
            arguments += [flags[name], str(value)]
        return arguments


class IfranTools:
    """IFRAN's actions, served to an AI agent: one deployment, one action at a time."""

    def __init__(
        self,
        metamodel: MetaModel | None,
        deployment_model: DeploymentModel | None,
        deployment_model_file: str | Path,
        metamodel_file: str | Path | None = None,
    ) -> None:
        """Serve these models (or none yet), saved to these files; actions are recorded next to them."""
        if (metamodel is None) != (deployment_model is None):
            raise ValueError("Give both the metamodel and the deployment model, or neither for no network yet")
        self._metamodel = metamodel.model_copy(deep=True) if metamodel else None
        self._deployment_model = deployment_model.model_copy(deep=True) if deployment_model else None
        self.deployment_model_file = Path(deployment_model_file)
        self.metamodel_file = Path(metamodel_file or self.deployment_model_file.with_name("metamodel.yaml"))
        self.actions = ActionRunner("ifran", self.deployment_model_file.with_name("ifran_actions.jsonl"))
        # When this server last read or wrote the files: older files do not replace the models.
        self._times_read = self._file_times()

    @classmethod
    def from_files(cls, metamodel_file: str | Path, deployment_model_file: str | Path) -> "IfranTools":
        """Serve the models saved in these files (YAML); when neither file exists yet, there is no network yet."""
        exists = [Path(metamodel_file).exists(), Path(deployment_model_file).exists()]
        if not any(exists):
            return cls(None, None, deployment_model_file, metamodel_file)
        if not all(exists):
            missing = metamodel_file if not exists[0] else deployment_model_file
            raise FileNotFoundError(f"{missing} does not exist: give both files, or neither for no network yet")
        return cls(
            MetaModel.from_yaml_file(str(metamodel_file)),
            networks.read_deployment_model(Path(deployment_model_file)),
            deployment_model_file,
            metamodel_file,
        )

    @property
    def metamodel(self) -> MetaModel:
        """The network's metamodel; with no network yet, the agent is told how to write one."""
        self._reload_if_changed()
        if self._metamodel is None:
            raise ToolError(NO_NETWORK)
        return self._metamodel

    @property
    def deployment_model(self) -> DeploymentModel:
        """The network's deployment model, as the last action left it."""
        self._reload_if_changed()
        if self._deployment_model is None:
            raise ToolError(NO_NETWORK)
        return self._deployment_model

    # Context, served as a resource.

    def deployment(self) -> dict[str, Any]:
        """The merged metamodel and deployment model, with credentials hidden."""
        self._reload_if_changed()
        if self._metamodel is None:
            return {"network": None, "next": NO_NETWORK}
        merged = self._build_manager(BaseManagement).output_merged()
        return credentials.hide_secrets(merged)

    def guide(self) -> str:
        """How to write a network for IFRAN: the two models, their references, placement, rules per implementation."""
        return files("ifran_mcp").joinpath("networks.md").read_text(encoding="utf-8")

    def benetel_example(self) -> str:
        """A whole network on a Benetel RU of R2Lab: its metamodel and its deployment model, as two YAML documents."""
        texts = [(fronthaul.FILES / f"{name}.yaml").read_text(encoding="utf-8") for name in MODELS]
        return "---\n".join(f"# {name}\n{text}" for name, text in zip(MODELS, texts, strict=True))

    # Tools that only read.

    def get_status(self) -> Status:
        """The state of the deployment: nodes, Kubernetes, and each component, UE and RU.

        It is IFRAN's record of what it deployed, updated when each action ends, not a look at the pods: installed
        says that the component was deployed, not that it still runs. ifran_get_logs reads the pods. next says what to
        do now to bring the network up, in the right order, also when there is no network yet.
        """
        self._reload_if_changed()
        if self._deployment_model is None:
            return Status(master_node=None, nodes=[], components=[], running_action=None, next=NO_NETWORK)
        model = self.deployment_model
        nodes = [
            Node(
                name=name,
                roles=[str(role) for role in node.roles],
                provisioned=node.is_provisioned,
                provisioner=node.provisioner,
                kubernetes=str(node.k8s_status),
                address=node.ssh_info.hostname if node.ssh_info else None,
            )
            for name, node in model.nodes.items()
        ]
        components = [
            Component(name=name, layer=layer, type=str(component.type), state=_install_state(component.is_installed))
            for layer in ("core", "ric", "ran")
            for name, component in networks.layer_components(model, layer).items()
        ]
        for name, ue in model.ues.items():
            state = str(ue.connection_status) if isinstance(ue, ProvisionableUE) else _install_state(ue.is_installed)
            components.append(Component(name=name, layer="ues", type=str(ue.type), state=state))
        components += [
            Component(
                name=name, layer="rus", type="real", state="provisioned" if ru.is_provisioned else "not_provisioned"
            )
            for name, ru in model.rus.items()
        ]
        running = self.actions.running()
        return Status(
            master_node=model.params.k8s.master_node,
            nodes=nodes,
            components=components,
            running_action=running.action if running else None,
            next=f"ifran_get_actions(action={running.action!r}, wait_seconds=100)" if running else self._next_step(),
        )

    async def get_logs(
        self,
        layer: Annotated[HelmLayer, Field(description="The layer of the component")],
        component: Annotated[str, Field(description="The component's name, as ifran_get_status gives it")],
        *,
        lines: Annotated[int, Field(ge=1, le=1000, description="Lines per container in a page")] = 100,
        since_minutes: Annotated[int, Field(ge=1, le=1440, description="Only lines from the last minutes")] = 60,
        contains: Annotated[str, Field(description="Only the lines that contain this text, case ignored")] = "",
        cursor: Cursor = None,
    ) -> Logs:
        """The last log lines of one installed component, for each of its containers; next_cursor gives older ones.

        It reads the current pods from Kubernetes, and leaves out terminal colors and blank lines. To search across
        pods or back in time, NADOR's nador_search_logs reads Loki, when NADOR monitors the network.
        """
        known = self._helm_component_names(layer)
        if component not in known:
            raise ToolError(f"No {layer} component {component!r}; {layer} components: {sorted(known)}")
        manager: Any = self._build_manager(MANAGERS[layer])  # a HelmManagement: core, RIC, RAN or UEs
        try:
            logs = await manager.get_logs(
                components=[component], since_seconds=since_minutes * 60, flatten=False, quiet=True
            )
        except Exception as exc:  # IFRAN's error says why (not installed, unreachable node...)
            raise ToolError(f"Could not read the logs of {component}: {exc}") from exc
        containers = logs.get(component, {}) if isinstance(logs, dict) else {}
        already_read = read_cursor(cursor)  # lines returned by the earlier pages, counted from the newest
        page, most_lines = {}, 0
        for container, log in containers.items():
            matching = [line for line in log_lines(log) if contains.lower() in line.lower()]
            most_lines = max(most_lines, len(matching))
            end = max(0, len(matching) - already_read)
            page[container] = "\n".join(matching[max(0, end - lines) : end])
        return Logs(
            layer=layer,
            component=component,
            since_minutes=since_minutes,
            containers=page,
            next_cursor=next_cursor(already_read, lines, most_lines),
        )

    async def get_actions(
        self,
        action: Annotated[str | None, Field(description="An action handle, from the tool that started it")] = None,
        cursor: Cursor = None,
        wait_seconds: WaitSeconds = 0,
    ) -> ActionList:
        """An action's state (running, done or failed, how long it took, why it failed), or all actions, newest first.

        Actions take minutes: call it with the action's handle and wait_seconds (such as 100) until it is done or
        failed, rather than calling it again and again.
        """
        return await self.actions.get_actions(action, cursor, wait_seconds)

    def check_network(self, metamodel: MetamodelYAML, deployment_model: DeploymentModelYAML) -> NetworkCheck:
        """Check a network before creating it: IFRAN's own checks of every layer, without creating anything.

        It parses both models as IFRAN does, resolves every reference between components as IFRAN does when deploying
        each layer, and checks what IFRAN only meets while deploying: provisioners, node roles for each component,
        identities that must differ. It answers with the problems to fix, warnings, and a summary of the network.
        Read ifran://guide/networks first.
        """
        return networks.check_yaml(metamodel, deployment_model)[0]

    # Tools that act on the network: each starts an action and returns its handle at once. They are async so that
    # they run in the server's event loop, where the action keeps running after the tool returns.

    async def new_network(self, metamodel: MetamodelYAML, deployment_model: DeploymentModelYAML) -> Action:
        """Make these two models the server's network, once ifran_check_network finds no problem in them.

        Only while nothing of the current network is provisioned or deployed. The files of the previous network, if
        any, are kept with the time as a suffix. Then ifran_deploy(layer="network") brings the new network up.
        """
        up = self._parts_still_up()
        if up:
            raise ToolError(
                f"The current network is still up ({'; '.join(up)}): ifran_remove(layer='network'), then "
                "ifran_unprovision its machines, before a new network"
            )
        result, parsed_metamodel, parsed_deployment = networks.check_yaml(metamodel, deployment_model)
        if not result.ok or parsed_metamodel is None or parsed_deployment is None:
            raise ToolError("ifran_check_network finds problems: " + "; ".join(result.problems))
        layers: tuple[HelmLayer, ...] = ("core", "ric", "ran", "ues")
        installed = [
            name
            for layer in layers
            for name, entry in self._layer_entries(layer, parsed_deployment).items()
            if entry.is_installed
        ]
        if installed:
            raise ToolError(f"A new network has nothing installed yet; is_installed is true for {installed}")

        async def work() -> dict[str, str]:
            """Keep the previous files, then save the new network."""
            kept = archive_with_time([self.metamodel_file, self.deployment_model_file])
            # As a notebook's first manager does: every component of the metamodel gets its deployment entry.
            model = networks.run_ansible_next_to(parsed_deployment, self.deployment_model_file)
            base = BaseManagement(metamodel=parsed_metamodel, deployment_model=model)
            fronthaul.use_chart(base.metamodel, base.deployment_model)
            self._save_models(base.metamodel, base.deployment_model)
            output = {"metamodel": str(self.metamodel_file), "deployment_model": str(self.deployment_model_file)}
            if kept:
                output["previous"] = ", ".join(kept)
            if result.warnings:
                output["warnings"] = "; ".join(result.warnings)
            return output

        return await self.actions.run("new_network", {}, work)

    async def update_network(self, metamodel: MetamodelYAML) -> Action:
        """Change the network's metamodel, keeping its machines, its cluster and what is installed.

        New components, and changes to components not installed, are accepted: ifran_deploy then installs only what is
        not installed yet, such as a new UE, gNB or SMF in a layer that runs. An installed component cannot change
        (nor slices or RUs it uses): the answer says which layers to remove first. The metamodel is checked as
        ifran_check_network does, against the current deployment model; the previous file is kept with the time.
        """
        current = self.deployment_model
        result, parsed, _ = networks.check_yaml(metamodel, current.to_yaml())
        if not result.ok or parsed is None:
            raise ToolError("ifran_check_network finds problems: " + "; ".join(result.problems))
        blocked = networks.blocked_changes(self.metamodel, parsed, current)
        if blocked:
            reasons = "; ".join(reason for reasons in blocked.values() for reason in reasons)
            removes = ", then ".join(f"ifran_remove(layer={layer!r})" for layer in reversed(LAYERS) if layer in blocked)
            raise ToolError(f"Installed components would change ({reasons}): {removes} first")
        phones = networks.phones_to_configure_again(self.metamodel, parsed)

        async def work() -> dict[str, str]:
            """Keep the previous files, then save the new metamodel."""
            kept = archive_with_time([self.metamodel_file, self.deployment_model_file])
            base = BaseManagement(metamodel=parsed, deployment_model=current)
            fronthaul.use_chart(base.metamodel, base.deployment_model)
            for name in phones:
                base.deployment_model.ues[name].connection_status = UEConnectionStatus.NOT_CONFIGURED  # type: ignore[union-attr]
            self._save_models(base.metamodel, base.deployment_model)
            output = {"metamodel": str(self.metamodel_file), "previous": ", ".join(kept)}
            if phones:
                output["next"] = (
                    f"their settings changed: ifran_manage_ues configure, then connect, {', '.join(phones)}"
                )
            if result.warnings:
                output["warnings"] = "; ".join(result.warnings)
            return output

        return await self.actions.run("update_network", {}, work)

    async def deploy(
        self, layer: Annotated[Layer, Field(description="network for every layer not deployed yet, in order")]
    ) -> Action:
        """Deploy the network, or a layer: the Kubernetes cluster, the core, the RIC, the RAN or the containerized UEs.

        Layers are deployed in this order. network first provisions the machines that are not yet (nodes, RUs, COTS
        UEs), then deploys, in this order, every layer with something not deployed. COTS UEs are not deployed but
        configured and connected (ifran_manage_ues). A layer whose pods do not stay up fails, with their names.
        """
        return self._deploy_or_remove("deploy", layer, ("provision", *LAYERS) if layer == "network" else LAYERS)

    async def remove(
        self, layer: Annotated[Layer, Field(description="network for every deployed layer, in reverse order")]
    ) -> Action:
        """Remove the network, or a layer: the containerized UEs, the RAN, the RIC, the core or the Kubernetes cluster.

        Layers are removed in this order, the reverse of deploy; network removes every deployed layer.
        """
        return self._deploy_or_remove("remove", layer, tuple(reversed(LAYERS)))

    async def manage_ues(
        self,
        operation: Annotated[
            Literal["configure", "connect", "disconnect"], Field(description="configure comes before connect")
        ],
        ues: UENames = None,
    ) -> Action:
        """Configure, connect or disconnect COTS UEs (phones, modems), through their provisioner.

        configure always sends the UE's settings (slices, DNNs) again; a UE that was connected must connect again after.
        """
        cots = [name for name, ue in self.metamodel.ues.items() if ue.type is UEType.COTS]
        if not cots:
            raise ToolError("No COTS UEs here: containerized UEs are deployed with ifran_deploy(layer='ues')")
        _refuse_unknown(ues, cots, "COTS UE")
        phones: dict[str, Any] = {name: self.deployment_model.ues[name] for name in ues or cots}
        not_ready = [name for name, ue in phones.items() if not ue.is_provisioned]
        if not_ready:
            raise ToolError(f"Not provisioned: {', '.join(not_ready)}: ifran_provision first")
        unset = [n for n, ue in phones.items() if ue.connection_status is UEConnectionStatus.NOT_CONFIGURED]
        if operation == "connect" and unset:
            raise ToolError(f"Not configured: {', '.join(unset)}: ifran_manage_ues(operation='configure') first")
        before = {name: str(ue.connection_status) for name, ue in phones.items()}

        async def run(manager: UEManagement) -> dict[str, str]:
            """Run the operation on the UEs, and say which ones IFRAN left as they were."""
            if operation == "configure":  # forced, or IFRAN skips a UE configured before, with its old settings
                await manager.configure(ues=ues, quiet=True, force=True)
                return dict.fromkeys(phones, "configured")
            await (manager.connect if operation == "connect" else manager.disconnect)(ues=ues, quiet=True)
            after = {name: str(manager.deployment_model.ues[name].connection_status) for name in phones}  # type: ignore[union-attr]
            return {
                n: state if state != before[n] else f"{state} already, left as it was" for n, state in after.items()
            }

        return self._start_action("manage_ues", {"operation": operation, "ues": ues}, UEManagement, run)

    async def manage_subscribers(
        self,
        operation: Annotated[Literal["register", "unregister"], Field(description="Add or remove the UEs")],
        ues: UENames = None,
    ) -> Action:
        """Register UEs as subscribers in the core database, or unregister them.

        Deploying the core already registers every UE of the metamodel.
        """
        _refuse_unknown(ues, list(self.metamodel.ues), "UE")

        async def run(manager: CoreManagement) -> None:
            """Register or unregister the UEs."""
            step = manager.register_ues if operation == "register" else manager.unregister_ues
            await step(ues=ues, quiet=True)

        return self._start_action("manage_subscribers", {"operation": operation, "ues": ues}, CoreManagement, run)

    async def configure(
        self,
        layer: Annotated[HelmLayer, Field(description="The layer of the components")],
        components: Annotated[
            dict[str, dict[str, Any]],
            Field(
                min_length=1,
                description="For each component, the deployment-model fields to set, such as "
                '{"gnb": {"extra_env_vars": {"LOG_LEVEL": "debug"}}}; nested fields are merged',
            ),
        ],
    ) -> Action:
        """Set deployment-model fields of components that are not installed; they apply when the layer is deployed.

        IFRAN checks each field against its models. A tool that needs settings in the network, such as NADOR's
        monitoring, says which ones; this tool applies them. To change installed components, remove the layer first.
        """
        known = self._helm_component_names(layer)
        unknown = sorted(set(components) - set(known))
        if unknown:
            raise ToolError(f"Unknown {layer} components: {unknown}; {layer} components: {sorted(known)}")
        deployed = self._layer_entries(layer)
        updated = {}
        for name, fields in components.items():
            current = deployed[name]
            if current.is_installed:
                raise ToolError(
                    f"{name} is installed: ifran_remove(layer={layer!r}) first, then configure and deploy it again"
                )
            try:
                updated[name] = type(current).model_validate(deep_merge(current, fields))
            except ValueError as exc:  # pydantic's ValidationError: an unknown field or a wrong value
                raise ToolError(f"Invalid settings for {name}: {exc}") from exc
            missing = _missing_files(updated[name])
            if missing:
                raise ToolError(f"{name}: these files do not exist on this machine: {missing}")

        async def run(manager: BaseManagement) -> None:
            """Put the updated components in the deployment model."""
            target = self._layer_entries(layer, manager.deployment_model)
            for name, component in updated.items():
                target[name] = component

        # Setting fields needs no reconciliation: the layer may be configured before what it depends on is deployed.
        return self._start_action("configure", {"layer": layer, "components": components}, BaseManagement, run)

    async def provision(
        self,
        operation: Annotated[
            Literal["reserve", "provision"], Field(description="provision also reserves what needs a reservation")
        ],
        resources: Annotated[
            list[str] | None,
            Field(default=None, description="The nodes, RUs and COTS UEs; all of them when not given"),
        ] = None,
    ) -> Action:
        """Reserve or provision machines (nodes, RUs, COTS UEs) through their provisioner: SLICES, R2Lab, POS...

        Machines are provisioned before Kubernetes is deployed on them. Already provisioned ones are left alone. When
        some fail, the error says why for each; the others are provisioned. A booking lasts reservation_period (two
        hours unless the provisioner's params say otherwise), and its times are in Paris time.
        """
        machines = self._provisionable_machines()
        _refuse_unknown(resources, list(machines), "provisionable resource")
        in_use = _r2lab_in_use(self.deployment_model)
        booked = [machine.provisioner for name, machine in machines.items() if name in (resources or machines)]
        if operation == "reserve" and in_use.keys() & set(booked):
            raise ToolError(
                "Not booked: IFRAN powers off everything in R2Lab after a booking, which would cut "
                f"{', '.join(name for names in in_use.values() for name in names)}. To extend a booking while they "
                "run, the user does it on R2Lab's website"
            )

        async def run(manager: ProvisioningManagement) -> None:
            """Reserve or provision the machines."""
            if operation == "reserve":
                _book_from_now(manager.deployment_model, always=True)
                await manager.reserve(resources=resources, quiet=True, retries=1)
            else:
                await provision_machines(manager, resources)

        return self._start_action(
            "provision", {"operation": operation, "resources": resources}, ProvisioningManagement, run
        )

    async def prepare_fronthaul(
        self, ru: Annotated[str, Field(description="An O-RAN 7.2 RU of the network, such as benetel2")]
    ) -> Action:
        """Prepare a Benetel RU and the machine of its gNB or DU: after Kubernetes, before the RAN.

        Ask the user first: it changes the machine's network and CPU settings, and reboots the RU, which takes minutes
        and cuts whoever else uses it. It runs the Ansible roles of IFRAN's examples/benetel: SR-IOV interfaces and
        their Kubernetes plugin, interrupts, CPU settings and PTP on the machine, then the RU's configuration, from
        miscellaneous.fronthaul in the deployment model and the cell's radio settings. Run it again after the cluster
        or the machine is deployed again, or after a change of these settings: the RAN is refused until then.
        """
        _refuse_unknown([ru], list(self.deployment_model.rus), "RU")

        async def run(manager: MiscellaneousManagement) -> dict[str, str]:
            """Prepare the machine, then the RU."""
            return await fronthaul.prepare(manager, ru)

        return self._start_action("prepare_fronthaul", {"ru": ru}, MiscellaneousManagement, run)

    async def unprovision(
        self,
        resources: Annotated[list[str], Field(min_length=1, description="The nodes, RUs and COTS UEs to release")],
    ) -> Action:
        """Unprovision machines: release them to their provisioner, which may erase them.

        Remove what runs on them first: ifran_remove(layer='network').
        """
        _refuse_unknown(resources, list(self._provisionable_machines()), "provisionable resource")

        async def run(manager: ProvisioningManagement) -> None:
            """Release the machines."""
            await manager.unprovision(resources=resources, quiet=True)
            fronthaul.forget_preparation(manager.deployment_model, resources)

        return self._start_action("unprovision", {"resources": resources}, ProvisioningManagement, run)

    async def ping(
        self,
        ues: Annotated[list[str], Field(min_length=1, description="The UEs to ping from")],
        destination: Annotated[
            str,
            Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.:-]*$", max_length=253, description="The address or name to ping"),
        ],
        interface: Annotated[
            str | None,
            Field(
                pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
                max_length=15,
                description="Only to choose among a UE's several sessions: the interface to ping through, such as "
                "oaitun_ue1; found on each UE when not given",
            ),
        ] = None,
        count: Annotated[int, Field(ge=1, le=1000, description="Echo requests to send, one a second by default")] = 5,
        options: Annotated[PingOptions | None, Field(description="ping's own options")] = None,
    ) -> Action:
        """Ping an address from UEs, through their 5G session: containerized UEs in their pod, COTS ones over SSH.

        Each UE pings through the interface that has an address of its DNN, so the ping crosses the 5G network.
        ifran_get_actions gives what ping printed on each UE, or says that it failed there.
        """
        over_ssh, in_pods = self._command_targets("ues", ues)
        chosen = options or PingOptions()
        if count * (chosen.interval or 1) > MAX_PING_SECONDS:
            raise ToolError(f"This ping would last over {MAX_PING_SECONDS} s: lower count or options.interval")

        async def run(base: BaseManagement) -> dict[str, str]:
            """Ping from every UE; one that fails does not hide the others."""

            async def ping_from(ue: str) -> str:
                """What ping printed on this UE, or why it failed: unreachable, no such interface, no reply..."""
                pods: dict[HelmLayer, list[str]] = {layer: [ue] for layer, names in in_pods.items() if ue in names}

                async def on_ue(*command: str) -> str:
                    """What the command printed on this UE."""
                    return (await _run_on(base, list(command), [ue] if ue in over_ssh else [], pods, retries=1))[ue]

                try:
                    through = interface or _session_interface(
                        await on_ue("ip", "-o", "-4", "addr"), networks.ue_address_pools(base.metamodel, ue)
                    )
                    return await on_ue("ping", "-I", through, "-c", str(count), *chosen.arguments(), destination)
                except Exception as exc:  # IFRAN's error has what Ansible or ping printed
                    return f"failed: {why_it_failed(exc)}"

            return dict(zip(ues, await asyncio.gather(*map(ping_from, ues)), strict=True))

        arguments = {"ues": ues, "destination": destination, "interface": interface, "count": count}
        arguments["options"] = chosen.model_dump(exclude_defaults=True)
        return self._start_action("ping", arguments, BaseManagement, run)

    async def run_command(
        self,
        target: Annotated[
            Literal["nodes", "ues", "rus", "components"],
            Field(
                description="Nodes or RUs (over SSH); UEs: COTS ones over SSH, containerized ones in their pod (a "
                "ping from the UE); components: installed core, RIC or RAN components, in their pod"
            ),
        ],
        names: Annotated[list[str], Field(min_length=1, description="The machines, UEs or components to run it on")],
        command: Annotated[
            list[str], Field(min_length=1, description='The program and its arguments, such as ["ip", "addr"]')
        ],
        sudo: Annotated[bool, Field(description="Run it as root (over SSH only)")] = False,
    ) -> Action:
        """Run a command on machines over SSH, or in the pods of UEs and components, not through a shell.

        As IFRAN's run_node_command, run_ue_command, run_ru_command (SSH) and each layer's run_command (pods).
        ifran_get_actions gives what each printed. A command can change anything there: this tool is only served
        with --allow-commands.
        """
        over_ssh, in_pods = self._command_targets(target, names)

        async def run(base: BaseManagement) -> dict[str, str]:
            """Run the command on every target."""
            return await _run_on(base, command, over_ssh, in_pods, sudo=sudo)

        arguments = {"target": target, "names": names, "command": command, "sudo": sudo}
        return self._start_action("run_command", arguments, BaseManagement, run)

    # Helpers.

    def _command_targets(self, target: str, names: list[str]) -> tuple[list[str], dict[HelmLayer, list[str]]]:
        """Where run_command runs: the names reached over SSH, and the installed ones in pods, by layer."""
        model = self.deployment_model
        if target == "nodes":
            _refuse_unknown(names, list(model.nodes), "node")
            return names, {}
        if target == "rus":
            _refuse_unknown(names, list(model.rus), "RU")
            return names, {}
        in_pods: dict[HelmLayer, list[str]] = defaultdict(list)
        if target == "ues":
            _refuse_unknown(names, list(model.ues), "UE")
            over_ssh = [name for name in names if isinstance(model.ues[name], ProvisionableUE)]
            in_pods["ues"] = [name for name in names if name not in over_ssh]
        else:
            layers: tuple[HelmLayer, ...] = ("core", "ric", "ran")
            layer_of: dict[str, HelmLayer] = {name: layer for layer in layers for name in self._layer_entries(layer)}
            _refuse_unknown(names, list(layer_of), "component")
            over_ssh = []
            for name in names:
                in_pods[layer_of[name]].append(name)
        not_installed = sorted(
            n for layer, ns in in_pods.items() for n in ns if not self._layer_entries(layer)[n].is_installed
        )
        if not_installed:
            raise ToolError(f"Not installed: {not_installed}; ifran_get_status gives the state of each")
        return over_ssh, in_pods

    def _file_times(self) -> tuple[int, int] | None:
        """The two files' modification times, or None while either does not exist."""
        paths = (self.metamodel_file, self.deployment_model_file)
        if not all(path.is_file() for path in paths):
            return None
        return paths[0].stat().st_mtime_ns, paths[1].stat().st_mtime_ns

    def _reload_if_changed(self) -> None:
        """Read the files again if they changed on disk, unless an action runs: it owns the models until it ends."""
        mtimes = self._file_times()
        if mtimes is None or mtimes == self._times_read or self.actions.running():
            return
        try:
            metamodel = MetaModel.from_yaml_file(str(self.metamodel_file))
            deployment_model = networks.read_deployment_model(self.deployment_model_file)
        except (ValueError, OSError, yaml.YAMLError) as exc:  # pydantic's ValidationError, a file being written
            raise ToolError(f"The network's files changed on disk and do not read: {exc}") from exc
        self._metamodel, self._deployment_model, self._times_read = metamodel, deployment_model, mtimes

    def _save_models(self, metamodel: MetaModel, deployment_model: DeploymentModel) -> None:
        """Make these models the network's, and write them to their files."""
        write_atomically(self.metamodel_file, metamodel.to_yaml())
        write_atomically(self.deployment_model_file, deployment_model.to_yaml())
        self._metamodel, self._deployment_model, self._times_read = metamodel, deployment_model, self._file_times()

    def _deploy_or_remove(self, operation: str, layer: str, order: tuple[str, ...]) -> Action:
        """Deploy or remove one layer, or, for the network, every layer it applies to, in ``order``, as one action."""
        layers = [name for name in order if self._layer_has_work(operation, name)] if layer == "network" else [layer]
        if not layers:
            done = "deployed" if operation == "deploy" else "removed"
            raise ToolError(f"Every layer is {done} already: ifran_get_status gives the state of each")
        if operation == "deploy" and "ran" in layers:
            self._refuse_unprepared_rus()

        async def run(base: BaseManagement) -> dict[str, str]:
            """Deploy or remove each layer in turn, from the model the previous one left."""
            for name in layers:
                manager: Any = (ProvisioningManagement if name == "provision" else MANAGERS[name])(preceding=base)
                try:
                    if name == "provision":
                        await provision_machines(manager)
                    elif operation == "deploy":
                        await manager.deploy(quiet=True)
                    else:
                        await manager.remove(quiet=True)
                        if name == "kubernetes":
                            fronthaul.forget_preparation(manager.deployment_model, list(manager.deployment_model.nodes))
                finally:
                    base.deployment_model = manager.deployment_model
                if operation == "deploy" and name not in ("provision", "kubernetes"):
                    await self._refuse_failing_pods(base, cast("HelmLayer", name))
            return {operation: ", ".join(layers)}

        return self._start_action(operation, {"layer": layer}, BaseManagement, run)

    def _next_step(self) -> str | None:
        """What brings the network up from here, one step at a time; None when nothing is left to do."""
        for layer, step in (
            ("provision", "ifran_provision(operation='provision')"),
            ("kubernetes", "ifran_deploy(layer='kubernetes')"),
            ("core", "ifran_deploy(layer='core')"),
            ("ric", "ifran_deploy(layer='ric')"),
        ):
            if self._layer_has_work("deploy", layer):
                return step
        rus = fronthaul.not_prepared(self.metamodel, self.deployment_model)
        if rus:
            return f"ifran_prepare_fronthaul(ru={rus[0]!r}): it reboots the RU, so ask the user first"
        if self._layer_has_work("deploy", "ran"):
            return (
                "ifran_deploy(layer='ran'); if the user wants NADOR's ran_kpis or csi, apply the settings of "
                "nador_get_ran_settings with ifran_configure before"
            )
        states = {ue.connection_status for ue in self.deployment_model.ues.values() if isinstance(ue, ProvisionableUE)}
        steps = ["ifran_deploy(layer='ues')"] if self._layer_has_work("deploy", "ues") else []
        steps += ["ifran_manage_ues(operation='configure')"] if UEConnectionStatus.NOT_CONFIGURED in states else []
        steps += ["ifran_manage_ues(operation='connect')"] if states - {UEConnectionStatus.CONNECTED} else []
        return f"NADOR's monitoring first, if the user wants it, then {', then '.join(steps)}" if steps else None

    def _refuse_unprepared_rus(self) -> None:
        """Refuse to deploy a gNB or DU whose O-RAN 7.2 RU is not prepared with its settings: it would not work."""
        rus = fronthaul.not_prepared(self.metamodel, self.deployment_model)
        if rus:
            raise ToolError(
                f"O-RAN 7.2 RUs not prepared with the network's settings: {', '.join(rus)}. Deploy layer by layer: "
                "ifran_provision, then ifran_deploy of kubernetes and core, then ifran_prepare_fronthaul of each RU, "
                "then ifran_deploy of ran"
            )

    async def _refuse_failing_pods(self, base: BaseManagement, layer: HelmLayer) -> None:
        """Fail when pods of a layer just deployed are not ready or restart: IFRAN only waits for them once."""
        components = self._layer_entries(layer, base.deployment_model)
        failing = await failing_pods(base, components) if components else []
        if failing:
            raise ToolError(
                f"The {layer} layer is installed, but its pods do not stay up {SETTLE_SECONDS} s: "
                f"{'; '.join(failing)}. ifran_get_logs says why; to change their settings, "
                f"ifran_remove(layer={layer!r}) first"
            )

    def _layer_has_work(self, operation: str, layer: str) -> bool:
        """Whether deploying (or removing) ``layer`` would deploy (or remove) anything."""
        if layer == "provision":
            return any(not machine.is_provisioned for machine in self._provisionable_machines().values())
        if layer == "kubernetes":
            in_cluster = [node.k8s_status is K8SStatus.IN_CLUSTER for node in self.deployment_model.nodes.values()]
            return not all(in_cluster) if operation == "deploy" else any(in_cluster)
        installed = [component.is_installed for component in self._layer_entries(cast("HelmLayer", layer)).values()]
        return bool(installed) and (not all(installed) if operation == "deploy" else any(installed))

    def _build_manager(self, kind: type[Manager]) -> Manager:
        """An IFRAN manager built from the current models, as a notebook builds one."""
        try:
            return kind(metamodel=self.metamodel, deployment_model=self.deployment_model)
        except Exception as exc:  # the models do not fit together (a missing reference...)
            raise ToolError(f"IFRAN cannot use the deployment: {exc}") from exc

    def _layer_entries(self, layer: HelmLayer, model: DeploymentModel | None = None) -> dict[str, Any]:
        """The deployment-model entries of a layer's components (UEs: the containerized ones)."""
        model = model or self.deployment_model
        if layer == "ues":
            return {name: ue for name, ue in model.ues.items() if not isinstance(ue, ProvisionableUE)}
        return networks.layer_components(model, layer)

    def _helm_component_names(self, layer: HelmLayer) -> list[str]:
        """The components of a layer deployed with Helm."""
        if layer == "ues":
            return [name for name, ue in self.metamodel.ues.items() if ue.type is UEType.CONTAINERIZED]
        return list(networks.layer_components(self.deployment_model, layer))

    def _provisionable_machines(self) -> dict[str, Any]:
        """The machines IFRAN provisions: the nodes, the RUs and the COTS UEs."""
        model = self.deployment_model
        cots = {name: ue for name, ue in model.ues.items() if isinstance(ue, ProvisionableUE)}
        return {**model.nodes, **model.rus, **cots}

    def _parts_still_up(self) -> list[str]:
        """What of the current network is provisioned by a provisioner, in the Kubernetes cluster or installed."""
        if self._metamodel is None:
            return []
        model = self.deployment_model
        up = [
            f"{name} is provisioned"
            for name, entry in self._provisionable_machines().items()
            if entry.is_provisioned and entry.provisioner is not None
        ]
        up += [
            f"{name} is in the cluster"
            for name, node in model.nodes.items()
            if node.k8s_status is not K8SStatus.NOT_CONFIGURED
        ]
        up += [f"{layer} is deployed" for layer in LAYERS[1:] if self._layer_has_work("remove", layer)]
        return up

    def _start_action(
        self,
        tool: str,
        arguments: dict[str, Any],
        kind: type[Manager],
        run: Callable[[Manager], Awaitable[dict[str, str] | None]],
    ) -> Action:
        """Start ``run(manager)`` as an action; when it ends, even failed, keep and save the model it changed.

        The action has the credentials of the environment; the saved model keeps the references to them.
        """
        manager = self._build_manager(kind)
        missing = credentials.missing_variables(manager.deployment_model)
        if missing:
            raise ToolError(f"{', '.join(missing)}: {credentials.HOW_TO_SET}")
        as_written = manager.deployment_model.provisioners
        manager.deployment_model = credentials.with_credentials(manager.deployment_model)
        passwords = credentials.provisioner_passwords(manager.deployment_model)
        ansible_folder = Path(manager.deployment_model.params.ansible.runner_path)

        async def work() -> dict[str, str] | None:
            """Run the action, keeping the passwords out of its error, its logs and Ansible's files."""
            with credentials.passwords_hidden(passwords, ansible_folder):
                try:
                    return await run(manager)
                except Exception as exc:
                    failure = credentials.without_passwords(traceback.format_exc(), passwords)
                    log.error("%s", failure)  # noqa: TRY400 - log.exception would write the passwords
                    raise ToolError(credentials.without_passwords(why_it_failed(exc), passwords)) from None

        def save_model() -> None:
            """Keep and save the manager's deployment model."""
            model = manager.deployment_model.model_copy(update={"provisioners": as_written})
            write_atomically(self.deployment_model_file, model.to_yaml())
            self._deployment_model, self._times_read = model, self._file_times()

        return self.actions.start(tool, arguments, work, when_done=save_model)


async def provision_machines(manager: ProvisioningManagement, resources: list[str] | None = None) -> None:
    """Reserve then provision the machines not provisioned yet, as IFRAN does, and say why each one that fails did.

    IFRAN's own ``provision`` raises the first failure only. R2Lab is not booked again while it is in use, which would
    turn it off, and is asked once: a refused login tried again and again could lock the account.
    """
    model = manager.deployment_model
    in_use = _r2lab_in_use(model)
    machines = {
        name: machine
        for name, machine in get_provisionable_resources(model, resources).items()
        if not machine.is_provisioned
    }
    to_book = {name: machine for name, machine in machines.items() if machine.provisioner not in in_use}
    _book_from_now(model)
    await run_parallel_reservation_action(to_book, model.provisioners, model.params.ansible, quiet=True, retries=1)
    results = await asyncio.gather(
        *(
            run_parallel_provisioning_action(
                {name: machine},
                "provision",
                model.provisioners,
                model.params.provisioning,
                model.params.ansible,
                quiet=True,
                retries=1 if _is_r2lab(model, machine) else 5,
            )
            for name, machine in machines.items()
        ),
        return_exceptions=True,
    )
    failures = [why_it_failed(result) for result in results if isinstance(result, BaseException)]
    if failures:
        raise ToolError("\n\n".join(failures))


def _is_r2lab(model: DeploymentModel, machine: Any) -> bool:
    """Whether R2Lab provides this machine."""
    provisioner = model.provisioners.get(machine.provisioner or "")
    return provisioner is not None and str(provisioner.type) == "r2lab"


def _r2lab_in_use(model: DeploymentModel) -> dict[str, list[str]]:
    """The provisioned RUs and UEs of R2Lab, by provisioner."""
    in_use: dict[str, list[str]] = defaultdict(list)
    for name, machine in get_provisionable_resources(model).items():
        if machine.is_provisioned and _is_r2lab(model, machine):
            in_use[str(machine.provisioner)].append(name)
    return in_use


def _book_from_now(model: DeploymentModel, *, always: bool = False) -> None:
    """Make bookings start now, unless a later start is written: IFRAN's saved model keeps the time it was first read.

    ``always`` books even where ``attempt_reservation`` is off: IFRAN then skips the booking without a word.
    """
    for name, provisioner in model.provisioners.items():
        start: datetime | None = getattr(provisioner.params, "start_time", None)
        if start is None:  # nothing to book there
            continue
        written = provisioner.model_dump(mode="json", exclude_unset=True)
        params = written.setdefault("params", {})
        params.pop("end_time", None)
        if start < datetime.now(UTC):
            params.pop("start_time", None)
        if always:
            params["attempt_reservation"] = True
        model.provisioners[name] = type(provisioner).model_validate(written)


async def _run_on(
    base: BaseManagement,
    command: list[str],
    over_ssh: list[str],
    in_pods: dict[HelmLayer, list[str]],
    *,
    sudo: bool = False,
    **options: Any,
) -> dict[str, str]:
    """Run a command over SSH and in the pods, with IFRAN's ``options``; return the end of what each printed."""
    printed: dict[str, Any] = {}
    if over_ssh:
        ssh_options: dict[str, Any] = {"retries": 1, **options}
        output = await ProvisioningManagement(preceding=base).run_command(
            command=command, resources=over_ssh, become=sudo, quiet=True, flatten=False, **ssh_options
        )
        printed |= cast("dict[str, str]", output)  # flatten=False: what each machine printed
    for layer, components in in_pods.items():
        if components:
            manager: Any = MANAGERS[layer](preceding=base)
            printed |= await manager.run_command(
                command=command, components=components, flatten=False, quiet=True, **options
            )
    return {name: str(text)[-MAX_OUTPUT:] for name, text in printed.items()}


def _session_interface(addresses: str, pools: list[IPv4Network]) -> str:
    """The interface with an address in one of the UE's ``pools``, in what ``ip -o -4 addr`` printed."""
    for interface, address in re.findall(r"^\d+: (\S+)\s+inet ([\d.]+)", addresses, re.MULTILINE):
        if any(IPv4Address(address) in pool for pool in pools):
            return interface
    raise ToolError(f"no 5G session: no interface has an address in {', '.join(map(str, pools))}")


def _install_state(installed: bool) -> str:
    """A component's state, as get_status gives it."""
    return "installed" if installed else "not_installed"


def _refuse_unknown(names: list[str] | None, known: list[str], kind: str) -> None:
    """Refuse names that are not ``known``, listing the known ones."""
    unknown = sorted(set(names or []) - set(known))
    if unknown:
        raise ToolError(f"Unknown {kind}s: {unknown}; {kind}s: {sorted(known)}")


def _missing_files(component: Any) -> list[str]:
    """The custom chart and rendered files of a component that do not exist on this machine."""
    paths = [component.custom_chart_path] if getattr(component, "custom_chart_path", None) else []
    paths += list(getattr(component, "custom_rendered_files", None) or [])
    return [str(path) for path in paths if not Path(path).exists()]
