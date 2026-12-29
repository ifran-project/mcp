"""What each MCP tool returns: these models are the tools' output schemas."""

from typing import Any, Literal

from pydantic import BaseModel, Field

ActionState = Literal["running", "done", "failed"]


class Node(BaseModel):
    """A machine of the deployment."""

    name: str
    roles: list[str] = Field(description="What the node may run: core, ran, ue, ric...")
    provisioned: bool
    provisioner: str | None = Field(description="The provisioner that reserves and provisions it, if any")
    kubernetes: str = Field(description="Kubernetes state of the node, such as not_configured or in_cluster")
    address: str | None = Field(default=None, description="Its address, once provisioned (such as an iperf3 peer)")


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
    next: str | None = Field(
        default=None, description="What to do now to bring the network up; None when nothing is left"
    )


class Logs(BaseModel):
    """A page of the last log lines of one component, newest page first."""

    layer: str
    component: str
    since_minutes: int
    containers: dict[str, str] = Field(description="The log of each container of the component, oldest line first")
    next_cursor: str | None = Field(description="Pass it as cursor for the older lines; None when there are no more")


class Action(BaseModel):
    """An action started by a tool: deploying, removing, configuring UEs..."""

    action: str = Field(description="The action's handle, for get_actions")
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


class PlannedNode(BaseModel):
    """A machine of a network that is not deployed yet."""

    name: str
    roles: list[str]
    provisioner: str | None = Field(description="None for a machine that already exists")
    flavor: str | None = Field(description="Its VM flavor, with a BI provisioner")
    provisioning: dict[str, Any] | None = Field(
        default=None, description="What its provisioner will use, defaults included (the saved model leaves them out)"
    )
    can_run: list[str] = Field(description="The components that its roles let Kubernetes schedule on it")


class PlannedComponent(BaseModel):
    """A component of a network that is not deployed yet."""

    name: str
    layer: Literal["core", "ric", "ran", "ues", "rus"]
    type: str
    implementation: str | None
    connects_to: list[str] = Field(description="The components it references: its CU-CP, its DUs, its RU...")
    radio: str | None = Field(
        default=None,
        description="A gNB's or DU's radio as IFRAN will configure it, defaults included: band, bandwidth, spacing, "
        "and the TDD pattern slot by slot (D downlink, S special, U uplink, F flexible)",
    )


class NetworkSummary(BaseModel):
    """What a network would be: its machines and components."""

    nodes: list[PlannedNode]
    components: list[PlannedComponent]


class NetworkCheck(BaseModel):
    """Whether a metamodel and a deployment model make a network IFRAN can deploy."""

    ok: bool = Field(description="True when there is no problem: ifran_new_network accepts it")
    problems: list[str] = Field(description="What IFRAN would refuse or fail on, each with where it is")
    warnings: list[str] = Field(description="What may work but deserves a look")
    summary: NetworkSummary | None = Field(description="The network, once both models parse")


class ActionList(BaseModel):
    """A page of the actions of this deployment, newest first, those of earlier runs of the server included."""

    actions: list[Action]
    next_cursor: str | None = Field(default=None, description="Pass it as cursor for older actions; None at the end")
