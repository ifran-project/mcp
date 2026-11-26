"""What each MCP tool returns: these models are the tools' output schemas."""

from typing import Literal

from pydantic import BaseModel, Field

ActionState = Literal["running", "done", "failed"]


class Node(BaseModel):
    """A machine of the deployment."""

    name: str
    roles: list[str] = Field(description="What the node may run: core, ran, ue, ric...")
    provisioned: bool
    provisioner: str | None = Field(description="The provisioner that reserves and provisions it, if any")
    kubernetes: str = Field(description="Kubernetes state of the node, such as not_configured or in_cluster")


class Component(BaseModel):
    """A core, RIC or RAN component, a UE or an RU."""

    name: str
    layer: Literal["core", "ric", "ran", "ues", "rus"]
    type: str = Field(description="Its type, such as amf, gnb, containerized or cots")
    state: str = Field(
        description="installed or not_installed (deployed with Helm), the connection status of a COTS UE, "
        "or provisioned or not_provisioned (an RU)"
    )


class Status(BaseModel):
    """The state of the deployment, as IFRAN's deployment model records it."""

    master_node: str | None = Field(description="The Kubernetes control node, once the cluster exists")
    nodes: list[Node]
    components: list[Component]
    running_action: str | None = Field(description="The action being run, if any")


class Logs(BaseModel):
    """The last log lines of one component."""

    layer: str
    component: str
    since_minutes: int
    truncated: bool = Field(description="True when older lines were left out")
    containers: dict[str, str] = Field(description="The log of each container of the component")


class Action(BaseModel):
    """An action started by a tool: deploying, removing, configuring UEs..."""

    action: str = Field(description="The action's handle, for get_action")
    tool: str
    arguments: dict[str, object]
    state: ActionState
    started: str = Field(description="When it started (ISO 8601, UTC)")
    seconds: float | None = Field(default=None, description="How long it took, once it ended")
    error: str | None = Field(default=None, description="Why it failed")
    output: dict[str, str] | None = Field(
        default=None,
        description="What the action reports: what a command printed on each machine (its last 20000 characters), "
        "or a state before and after",
    )


class ActionList(BaseModel):
    """The actions started since the server started, oldest first."""

    actions: list[Action]
