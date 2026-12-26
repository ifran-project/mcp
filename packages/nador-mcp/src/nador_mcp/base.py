"""What NADOR's tools share: the monitoring, the actions, the state kept between calls, Prometheus, Loki, kubectl."""

import asyncio
import logging
import shlex
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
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
from nador.config import DEFAULT_IMAGES
from nador.deployment import MonitoringManagement
from nador.ran_setup import check_ran_logs, configure_ran_monitoring
from pydantic import Field

from ifran_mcp import fronthaul
from ifran_mcp.actions import ActionRunner, Work, archive_with_time, write_atomically
from ifran_mcp.networks import read_deployment_model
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
NO_NETWORK = "No network yet: IFRAN's server makes one (ifran://guide/networks, ifran_new_network)"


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
    """What the tools of the NADOR MCP server share, on one deployment."""

    def __init__(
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
        """Serve ``monitoring`` (None before nador_deploy_monitoring) on the network of IFRAN's files."""
        self._monitoring = monitoring
        self.runs = Path(runs)  # experiment runs, and nador_actions.jsonl
        self.ifran_model_file = Path(ifran_model_file) if ifran_model_file else None  # read again when it changes
        self.metamodel_file = Path(metamodel_file) if metamodel_file else None
        self.model_file = Path(model_file) if model_file else None  # the monitoring model, saved after each change
        self._deploying = False
        self._ifran_times_read: tuple[int, int | None] | None = None  # IFRAN's files' mtimes, when last read
        self.prometheus_url = prometheus_url  # None: an SSH tunnel to the control node
        self.loki_url = loki_url
        self.run_options = run_options or {}  # ExperimentRun options
        self.catalog = {query["name"]: query["query"] for query in load_queries(None)}
        self.actions = ActionRunner("nador", self.runs / "nador_actions.jsonl")
        # The state kept between calls: by handle, and the iperf3 setups by (server, interface, physical UEs)
        self._experiments: dict[str, Experiment] = {}
        self._watches: dict[str, HandoverWatch] = {}
        self._iperf_setups: dict[tuple[str, str, bool], Iperf] = {}  # dropped when IFRAN's network changes
        self._tests_run = 0  # iperf3 tests run so far, which number them
        self._loaded_run: dict[str, tuple[float, analysis.Run]] = {}  # runs read for analysis, by run, with their mtime
        self._shifts_found: dict[str, tuple[analysis.Run, list[analysis.Shift]]] = {}

    @property
    def monitoring(self) -> MonitoringManagement:
        """The deployed monitoring, on the network as IFRAN's file has it now."""
        if self._monitoring is None:
            raise ToolError(NO_MONITORING)
        mtimes = self._ifran_file_times()
        if self.ifran_model_file is not None and mtimes is not None and mtimes != self._ifran_times_read:
            self._monitoring = self._monitoring_on_new_network(self._monitoring, self.ifran_model_file)
            self._ifran_times_read = mtimes
            self._iperf_setups.clear()  # a UE deployed again has a new address: set iperf3 up again
        return self._monitoring

    def _monitoring_on_new_network(self, monitoring: MonitoringManagement, ifran_file: Path) -> MonitoringManagement:
        """The same monitoring on IFRAN's network as read now; forgotten if the cluster is gone."""
        network = read_deployment_model(ifran_file)
        if _has_cluster(monitoring.deployment_model) and not _has_cluster(network):
            self._forget_monitoring()
            raise ToolError(
                "IFRAN's network has no Kubernetes cluster any more, and the monitoring went with it: "
                f"nador_deploy_monitoring once the network is up again. {NO_MONITORING}"
            )
        metamodel = (
            MetaModel.from_yaml_file(str(self.metamodel_file))
            if self.metamodel_file is not None and self.metamodel_file.is_file()
            else monitoring.metamodel
        )
        base = BaseManagement(metamodel=metamodel, deployment_model=network)
        return MonitoringManagement(preceding=base, config=monitoring.deployment_model.monitoring)

    def _ifran_file_times(self) -> tuple[int, int | None] | None:
        """When IFRAN's deployment model and metamodel files last changed; None without IFRAN's file."""
        if self.ifran_model_file is None:
            return None
        if not self.ifran_model_file.is_file():
            raise ToolError(f"IFRAN's deployment model file {self.ifran_model_file} does not exist")
        metamodel = self.metamodel_file
        return (
            self.ifran_model_file.stat().st_mtime_ns,
            metamodel.stat().st_mtime_ns if metamodel is not None and metamodel.is_file() else None,
        )

    def _forget_monitoring(self) -> list[str]:
        """Forget the monitoring, and keep its model file aside with the time as a suffix."""
        self._monitoring, self._ifran_times_read = None, None
        self._iperf_setups.clear()
        return archive_with_time([self.model_file]) if self.model_file else []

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
        if self._monitoring is None and self.ifran_model_file and not self.ifran_model_file.is_file():
            return {"network": None, "next": NO_NETWORK}
        manager: BaseManagement = self.monitoring if self._monitoring is not None else self._network_from_ifran_files()
        model = manager.deployment_model

        def components(group: Any) -> dict[str, dict[str, Any]]:
            """The components of the core or the RAN, as an agent needs them."""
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
        return await self.actions.get_actions(action, cursor, wait_seconds)

    def _network_from_ifran_files(self) -> BaseManagement:
        """The network as IFRAN's files have it now, before any monitoring."""
        if self.metamodel_file is None or self.ifran_model_file is None:
            raise ToolError("nador-mcp needs IFRAN's files (--metamodel and --ifran-model) to deploy monitoring")
        if not self.metamodel_file.is_file() and not self.ifran_model_file.is_file():
            raise ToolError(NO_NETWORK)
        for path in (self.metamodel_file, self.ifran_model_file):
            if not path.is_file():
                raise ToolError(f"{path} does not exist: IFRAN writes it (ifran_new_network)")
        try:
            return BaseManagement(
                metamodel=MetaModel.from_yaml_file(str(self.metamodel_file)),
                deployment_model=read_deployment_model(self.ifran_model_file),
            )
        except (ValueError, ReferenceNotFoundError) as error:
            raise ToolError(f"IFRAN's files do not read as a network: {error}") from error

    def _save_monitoring_model(self) -> bool:
        """Save the monitoring model, when there is a file for it; whether it was saved."""
        if self.model_file is None or self._monitoring is None:
            return False
        write_atomically(self.model_file, self._monitoring.deployment_model.to_yaml())
        return True

    async def _run_now(self, tool: str, arguments: dict[str, Any], work: Work) -> Action:
        """Run a short change inline, recorded as an action; what the agent can fix is a tool error."""
        try:
            return await self.actions.run(tool, arguments, work)
        except (ValueError, RuntimeError, ReferenceNotFoundError) as error:
            raise ToolError(str(error)) from error

    def _metric_change_work(self, metric: str, change: Callable[[MonitoringManagement], Awaitable[object]]) -> Work:
        """``change(monitoring)`` as action work, which reports the metric's state before and after."""

        async def work() -> dict[str, str]:
            """Change the monitoring, then keep and save its profile (even if the network was read again meanwhile)."""
            monitoring = self.monitoring
            before = metric_state(monitoring, metric)
            try:
                await change(monitoring)
            finally:
                self.monitoring.deployment_model.monitoring = monitoring.deployment_model.monitoring
                self._save_monitoring_model()  # what is deployed now, for the next start of nador-mcp
            return {"before": before, "after": metric_state(monitoring, metric)}

        return work

    def _run_folder(self, run: str) -> Path:
        """A run's folder, by its name in the runs folder only."""
        directory = self.runs / run
        if run in ("", ".", "..") or Path(run).name != run or not (directory / "experiment_metadata.json").is_file():
            raise ToolError(f"Unknown run {run!r}: nador_list_runs gives the runs")
        return directory

    async def _end_experiment(self, handle: str, why: str | None = None) -> None:
        """End an experiment; ``why`` goes in the run's warnings when the agent did not finish it."""
        recording = self._experiments.pop(handle)
        if why is not None:
            recording.run.metadata.setdefault("warnings", []).append(f"nador-mcp: {why}")
            log.warning("%s %s", handle, why)
        await recording.close()

    def _get_experiment(self, handle: str) -> Experiment:
        """The experiment recording under ``handle``."""
        if handle not in self._experiments:
            raise ToolError(f"No experiment {handle!r} is recording: nador_start_experiment gives one")
        return self._experiments[handle]

    @asynccontextmanager
    async def _prometheus(self) -> AsyncIterator[str]:
        """Prometheus' URL, or an SSH tunnel to it while the context is open."""
        async with self._url_or_tunnel("Prometheus", self.prometheus_url, prometheus_connection) as url:
            yield url

    @asynccontextmanager
    async def _loki(self) -> AsyncIterator[str]:
        """Loki's URL, or an SSH tunnel to it while the context is open."""
        if not self.monitoring.deployment_model.monitoring.metrics.log_groups and not self.loki_url:
            raise ToolError("No logs are collected: nador_set_metric ran_logs, core_logs or host_logs first")
        async with self._url_or_tunnel("Loki", self.loki_url, loki_connection) as url:
            yield url

    @asynccontextmanager
    async def _url_or_tunnel(self, name: str, url: str | None, connection: Any) -> AsyncIterator[str]:
        """``url``, or an SSH tunnel opened with ``connection``; unreachable is a tool error."""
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

    def _ifran_network(self) -> BaseManagement:
        """The network as IFRAN's managers take it, with or without monitoring deployed."""
        if self._monitoring is None:
            # Read first: it says which of IFRAN's files is missing, before their times are read.
            network = self._network_from_ifran_files()
            mtimes = self._ifran_file_times()
            if mtimes != self._ifran_times_read:
                self._ifran_times_read = mtimes
                self._iperf_setups.clear()  # a UE deployed again has a new address: set iperf3 up again
            return network
        model = self.monitoring.deployment_model.model_dump(exclude={"monitoring"})
        return BaseManagement(
            metamodel=self.monitoring.metamodel, deployment_model=DeploymentModel.model_validate(model)
        )

    async def _kubectl(self, *args: str) -> str:
        """Run kubectl on the Kubernetes control node; return what it printed."""
        master = self.monitoring.deployment_model.params.k8s.master_node
        if master is None:
            raise ToolError("The deployment has no Kubernetes control node")
        output = await ProvisioningManagement(preceding=self._ifran_network()).run_node_command(
            command=["kubectl", "--kubeconfig", KUBECONFIG, *args], nodes=[master], become=True, quiet=True
        )
        return str(output)

    async def _deploy_probe(self, monitoring: MonitoringManagement, metric: str, options: Any) -> None:
        """Deploy one metric with these options, and first the Secret that tcp_flows needs."""
        if metric == "tcp_flows":
            await self._create_identity_secret(monitoring, options["identity_secret"])
        await monitoring.deploy_probe(metric, options, quiet=True)

    async def _create_identity_secret(self, monitoring: MonitoringManagement, name: str) -> None:
        """Create the Kubernetes Secret tcp_flows needs, unless it exists; its random key never leaves the cluster."""
        namespace, secret = shlex.quote(monitoring.deployment_model.monitoring.namespace), shlex.quote(name)
        script = (
            f"export KUBECONFIG={KUBECONFIG}; "
            f"kubectl get secret {secret} -n {namespace} >/dev/null 2>&1 && exit 0; "
            f"kubectl get namespace {namespace} >/dev/null 2>&1 || kubectl create namespace {namespace}; "
            "head -c 32 /dev/urandom | base64 | "
            f"kubectl create secret generic {secret} -n {namespace} --from-file=key=/dev/stdin"
        )
        master = str(monitoring.deployment_model.params.k8s.master_node)
        await ProvisioningManagement(preceding=self._ifran_network()).run_node_command(
            command=["sh", "-c", script], nodes=[master], become=True, quiet=True
        )


def _has_cluster(model: DeploymentModel) -> bool:
    """Whether a node of the deployment is in its Kubernetes cluster."""
    return any(node.k8s_status is K8SStatus.IN_CLUSTER for node in model.nodes.values())


def ran_changes_needed(ran: BaseManagement, config: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """The changes a profile needs in each RAN component (for ifran_configure), and what only the user can fix."""
    for component in ran.deployment_model.ran.components.values():  # ran is a copy: as if not deployed yet
        component.is_installed = False
    before = {
        name: component.model_dump(mode="json") for name, component in ran.deployment_model.ran.components.items()
    }
    if config.metrics.csi is not None:
        _pin_csi_components(ran.deployment_model, config.metrics.csi.components)
    problems = []
    try:
        check_ran_logs(ran, config)
    except ValueError as error:
        problems.append(str(error))
    try:
        configure_ran_monitoring(ran, config)
    except ValueError as error:
        problems.append(str(error))
    if config.metrics.ran_kpis:
        _add_metrics_parser(ran.deployment_model)
    components = {}
    for name, component in ran.deployment_model.ran.components.items():
        after = component.model_dump(mode="json")
        changed = {field: value for field, value in after.items() if value != before[name].get(field)}
        if changed:
            components[name] = changed
    return components, problems


def _add_metrics_parser(model: DeploymentModel) -> None:
    """Ask ifran-mcp's O-RAN 7.2 chart for NADOR's metrics parser: NADOR leaves a component's own chart as it is."""
    for component in model.ran.components.values():
        if fronthaul.has_our_chart(component):
            parser = {"METRICS_PARSER_IMAGE": DEFAULT_IMAGES["oai_gnb_metrics_parser"]}
            component.extra_env_vars = (component.extra_env_vars or {}) | parser


def charts_without_parser(model: DeploymentModel, config: Any) -> list[str]:
    """A warning for each OAI component whose own chart has no metrics parser: ran_kpis gets no radio KPI from it."""
    if not config.metrics.ran_kpis:
        return []
    return [
        f"{name}: ran_kpis finds no metrics-parser container in its custom_chart_path, so it exports no radio KPIs"
        for name, component in model.ran.components.items()
        if str(component.implementation) == "oai"
        and component.custom_chart_path
        and not any(
            "metrics-parser" in file.read_text(encoding="utf-8")
            for file in Path(component.custom_chart_path).glob("templates/*.yaml")
        )
    ]


def _pin_csi_components(model: DeploymentModel, names: list[str]) -> None:
    """Pin each gNB and DU that logs CSI, where its file is read, to a RAN node unless it is pinned already."""
    ran_nodes = [name for name, node in model.nodes.items() if "ran" in map(str, node.roles)]
    for name, component in model.ran.components.items():
        logs_csi = str(component.type) in ("gnb", "du") and (not names or name in names)
        if logs_csi and component.node_name is None and ran_nodes:
            component.node_name = ran_nodes[0]


def peer_as_address(options: Any, model: DeploymentModel) -> Any:
    """A metric's options with a ``peer`` written as a node's name replaced by its address, as NADOR takes it."""
    if not isinstance(options, dict) or options.get("peer") not in model.nodes:
        return options
    node = model.nodes[options["peer"]]
    if node.ssh_info.hostname is None:
        raise ToolError(f"peer: the node {options['peer']} has no address yet: ifran_provision it first")
    return options | {"peer": node.ssh_info.hostname}


def metric_state(monitoring: MonitoringManagement, metric: str) -> str:
    """A metric's state: off, running, or deployed, stopped."""
    metrics = monitoring.deployment_model.monitoring.metrics
    if metrics.get(metric) is None:
        return "off"
    return "running" if metrics.running(metric) else "deployed, stopped"
