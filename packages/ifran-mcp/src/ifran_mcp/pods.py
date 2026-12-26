"""Whether the pods of a deployed layer keep running: Helm is satisfied as soon as a pod is ready once."""

import asyncio
from typing import Any

from ifran.deployment import BaseManagement, ProvisioningManagement
from ifran.utils.k8s import build_k8s_safe
from pydantic import BaseModel

SETTLE_SECONDS = 20  # a container that crashes at start is ready for a second before Kubernetes restarts it
CONTAINERS = ".status.containerStatuses[*]"
COLUMNS = {
    "NAME": ".metadata.name",
    "READY": f"{CONTAINERS}.ready",
    "RESTARTS": f"{CONTAINERS}.restartCount",
    "WAITING": f"{CONTAINERS}.state.waiting.reason",
    "ENDED": f"{CONTAINERS}.lastState.terminated.reason",
}


class Pod(BaseModel):
    """A pod as kubectl describes it."""

    name: str
    ready: bool
    restarts: int
    reasons: str  # why containers wait or ended, such as "CrashLoopBackOff, Error"


async def failing_pods(base: BaseManagement, components: dict[str, Any]) -> list[str]:
    """The pods of these components that are not ready, or restart while watched, one line each."""
    before = {pod.name: pod.restarts for pod in await _read_pods(base, components)}
    await asyncio.sleep(SETTLE_SECONDS)
    return [
        f"{pod.name} ({'ready' if pod.ready else 'not ready'}, {pod.restarts} restarts"
        + (f", {pod.reasons})" if pod.reasons else ")")
        for pod in await _read_pods(base, components)
        if not pod.ready or pod.restarts > before.get(pod.name, 0)
    ]


async def _read_pods(base: BaseManagement, components: dict[str, Any]) -> list[Pod]:
    """The pods of these components, read with kubectl on the Kubernetes control node."""
    charts = [build_k8s_safe(f"{component.implementation}-{name}") for name, component in components.items()]
    command = ["kubectl", "--kubeconfig", "/etc/kubernetes/admin.conf", "get", "pods", "--all-namespaces"]
    command += ["--selector", f"app.kubernetes.io/name in ({','.join(charts)})", "--no-headers"]
    command += ["--field-selector", "status.phase!=Succeeded"]
    command += ["--output", "custom-columns=" + ",".join(f"{name}:{path}" for name, path in COLUMNS.items())]
    master = base.deployment_model.params.k8s.master_node
    output = await ProvisioningManagement(preceding=base).run_node_command(
        command=command, nodes=[str(master)], become=True, quiet=True, retries=2
    )
    return [_parse_pod(line) for line in str(output).splitlines() if len(line.split()) == len(COLUMNS)]


def _parse_pod(line: str) -> Pod:
    """A pod from its line of kubectl's columns, each with one value per container."""
    name, ready, restarts, waiting, ended = line.split()
    reasons = [reason for column in (waiting, ended) if column != "<none>" for reason in column.split(",")]
    return Pod(
        name=name,
        ready=set(ready.split(",")) == {"true"},
        restarts=sum(int(count) for count in restarts.split(",") if count.isdigit()),
        reasons=", ".join(dict.fromkeys(reasons)),
    )
