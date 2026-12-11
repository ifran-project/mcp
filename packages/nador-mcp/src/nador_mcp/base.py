"""What every part of NADOR's tools shares.

The monitoring, the actions, the state kept between calls, and the access to Prometheus, Loki and the cluster.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from ifran.deployment import ProvisioningManagement
from ifran.deployment.base import BaseManagement
from ifran.models.deployment import DeploymentModel
from ifran.models.k8s import K8SStatus
from ifran.utils.utils import ReferenceNotFoundError
from mcp.server.mcpserver.exceptions import ToolError
from metamodel_3gpp.models.metamodel import MetaModel
from nador.artifacts import ExperimentRun
from nador.artifacts.prometheus_export import load_queries
from nador.artifacts.ssh_tunnel import loki_connection, prometheus_connection
from nador.deployment import MonitoringManagement
from nador.ran_setup import check_ran_logs, configure_ran_monitoring
from pydantic import Field

from ifran_mcp.actions import ActionRunner, Work, write_atomically
from ifran_mcp.results import Action, ActionList
from ifran_mcp.serving import Cursor, WaitSeconds

if TYPE_CHECKING:
    from nador import analysis
    from nador.handover import HandoverWatch
    from nador.traffic import Iperf

log = logging.getLogger(__name__)

KUBECONFIG = "/etc/kubernetes/admin.conf"
NO_MONITORING = (
    "No monitoring deployed yet: read nador://guide/profiles and nador://network, write a profile, check it with "
    "nador_check_profile, then deploy it with nador_deploy_monitoring"
)


@dataclass
class Experiment:
    """An experiment being recorded across tool calls, the section open in it, and its time limit, if any."""

    run: ExperimentRun
    stack: AsyncExitStack = field(default_factory=AsyncExitStack)  # closing it ends the run
    section: tuple[str, ExitStack] | None = None
    timer: asyncio.Task | None = None

    async def open(self) -> None:
        """Start the run: setup snapshot, UE context, collectors."""
        await self.stack.enter_async_context(self.run)

    def start_section(self, name: str) -> None:
        """Start a named section, ending the one open, if any."""
        self.end_section()
        section = ExitStack()
        section.enter_context(self.run.section(name))
        self.section = (name, section)

    def end_section(self) -> None:
        """End the open section, if any."""
        if self.section is not None:
            self.section[1].close()
            self.section = None

    async def close(self) -> None:
        """End the section and the run, which collects its evidence; an incomplete collection is in its metadata."""
        if self.timer is not None and self.timer is not asyncio.current_task():
            self.timer.cancel()
        self.end_section()
        with suppress(RuntimeError):
            await self.stack.aclose()


class NadorBase:
    """What the tools of the NADOR MCP server share, on one deployment.

    ``monitoring`` is the deployed monitoring, or None before nador_deploy_monitoring, which needs IFRAN's files
    (``metamodel_file`` and ``ifran_model_file``). With ``ifran_model_file``, IFRAN's deployment model file, the network
    is read from that file, again each time it changes. The monitoring model is saved in ``model_file`` after each
    change, when given. Prometheus and Loki are reached through SSH tunnels to the
    Kubernetes control node, or directly at ``prometheus_url`` and ``loki_url``. Experiment runs are written and read
    under ``runs``, with ``run_options`` (``RunOptions`` fields); the actions are recorded in ``nador_actions.jsonl``
    there.
    """

    def __init__(  # noqa: PLR0913 - the options of nador-mcp
        self,
        monitoring: MonitoringManagement | None,
        *,
        runs: str | Path = "results",
        ifran_model_file: str | Path | None = None,
        metamodel_file: str | Path | None = None,
        model_file: str | Path | None = None,
        prometheus_url: str | None = None,
        loki_url: str | None = None,
        run_options: dict[str, Any] | None = None,
    ) -> None:
        self._monitoring = monitoring
        self.runs = Path(runs)
        self.ifran_model_file = Path(ifran_model_file) if ifran_model_file else None
        self.metamodel_file = Path(metamodel_file) if metamodel_file else None
        self.model_file = Path(model_file) if model_file else None
        self._deploying = False
        self._ifran_mtime: tuple[int, int | None] | None = None  # IFRAN's files' mtimes, when last read
        self.prometheus_url = prometheus_url
        self.loki_url = loki_url
        self.run_options = run_options or {}
        self.catalog = {query["name"]: query["query"] for query in load_queries(None)}
        self.actions = ActionRunner("nador", self.runs / "nador_actions.jsonl")
        # The state kept between calls: by handle, and the iperf3 setups by (server, interface, physical UEs)
        self._experiments: dict[str, Experiment] = {}
        self._watches: dict[str, HandoverWatch] = {}
        self._traffic: dict[tuple[str, str, bool], Iperf] = {}  # dropped when IFRAN's network changes
        self._tests = 0  # iperf3 tests run so far, which number them
        self._analysed: dict[str, tuple[float, analysis.Run]] = {}  # runs read for analysis, by run, with their mtime
        self._shifts_found: dict[str, tuple[analysis.Run, list[analysis.Shift]]] = {}

    @property
    def monitoring(self) -> MonitoringManagement:
        """The monitoring, on the network as IFRAN's deployment model file has it now (when that file is given)."""
        if self._monitoring is None:
            raise ToolError(NO_MONITORING)
        if self.ifran_model_file is not None:
            if not self.ifran_model_file.is_file():
                raise ToolError(f"IFRAN's deployment model file {self.ifran_model_file} does not exist")
            mtimes = self._ifran_mtimes()
            if mtimes != self._ifran_mtime:
                network = DeploymentModel.from_yaml_file(str(self.ifran_model_file))
                if _in_cluster(self._monitoring.deployment_model) and not _in_cluster(network):
                    self._forget_monitoring()
                    raise ToolError(
                        "IFRAN's network has no Kubernetes cluster any more, and the monitoring went with it: "
                        f"nador_deploy_monitoring once the network is up again. {NO_MONITORING}"
                    )
                metamodel = (
                    MetaModel.from_yaml_file(str(self.metamodel_file))
                    if self.metamodel_file is not None and self.metamodel_file.is_file()
                    else self._monitoring.metamodel
                )
                base = BaseManagement(metamodel=metamodel, deployment_model=network)
                self._monitoring = MonitoringManagement(
                    preceding=base, config=self._monitoring.deployment_model.monitoring
                )
                self._ifran_mtime = mtimes
                self._traffic.clear()  # a UE deployed again has a new address: set iperf3 up again
        return self._monitoring

    def _ifran_mtimes(self) -> tuple[int, int | None] | None:
        """The modification times of IFRAN's deployment model and metamodel files, read again when they change."""
        if self.ifran_model_file is None:
            return None
        metamodel = self.metamodel_file
        return (
            self.ifran_model_file.stat().st_mtime_ns,
            metamodel.stat().st_mtime_ns if metamodel is not None and metamodel.is_file() else None,
        )

    def _forget_monitoring(self) -> list[str]:
        """No monitoring any more: its model file is kept with the time as a suffix; the kept file, if any."""
        self._monitoring, self._ifran_mtime = None, None
        self._traffic.clear()
        if self.model_file is None or not self.model_file.exists():
            return []
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        kept = self.model_file.rename(
            self.model_file.with_name(f"{self.model_file.stem}.{stamp}{self.model_file.suffix}")
        )
        return [str(kept)]

    def profile(self) -> dict[str, Any]:
        """The monitoring profile as deployed: metrics, targets, images (no chart values)."""
        if self._monitoring is None:
            return {"profile": None, "next": NO_MONITORING}
        return self.monitoring.deployment_model.monitoring.model_dump(mode="json", exclude={"components"})

    def guide(self) -> str:
        """How to write a monitoring profile for nador_check_profile and nador_deploy_monitoring."""
        return (files("nador_mcp") / "profiles.md").read_text(encoding="utf-8")

    def network(self) -> dict[str, Any]:
        """The 5G network NADOR monitors: core and RAN components, nodes and their address, UEs (no credentials)."""
        manager: BaseManagement = self.monitoring if self._monitoring is not None else self._network()
        model = manager.deployment_model

        def components(group: Any) -> dict[str, dict[str, Any]]:
            return {
                name: {
                    "type": str(component.type),
                    "implementation": str(component.implementation),
                    "namespace": component.namespace,
                    "node": component.node_name,
                    "installed": component.is_installed,
                }
                for name, component in group.components.items()
            }

        return {
            "nodes": {
                name: node.ssh_info.hostname if node.ssh_info else None for name, node in sorted(model.nodes.items())
            },
            "kubernetes_control_node": model.params.k8s.master_node,
            "core": components(model.core),
            "ran": components(model.ran),
            "ues": sorted(manager.metamodel.ues),
        }

    async def get_actions(
        self,
        action: Annotated[str | None, Field(description="An action handle, from the tool that started it")] = None,
        cursor: Cursor = None,
        wait_seconds: WaitSeconds = 0,
    ) -> ActionList:
        """An action's state, or what the tools changed (metrics, iperf3 tests, experiments), newest first.

        An action's state says whether it runs, is done or failed, how long it took, why it failed, what it reports.
        To follow a running action, pass its handle and wait_seconds (such as 100) rather than calling again and again.
        """
        if wait_seconds and action is None:
            raise ToolError("wait_seconds needs an action: the handle of the action to wait for")
        if action is not None:
            await self.actions.wait(action, wait_seconds)
        return self.actions.page(action, cursor)

    def _network(self) -> BaseManagement:
        """The network as IFRAN's files have it now, before any monitoring."""
        if self.metamodel_file is None or self.ifran_model_file is None:
            raise ToolError("nador-mcp needs IFRAN's files (--metamodel and --ifran-model) to deploy monitoring")
        for path in (self.metamodel_file, self.ifran_model_file):
            if not path.is_file():
                raise ToolError(f"{path} does not exist: IFRAN writes it (ifran_new_network)")
        try:
            return BaseManagement(
                metamodel=MetaModel.from_yaml_file(str(self.metamodel_file)),
                deployment_model=DeploymentModel.from_yaml_file(str(self.ifran_model_file)),
            )
        except (ValueError, ReferenceNotFoundError) as error:
            raise ToolError(f"IFRAN's files do not read as a network: {error}") from error

    def _save(self) -> bool:
        """Save the monitoring model in model_file, when given: nador-mcp starts from it again."""
        if self.model_file is None or self._monitoring is None:
            return False
        write_atomically(self.model_file, self._monitoring.deployment_model.to_yaml())
        return True

    async def _now(self, tool: str, arguments: dict[str, Any], work: Work) -> Action:
        """Run a short change inline, recorded as an action; what the agent can fix is a tool error."""
        try:
            return await self.actions.run(tool, arguments, work)
        except (ValueError, RuntimeError, ReferenceNotFoundError) as error:
            raise ToolError(str(error)) from error

    def _changing(self, metric: str, change: Callable[[MonitoringManagement], Awaitable[object]]) -> Work:
        """``change(monitoring)`` as action work: it reports the metric's state before and after.

        The monitoring profile it changes is kept, even if IFRAN's file changed meanwhile and the network was re-read.
        """

        async def work() -> dict[str, str]:
            monitoring = self.monitoring
            before = metric_state(monitoring, metric)
            try:
                await change(monitoring)
            finally:
                self.monitoring.deployment_model.monitoring = monitoring.deployment_model.monitoring
                self._save()  # what is deployed now, for the next start of nador-mcp
            return {"before": before, "after": metric_state(monitoring, metric)}

        return work

    def _run_directory(self, run: str) -> Path:
        """A run's folder: an entry of the runs folder, by its name only (it may link to a run kept elsewhere)."""
        directory = self.runs / run
        if run in ("", ".", "..") or Path(run).name != run or not (directory / "experiment_metadata.json").is_file():
            raise ToolError(f"Unknown run {run!r}: nador_list_runs gives the runs")
        return directory

    async def _end_experiment(self, handle: str, why: str | None = None) -> None:
        """End the experiment of ``handle``; ``why`` is recorded in the run's warnings when nobody finished it."""
        recording = self._experiments.pop(handle)
        if why is not None:
            recording.run.metadata.setdefault("warnings", []).append(f"nador-mcp: {why}")
            log.warning("%s %s", handle, why)
        await recording.close()

    def _experiment(self, handle: str) -> Experiment:
        if handle not in self._experiments:
            raise ToolError(f"No experiment {handle!r} is recording: nador_start_experiment gives one")
        return self._experiments[handle]

    @asynccontextmanager
    async def _prometheus(self) -> AsyncIterator[str]:
        """Prometheus' URL: the given one, or an SSH tunnel open while the context is."""
        async with self._backend("Prometheus", self.prometheus_url, prometheus_connection) as url:
            yield url

    @asynccontextmanager
    async def _loki(self) -> AsyncIterator[str]:
        """Loki's URL: the given one, or an SSH tunnel open while the context is."""
        if not self.monitoring.deployment_model.monitoring.metrics.log_groups and not self.loki_url:
            raise ToolError("No logs are collected: nador_set_metric ran_logs, core_logs or host_logs first")
        async with self._backend("Loki", self.loki_url, loki_connection) as url:
            yield url

    @asynccontextmanager
    async def _backend(self, name: str, url: str | None, connection: Any) -> AsyncIterator[str]:
        if url:
            yield url
            return
        async with AsyncExitStack() as stack:
            try:
                opened = await stack.enter_async_context(connection(self.monitoring))
            except (RuntimeError, ValueError, TimeoutError) as error:
                log.warning("%s is not reachable: %s", name, error)
                raise ToolError(f"{name} is not reachable: {error}") from error
            yield opened

    def _ifran(self) -> BaseManagement:
        """The deployment as IFRAN's managers take it: without NADOR's monitoring part.

        With no monitoring deployed, the network as IFRAN's files have it now (iperf3 tests need no monitoring).
        """
        if self._monitoring is None:
            mtimes = self._ifran_mtimes()
            network = self._network()
            if mtimes != self._ifran_mtime:
                self._ifran_mtime = mtimes
                self._traffic.clear()  # a UE deployed again has a new address: set iperf3 up again
            return network
        model = self.monitoring.deployment_model.model_dump(exclude={"monitoring"})
        return BaseManagement(
            metamodel=self.monitoring.metamodel, deployment_model=DeploymentModel.model_validate(model)
        )

    async def _kubectl(self, *args: str) -> str:
        master = self.monitoring.deployment_model.params.k8s.master_node
        if master is None:
            raise ToolError("The deployment has no Kubernetes control node")
        output = await ProvisioningManagement(preceding=self._ifran()).run_node_command(
            command=["kubectl", "--kubeconfig", KUBECONFIG, *args], nodes=[master], become=True, quiet=True
        )
        return str(output)


def _in_cluster(model: DeploymentModel) -> bool:
    """Whether a node of the deployment is in its Kubernetes cluster."""
    return any(node.k8s_status is K8SStatus.IN_CLUSTER for node in model.nodes.values())


def ran_needs(ran: BaseManagement, config: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """What a profile needs in the RAN: the changes NADOR would make to each component (to pass to ifran_configure),
    and what only the user can fix. ``ran`` is a copy of IFRAN's deployment: NADOR's settings are applied to it.
    """  # noqa: D205
    before = {
        name: component.model_dump(mode="json") for name, component in ran.deployment_model.ran.components.items()
    }
    problems = []
    try:
        check_ran_logs(ran, config)
    except ValueError as error:
        problems.append(str(error))
    try:
        configure_ran_monitoring(ran, config)
    except ValueError as error:
        problems.append(str(error))
    components = {}
    for name, component in ran.deployment_model.ran.components.items():
        after = component.model_dump(mode="json")
        changed = {field: value for field, value in after.items() if value != before[name].get(field)}
        if changed:
            components[name] = changed
    return components, problems


def metric_state(monitoring: MonitoringManagement, metric: str) -> str:
    """A metric's state, for the record: off, running, or deployed, stopped."""
    metrics = monitoring.deployment_model.monitoring.metrics
    if metrics.get(metric) is None:
        return "off"
    return "running" if metrics.running(metric) else "deployed, stopped"
