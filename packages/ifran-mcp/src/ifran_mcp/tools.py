"""What each MCP tool does, on top of IFRAN's managers.

How to read a tool:

- its parameters, with their types and limits, are the tool's input schema;
- its return model (see ``results.py``) is the tool's output schema;
- its docstring is the description the agent reads;
- raising ``ToolError`` returns an error the agent can read and correct.

The server keeps one metamodel and one deployment model. An action builds an IFRAN manager from them, as a notebook
does, runs in the background and returns at once an ``action`` handle; when it ends, its updated deployment model is
kept for the next action and written back to the deployment model file.
"""

import asyncio
import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from metamodel_3gpp.models.metamodel import MetaModel
from metamodel_3gpp.models.ue import UEType
from pydantic import Field

from ifran.deployment import (
    BaseManagement,
    CoreManagement,
    K8SManagement,
    ProvisioningManagement,
    RANManagement,
    RICManagement,
    UEManagement,
)
from ifran.mcp.results import Action, ActionList, Component, Logs, Node, Status
from ifran.models.deployment import DeploymentModel
from ifran.models.provisioning import ProvisionableUE

Layer = Literal["kubernetes", "core", "ric", "ran", "ues"]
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
ActionHandle = Annotated[str, Field(description="An action handle, from the tool that started it")]
UENames = Annotated[list[str] | None, Field(default=None, description="The UEs to act on; all of them when not given")]


class IfranTools:
    """IFRAN's actions, served to an AI agent: one deployment, one action at a time."""

    def __init__(
        self, metamodel: MetaModel, deployment_model: DeploymentModel, deployment_model_file: str | Path
    ) -> None:
        """Serve ``metamodel`` and ``deployment_model``; the deployment model is saved to its file after each action.

        In a notebook, give the models of a manager: ``IfranTools(ran.metamodel, ran.deployment_model, "model.yaml")``.
        """
        self.metamodel = metamodel.model_copy(deep=True)
        self.deployment_model = deployment_model.model_copy(deep=True)
        self.deployment_model_file = Path(deployment_model_file)
        self.actions_file = self.deployment_model_file.with_name("ifran_actions.jsonl")
        self.actions: dict[str, Action] = {}
        self._tasks: set[asyncio.Task] = set()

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
        merged = self.manager(BaseManagement).output_merged()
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
        running = self._running()
        return Status(
            master_node=model.params.k8s.master_node,
            nodes=nodes,
            components=components,
            running_action=running.action if running else None,
        )

    async def get_logs(
        self,
        layer: Annotated[HelmLayer, Field(description="The layer of the component")],
        component: Annotated[str, Field(description="The component's name, as get_status gives it")],
        lines: Annotated[int, Field(ge=1, le=1000, description="At most this many last lines per container")] = 100,
        since_minutes: Annotated[int, Field(ge=1, le=1440, description="Only lines from the last minutes")] = 60,
    ) -> Logs:
        """The last log lines of one installed component, for each of its containers."""
        known = self._components(layer)
        if component not in known:
            raise ToolError(f"No {layer} component {component!r}; {layer} components: {sorted(known)}")
        manager: Any = self.manager(MANAGERS[layer])  # a HelmManagement: core, RIC, RAN or UEs
        try:
            logs = await manager.get_logs(
                components=[component], since_seconds=since_minutes * 60, flatten=False, quiet=True
            )
        except Exception as exc:  # IFRAN's error says why (not installed, unreachable node...)
            raise ToolError(f"Could not read the logs of {component}: {exc}") from exc
        containers = logs.get(component, {}) if isinstance(logs, dict) else {}
        truncated = False
        last = {}
        for container, log in containers.items():
            kept = log.splitlines()[-lines:]
            truncated = truncated or len(kept) < len(log.splitlines())
            last[container] = "\n".join(kept)
        return Logs(layer=layer, component=component, since_minutes=since_minutes, truncated=truncated, containers=last)

    def get_action(self, action: ActionHandle) -> Action:
        """The state of an action: running, done or failed, how long it took and why it failed."""
        if action not in self.actions:
            raise ToolError(f"Unknown action {action!r}: list_actions gives the actions of this session")
        return self.actions[action]

    def list_actions(self) -> ActionList:
        """The actions started since the server started, oldest first."""
        return ActionList(actions=list(self.actions.values()))

    # Tools that act on the network: each starts an action and returns its handle at once. They are async so that
    # they run in the server's event loop, where the action keeps running after the tool returns.

    async def deploy(self, layer: Annotated[Layer, Field(description="What to deploy")]) -> Action:
        """Deploy one layer: the Kubernetes cluster, the core, the RIC, the RAN or the containerized UEs.

        Deploy them in this order. COTS UEs are not deployed but configured and connected (manage_ues).
        """
        return self.start_action(
            "deploy", {"layer": layer}, MANAGERS[layer], lambda manager: manager.deploy(quiet=True)
        )

    async def remove(self, layer: Annotated[Layer, Field(description="What to remove")]) -> Action:
        """Remove one layer: the containerized UEs, the RAN, the RIC, the core or the Kubernetes cluster.

        Remove them in this order, the reverse of deploy.
        """
        return self.start_action(
            "remove", {"layer": layer}, MANAGERS[layer], lambda manager: manager.remove(quiet=True)
        )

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
            raise ToolError("The deployment has no COTS UEs; containerized UEs are deployed with deploy(layer='ues')")
        _check_names(ues, cots, "COTS UE")

        async def run(manager: Any) -> None:
            await getattr(manager, operation)(ues=ues, quiet=True)

        return self.start_action("manage_ues", {"operation": operation, "ues": ues}, UEManagement, run)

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

        return self.start_action("manage_subscribers", {"operation": operation, "ues": ues}, CoreManagement, run)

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

        return self.start_action(
            "provision", {"operation": operation, "resources": resources}, ProvisioningManagement, run
        )

    async def unprovision(
        self,
        resources: Annotated[list[str], Field(min_length=1, description="The nodes, RUs and COTS UEs to release")],
    ) -> Action:
        """Unprovision machines: release them to their provisioner, which may erase them.

        Remove what runs on them first (remove, in the reverse order of deploy).
        """
        _check_names(resources, self._provisionable(), "provisionable resource")

        async def run(manager: Any) -> None:
            await manager.unprovision(resources=resources, quiet=True)

        return self.start_action("unprovision", {"resources": resources}, ProvisioningManagement, run)

    async def run_command(
        self,
        target: Annotated[Literal["nodes", "ues", "rus"], Field(description="Nodes, COTS UEs or RUs")],
        names: Annotated[list[str], Field(min_length=1, description="The machines to run it on")],
        command: Annotated[
            list[str], Field(min_length=1, description='The program and its arguments, such as ["ip", "addr"]')
        ],
        sudo: Annotated[bool, Field(description="Run it as root")] = False,
    ) -> Action:
        """Run a command on nodes, COTS UEs or RUs over SSH, not through a shell; get_action gives what it printed.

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
        return self.start_action("run_command", arguments, ProvisioningManagement, run)

    # For these tools, and for the tools that a library built on IFRAN adds to the server (``server.Extension``).

    def manager(self, kind: type[BaseManagement]) -> BaseManagement:
        """An IFRAN manager of this ``kind``, built from the current models as a notebook builds one."""
        try:
            return kind(metamodel=self.metamodel, deployment_model=self.deployment_model)
        except Exception as exc:  # the models do not fit together (a missing reference...)
            raise ToolError(f"IFRAN cannot use the deployment: {exc}") from exc

    def start_action(
        self,
        tool: str,
        arguments: dict[str, Any],
        kind: type[BaseManagement],
        run: Callable[[Any], Awaitable[dict[str, str] | None]],
    ) -> Action:
        """Start ``run(manager)`` in the background, with a manager of this ``kind``, and return its handle.

        One action runs at a time; it is recorded when it starts and when it ends, and the deployment model it updated
        is kept and saved, even when it failed. ``run`` may return what a command printed on each machine.
        """
        running = self._running()
        if running:
            raise ToolError(f"{running.action} ({running.tool}) is still running; get_action tells when it ends")
        manager = self.manager(kind)
        action = Action(
            action=f"action-{secrets.token_hex(4)}",
            tool=tool,
            arguments=arguments,
            state="running",
            started=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        self.actions[action.action] = action
        self._record(action)
        task = asyncio.create_task(self._run(action, manager, run))
        self._tasks.add(task)  # keep a reference until it ends
        task.add_done_callback(self._tasks.discard)
        return action

    # Helpers.

    def _components(self, layer: HelmLayer) -> list[str]:
        """The components of a layer deployed with Helm."""
        if layer == "ues":
            return [name for name, ue in self.metamodel.ues.items() if ue.type is UEType.CONTAINERIZED]
        return list(getattr(self.deployment_model, layer).components)

    def _provisionable(self) -> list[str]:
        """The machines IFRAN provisions: the nodes, the RUs and the COTS UEs."""
        model = self.deployment_model
        return [*model.nodes, *model.rus, *(name for name, ue in model.ues.items() if isinstance(ue, ProvisionableUE))]

    def _running(self) -> Action | None:
        return next((action for action in self.actions.values() if action.state == "running"), None)

    async def _run(
        self, action: Action, manager: BaseManagement, run: Callable[[Any], Awaitable[dict[str, str] | None]]
    ) -> None:
        """Run an action, then keep and save the deployment model it updated, even when it failed."""
        start = time.monotonic()
        try:
            action.output = await run(manager)
            action.state = "done"
        except Exception as exc:  # the failure is the action's outcome, read with get_action
            action.state = "failed"
            action.error = str(exc) or type(exc).__name__
        except asyncio.CancelledError:
            action.state = "failed"
            action.error = "The server stopped during the action"
            raise
        finally:
            action.seconds = round(time.monotonic() - start, 1)
            self.deployment_model = manager.deployment_model
            manager.output(deployment_model_file=str(self.deployment_model_file))
            self._record(action)

    def _record(self, action: Action) -> None:
        """Append the action, as it is now, to the actions file: one JSON line when it starts, one when it ends."""
        with self.actions_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(action.model_dump(mode="json")) + "\n")


def _installed(installed: bool) -> str:
    return "installed" if installed else "not_installed"


def _check_names(names: list[str] | None, known: list[str], kind: str) -> None:
    unknown = sorted(set(names or []) - set(known))
    if unknown:
        raise ToolError(f"Unknown {kind}s: {unknown}; {kind}s: {sorted(known)}")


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
