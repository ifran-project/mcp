"""What each MCP tool does, on top of IFRAN's managers.

How to read a tool:

- its parameters, with their types and limits, are the tool's input schema;
- its return model (see ``results.py``) is the tool's output schema;
- its docstring is the description the agent reads;
- raising ``ToolError`` returns an error the agent can read and correct.

The server keeps one metamodel and one deployment model. An action builds an IFRAN manager from them, as a notebook
does, runs in the background (see ``actions.py``) and returns at once an ``action`` handle; when it ends, its updated
deployment model is kept for the next action and written back to the deployment model file.

The tools are served with the server's name first (``get_status`` as ``ifran_get_status``), and their messages name
them so.

IFRAN owns the deployment model: only this server writes it. Another server, such as NADOR's, reads that file.
"""

import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from ifran.deployment import (
    BaseManagement,
    CoreManagement,
    K8SManagement,
    ProvisioningManagement,
    RANManagement,
    RICManagement,
    UEManagement,
)
from ifran.models.deployment import DeploymentModel
from ifran.models.provisioning import ProvisionableUE
from ifran.utils.utils import deep_merge
from mcp.server.mcpserver.exceptions import ToolError
from metamodel_3gpp.models.metamodel import MetaModel
from metamodel_3gpp.models.ue import UEType
from pydantic import Field

from ifran_mcp.actions import ActionRunner
from ifran_mcp.results import Action, ActionList, Component, Logs, Node, Status
from ifran_mcp.serving import Cursor, next_cursor, page_start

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
# Keys that hold credentials (SSH and provisioner passwords and tokens, the Kubernetes join command, TLS private
# keys, the UEs' SIM keys): their values are hidden from the agent.
SECRETS = re.compile(
    r"password|token|secret|passphrase|privatekey|join_command|extra_ansible_vars|authenticationdata", re.IGNORECASE
)

MAX_OUTPUT = 20_000  # characters of a command's output kept for each machine
UENames = Annotated[list[str] | None, Field(default=None, description="The UEs to act on; all of them when not given")]


class IfranTools:
    """IFRAN's actions, served to an AI agent: one deployment, one action at a time."""

    def __init__(
        self, metamodel: MetaModel, deployment_model: DeploymentModel, deployment_model_file: str | Path
    ) -> None:
        """Serve ``metamodel`` and ``deployment_model``; the deployment model is saved to its file after each action.

        In a notebook, give the models of a manager: ``IfranTools(ran.metamodel, ran.deployment_model, "model.yaml")``.
        The actions are recorded in ``ifran_actions.jsonl``, next to the deployment model file.
        """
        self.metamodel = metamodel.model_copy(deep=True)
        self.deployment_model = deployment_model.model_copy(deep=True)
        self.deployment_model_file = Path(deployment_model_file)
        self.actions = ActionRunner("ifran", self.deployment_model_file.with_name("ifran_actions.jsonl"))

    @classmethod
    def from_files(cls, metamodel_file: str | Path, deployment_model_file: str | Path) -> "IfranTools":
        """Serve the models saved in these files (YAML)."""
        return cls(
            MetaModel.from_yaml_file(str(metamodel_file)),
            DeploymentModel.from_yaml_file(str(deployment_model_file)),
            deployment_model_file,
        )

    # Context, served as a resource.

    def deployment(self) -> dict[str, Any]:
        """The merged metamodel and deployment model, with credentials hidden."""
        merged = self._manager(BaseManagement).output_merged()
        return _hide_secrets(merged)

    # Tools that only read.

    def get_status(self) -> Status:
        """The state of the deployment: nodes, Kubernetes, and each component, UE and RU.

        It is IFRAN's record of what it deployed, updated when each action ends.
        """
        model = self.deployment_model
        nodes = [
            Node(
                name=name,
                roles=[str(role) for role in node.roles],
                provisioned=node.is_provisioned,
                provisioner=node.provisioner,
                kubernetes=str(node.k8s_status),
            )
            for name, node in model.nodes.items()
        ]
        components = [
            Component(name=name, layer=layer, type=str(component.type), state=_installed(component.is_installed))
            for layer in ("core", "ric", "ran")
            for name, component in getattr(model, layer).components.items()
        ]
        for name, ue in model.ues.items():
            state = str(ue.connection_status) if isinstance(ue, ProvisionableUE) else _installed(ue.is_installed)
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
        )

    async def get_logs(
        self,
        layer: Annotated[HelmLayer, Field(description="The layer of the component")],
        component: Annotated[str, Field(description="The component's name, as ifran_get_status gives it")],
        lines: Annotated[int, Field(ge=1, le=1000, description="Lines per container in a page")] = 100,
        since_minutes: Annotated[int, Field(ge=1, le=1440, description="Only lines from the last minutes")] = 60,
        cursor: Cursor = None,
    ) -> Logs:
        """The last log lines of one installed component, for each of its containers; next_cursor gives older ones.

        It reads the current pods from Kubernetes. To search across pods or back in time, NADOR's nador_search_logs
        reads Loki, when NADOR monitors the network.
        """
        known = self._components(layer)
        if component not in known:
            raise ToolError(f"No {layer} component {component!r}; {layer} components: {sorted(known)}")
        manager: Any = self._manager(MANAGERS[layer])  # a HelmManagement: core, RIC, RAN or UEs
        try:
            logs = await manager.get_logs(
                components=[component], since_seconds=since_minutes * 60, flatten=False, quiet=True
            )
        except Exception as exc:  # IFRAN's error says why (not installed, unreachable node...)
            raise ToolError(f"Could not read the logs of {component}: {exc}") from exc
        containers = logs.get(component, {}) if isinstance(logs, dict) else {}
        skipped = page_start(cursor)  # lines already read, from the end
        page, longest = {}, 0
        for container, log in containers.items():
            every = log.splitlines()
            longest = max(longest, len(every))
            page[container] = "\n".join(every[max(0, len(every) - skipped - lines) : max(0, len(every) - skipped)])
        return Logs(
            layer=layer,
            component=component,
            since_minutes=since_minutes,
            containers=page,
            next_cursor=next_cursor(skipped, lines, longest),
        )

    def get_actions(
        self,
        action: Annotated[str | None, Field(description="An action handle, from the tool that started it")] = None,
        cursor: Cursor = None,
    ) -> ActionList:
        """An action's state (running, done or failed, how long it took, why it failed), or all actions, newest first.

        Actions take minutes: call it with the action's handle until it is done or failed.
        """
        return self.actions.page(action, cursor)

    # Tools that act on the network: each starts an action and returns its handle at once. They are async so that
    # they run in the server's event loop, where the action keeps running after the tool returns.

    async def deploy(
        self, layer: Annotated[Layer, Field(description="network for every layer not deployed yet, in order")]
    ) -> Action:
        """Deploy the network, or a layer: the Kubernetes cluster, the core, the RIC, the RAN or the containerized UEs.

        Layers are deployed in this order; network deploys, in this order, every layer with something not deployed.
        COTS UEs are not deployed but configured and connected (ifran_manage_ues).
        """
        return self._layers("deploy", layer, LAYERS)

    async def remove(
        self, layer: Annotated[Layer, Field(description="network for every deployed layer, in reverse order")]
    ) -> Action:
        """Remove the network, or a layer: the containerized UEs, the RAN, the RIC, the core or the Kubernetes cluster.

        Layers are removed in this order, the reverse of deploy; network removes every deployed layer.
        """
        return self._layers("remove", layer, tuple(reversed(LAYERS)))

    async def manage_ues(
        self,
        operation: Annotated[
            Literal["configure", "connect", "disconnect"], Field(description="configure comes before connect")
        ],
        ues: UENames = None,
    ) -> Action:
        """Configure, connect or disconnect COTS UEs (phones, modems), through their provisioner."""
        cots = [name for name, ue in self.metamodel.ues.items() if ue.type is UEType.COTS]
        if not cots:
            raise ToolError("No COTS UEs here: containerized UEs are deployed with ifran_deploy(layer='ues')")
        _check_names(ues, cots, "COTS UE")

        async def run(manager: Any) -> None:
            await getattr(manager, operation)(ues=ues, quiet=True)

        return self._start("manage_ues", {"operation": operation, "ues": ues}, UEManagement, run)

    async def manage_subscribers(
        self,
        operation: Annotated[Literal["register", "unregister"], Field(description="Add or remove the UEs")],
        ues: UENames = None,
    ) -> Action:
        """Register UEs as subscribers in the core database, or unregister them.

        Deploying the core already registers every UE of the metamodel.
        """
        _check_names(ues, list(self.metamodel.ues), "UE")

        async def run(manager: Any) -> None:
            await getattr(manager, f"{operation}_ues")(ues=ues, quiet=True)

        return self._start("manage_subscribers", {"operation": operation, "ues": ues}, CoreManagement, run)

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
        known = self._components(layer)
        unknown = sorted(set(components) - set(known))
        if unknown:
            raise ToolError(f"Unknown {layer} components: {unknown}; {layer} components: {sorted(known)}")
        deployed = self._deployed(layer)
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

        async def run(manager: Any) -> None:
            target = self._deployed(layer, manager.deployment_model)
            for name, component in updated.items():
                target[name] = component

        # Setting fields needs no reconciliation: the layer may be configured before what it depends on is deployed.
        return self._start("configure", {"layer": layer, "components": components}, BaseManagement, run)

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

        Machines are provisioned before Kubernetes is deployed on them. Already provisioned ones are left alone.
        """
        _check_names(resources, self._provisionable(), "provisionable resource")

        async def run(manager: Any) -> None:
            await getattr(manager, operation)(resources=resources, quiet=True)

        return self._start("provision", {"operation": operation, "resources": resources}, ProvisioningManagement, run)

    async def unprovision(
        self,
        resources: Annotated[list[str], Field(min_length=1, description="The nodes, RUs and COTS UEs to release")],
    ) -> Action:
        """Unprovision machines: release them to their provisioner, which may erase them.

        Remove what runs on them first: ifran_remove(layer='network').
        """
        _check_names(resources, self._provisionable(), "provisionable resource")

        async def run(manager: Any) -> None:
            await manager.unprovision(resources=resources, quiet=True)

        return self._start("unprovision", {"resources": resources}, ProvisioningManagement, run)

    async def run_command(
        self,
        target: Annotated[Literal["nodes", "ues", "rus"], Field(description="Nodes, COTS UEs or RUs")],
        names: Annotated[list[str], Field(min_length=1, description="The machines to run it on")],
        command: Annotated[
            list[str], Field(min_length=1, description='The program and its arguments, such as ["ip", "addr"]')
        ],
        sudo: Annotated[bool, Field(description="Run it as root")] = False,
    ) -> Action:
        """Run a command on nodes, COTS UEs or RUs over SSH, not through a shell; ifran_get_actions gives its output.

        A command can change anything on these machines: this tool is only served with --allow-commands.
        """
        machines = getattr(self.deployment_model, target)
        known = [name for name, machine in machines.items() if target != "ues" or isinstance(machine, ProvisionableUE)]
        _check_names(names, known, {"nodes": "node", "ues": "COTS UE", "rus": "RU"}[target])

        async def run(manager: Any) -> dict[str, str]:
            output = await manager.run_command(
                command=command, resources=names, become=sudo, quiet=True, retries=1, flatten=False
            )
            return {name: text[-MAX_OUTPUT:] for name, text in output.items()}

        arguments = {"target": target, "names": names, "command": command, "sudo": sudo}
        return self._start("run_command", arguments, ProvisioningManagement, run)

    # Helpers.

    def _layers(self, operation: str, layer: str, order: tuple[str, ...]) -> Action:
        """Deploy or remove one layer, or, for the network, every layer it applies to, in ``order``, as one action."""
        layers = [name for name in order if self._applies(operation, name)] if layer == "network" else [layer]
        if not layers:
            done = "deployed" if operation == "deploy" else "removed"
            raise ToolError(f"Every layer is {done} already: ifran_get_status gives the state of each")

        async def run(carrier: Any) -> dict[str, str]:
            for name in layers:  # each layer's manager starts from the model the previous one left
                manager = MANAGERS[name](preceding=carrier)
                try:
                    await getattr(manager, operation)(quiet=True)
                finally:
                    carrier.deployment_model = manager.deployment_model
            return {operation: ", ".join(layers)}

        return self._start(operation, {"layer": layer}, BaseManagement, run)

    def _applies(self, operation: str, layer: str) -> bool:
        """Whether deploying (or removing) ``layer`` would deploy (or remove) something."""
        if layer == "kubernetes":
            in_cluster = [str(node.k8s_status) == "in_cluster" for node in self.deployment_model.nodes.values()]
            return not all(in_cluster) if operation == "deploy" else any(in_cluster)
        installed = [component.is_installed for component in self._deployed(layer).values()]  # type: ignore[arg-type]
        return bool(installed) and (not all(installed) if operation == "deploy" else any(installed))

    def _manager(self, kind: type[BaseManagement]) -> BaseManagement:
        """An IFRAN manager built from the current models, as a notebook builds one."""
        try:
            return kind(metamodel=self.metamodel, deployment_model=self.deployment_model)
        except Exception as exc:  # the models do not fit together (a missing reference...)
            raise ToolError(f"IFRAN cannot use the deployment: {exc}") from exc

    def _deployed(self, layer: HelmLayer, model: DeploymentModel | None = None) -> dict[str, Any]:
        """The deployment-model entries of a layer's components (UEs: the containerized ones)."""
        model = model or self.deployment_model
        if layer == "ues":
            return {name: ue for name, ue in model.ues.items() if not isinstance(ue, ProvisionableUE)}
        return getattr(model, layer).components

    def _components(self, layer: HelmLayer) -> list[str]:
        """The components of a layer deployed with Helm."""
        if layer == "ues":
            return [name for name, ue in self.metamodel.ues.items() if ue.type is UEType.CONTAINERIZED]
        return list(getattr(self.deployment_model, layer).components)

    def _provisionable(self) -> list[str]:
        """The machines IFRAN provisions: the nodes, the RUs and the COTS UEs."""
        model = self.deployment_model
        return [*model.nodes, *model.rus, *(name for name, ue in model.ues.items() if isinstance(ue, ProvisionableUE))]

    def _start(
        self,
        tool: str,
        arguments: dict[str, Any],
        kind: type[BaseManagement],
        run: Callable[[Any], Awaitable[dict[str, str] | None]],
    ) -> Action:
        """Start ``run(manager)`` as an action, with a manager of this ``kind`` built from the current models.

        When it ends, even when it failed, the deployment model it updated is kept and saved to its file.
        """
        manager = self._manager(kind)

        def keep() -> None:
            self.deployment_model = manager.deployment_model
            manager.output(deployment_model_file=str(self.deployment_model_file))

        return self.actions.start(tool, arguments, lambda: run(manager), when_done=keep)


def _installed(installed: bool) -> str:
    return "installed" if installed else "not_installed"


def _check_names(names: list[str] | None, known: list[str], kind: str) -> None:
    unknown = sorted(set(names or []) - set(known))
    if unknown:
        raise ToolError(f"Unknown {kind}s: {unknown}; {kind}s: {sorted(known)}")


def _missing_files(component: Any) -> list[str]:
    """The custom chart and rendered files of a component that do not exist on this machine."""
    paths = [component.custom_chart_path] if getattr(component, "custom_chart_path", None) else []
    paths += list(getattr(component, "custom_rendered_files", None) or [])
    return [str(path) for path in paths if not Path(path).exists()]


def _hide_secrets(value: Any) -> Any:
    """A copy of ``value`` where the values of credential keys are replaced by ``"<hidden>"``."""
    if isinstance(value, dict):
        return {
            key: "<hidden>" if SECRETS.search(str(key)) and item is not None else _hide_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_hide_secrets(item) for item in value]
    return value
