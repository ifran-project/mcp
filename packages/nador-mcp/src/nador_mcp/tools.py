"""What the NADOR MCP server does: each public method of ``NadorTools`` is one tool.

How to read a tool:

* its parameters, with their limits (``Field(ge=..., le=...)``) and descriptions, become the tool's ``inputSchema``:
  the client checks a call against it, and the model sees the limits before calling;
* its return type, a model of ``results.py``, becomes its ``outputSchema``;
* its docstring is the description the model reads to choose the tool;
* a failure the agent can fix (unknown metric, no section open, Prometheus unreachable...) raises ``ToolError``: the
  agent receives the message as a tool error (``isError``) and can try again differently.

State shared between calls (an experiment being recorded, a handover being watched, an iperf3 setup) is kept under
an explicit handle that a tool returns and the next calls take, as the MCP specification recommends: the server
keeps no hidden per-connection state. Handles last until the server stops.

Every answer is bounded (time window, series, lines, points), so an agent cannot overload Prometheus or Loki or flood
its own context, and says what it was computed from (query, selector, time range), so its conclusions can be checked.
"""

import asyncio
import json
import math
import re
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from ifran.deployment import ProvisioningManagement, RANManagement, UEManagement
from ifran.deployment.base import BaseManagement
from ifran.models.deployment import DeploymentModel
from ifran.utils.utils import ReferenceNotFoundError
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from nador.artifacts import ExperimentRun, iperf_summary
from nador.artifacts.loki_export import log_query, query_logs, ran_log_filter
from nador.artifacts.metrics_check_cli import check_targets, summarize_query
from nador.artifacts.prometheus_export import http_json, load_queries, query_range
from nador.artifacts.ssh_tunnel import loki_connection, prometheus_connection
from nador.artifacts.timeline import safe_name
from nador.artifacts.ue_sampler import inventory_record
from nador.config import CONTROLLER_METRICS, METRIC_GROUPS, metric_path
from nador.deployment import MonitoringManagement
from nador.handover import HandoverWatch
from nador.mcp import results
from nador.probes import HOST_PROBES
from nador.traffic import Iperf

KUBECONFIG = "/etc/kubernetes/admin.conf"
MAX_POINTS = 120  # per series
MAX_LINE_CHARS = 500  # per log line

# The parameters several tools share, with their limits
Minutes = Annotated[int, Field(ge=1, le=60, description="How many minutes back, up to now")]
Metric = Annotated[str, Field(description="A metric name of the profile, as get_probe_status lists them (rtt...)")]
ExperimentHandle = Annotated[str, Field(description="The experiment handle start_experiment returned")]


@dataclass
class Experiment:
    """An experiment being recorded, and its open section if there is one."""

    run: ExperimentRun
    section: tuple[str, AbstractContextManager[None]] | None = None


@dataclass
class Traffic:
    """An iperf3 setup: the server and the client UEs it can run tests from."""

    iperf: Iperf
    tests: int = 0


class NadorTools:
    """The tools of the NADOR MCP server, on one deployment.

    ``monitoring`` is the deployed monitoring. Prometheus and Loki are reached through SSH tunnels to the Kubernetes
    control node, or directly at ``prometheus_url`` and ``loki_url``. Experiment runs are written and read under
    ``runs``, with ``run_options`` (``RunOptions`` fields); every change a tool makes is kept in ``changes`` and in
    ``nador_changes.jsonl`` of the runs folder.
    """

    def __init__(
        self,
        monitoring: MonitoringManagement,
        *,
        runs: str | Path = "results",
        prometheus_url: str | None = None,
        loki_url: str | None = None,
        run_options: dict[str, Any] | None = None,
    ) -> None:
        self.monitoring = monitoring
        self.runs = Path(runs)
        self.prometheus_url = prometheus_url
        self.loki_url = loki_url
        self.run_options = run_options or {}
        self.catalog = {query["name"]: query["query"] for query in load_queries(None)}
        self.changes: list[dict[str, Any]] = []
        # The state kept between calls, by handle
        self._experiments: dict[str, Experiment] = {}
        self._watches: dict[str, HandoverWatch] = {}
        self._traffic: dict[str, Traffic] = {}

    @property
    def changes_file(self) -> Path:
        """Where every change is kept, across restarts."""
        return self.runs / "nador_changes.jsonl"

    # --- context (served as resources) -----------------------------------------------------------------------------

    def profile(self) -> dict[str, Any]:
        """The monitoring profile as deployed: metrics, targets, images (no chart values)."""
        return self.monitoring.deployment_model.monitoring.model_dump(mode="json", exclude={"components"})

    def network(self) -> dict[str, Any]:
        """The 5G network NADOR monitors: core and RAN components, nodes and UEs (no credentials or tokens)."""
        model = self.monitoring.deployment_model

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
            "nodes": sorted(model.nodes),
            "kubernetes_control_node": model.params.k8s.master_node,
            "core": components(model.core),
            "ran": components(model.ran),
            "ues": sorted(self.monitoring.metamodel.ues),
        }

    # --- metrics ---------------------------------------------------------------------------------------------------

    def list_metrics(
        self, contains: Annotated[str, Field(description="Keep the names that contain this text")] = ""
    ) -> results.MetricList:
        """List the metrics query_metric can read, with their PromQL."""
        names = [name for name in self.catalog if contains.lower() in name.lower()]
        metrics = [results.CatalogMetric(name=name, query=self.catalog[name]) for name in names]
        return results.MetricList(count=len(metrics), metrics=metrics)

    async def query_metric(
        self,
        name: Annotated[str, Field(description="A metric name from list_metrics")],
        minutes: Minutes = 5,
        labels: Annotated[dict[str, str] | None, Field(description="Keep the series with these labels")] = None,
        max_series: Annotated[int, Field(ge=1, le=50, description="At most this many series")] = 20,
    ) -> results.MetricValues:
        """Read the last minutes of a catalog metric, at most 120 points per series."""
        if name not in self.catalog:
            raise ToolError(f"Unknown metric {name!r}: list_metrics gives the metric names")
        end = time.time()
        start = end - minutes * 60
        step = max(1, minutes * 60 // MAX_POINTS)
        query = self.catalog[name]
        async with self._prometheus() as url:
            payload = await _prometheus_read(query_range, url, query, start, end, f"{step}s")
        if payload.get("status") != "success":
            raise ToolError(f"Prometheus: {payload.get('error', payload)}")
        wanted = labels or {}
        matching = [
            item for item in payload["data"]["result"] if all(item["metric"].get(k) == v for k, v in wanted.items())
        ]
        series = [
            results.Series(
                labels=item["metric"],
                points=[(float(t), _number(v)) for t, v in item["values"]],
                last=_number(item["values"][-1][1]) if item["values"] else None,
            )
            for item in matching[:max_series]
        ]
        return results.MetricValues(
            metric=name,
            query=query,
            start=start,
            end=end,
            step_s=step,
            series_total=len(matching),
            truncated=len(matching) > max_series,
            series=series,
        )

    async def check_metrics(
        self,
        names: Annotated[list[str] | None, Field(description="Metric names from list_metrics; all if empty")] = None,
        minutes: Minutes = 5,
    ) -> results.MetricsCheck:
        """Check which scrape targets fail and which catalog metrics have data in the last minutes."""
        unknown = sorted(set(names or []) - self.catalog.keys())
        if unknown:
            raise ToolError(f"Unknown metrics: {unknown}; list_metrics gives the metric names")
        end = time.time()
        start = end - minutes * 60
        status: dict[str, list[str]] = {}
        errors: dict[str, str] = {}
        async with self._prometheus() as url:
            targets = await _prometheus_read(check_targets, url)
            for name in names or list(self.catalog):
                try:
                    payload = await _prometheus_read(query_range, url, self.catalog[name], start, end, "15s")
                except ToolError as error:
                    errors[name] = str(error)
                    continue
                summary = summarize_query(payload)
                if summary["status"] == "error":
                    errors[name] = summary["error"]
                else:
                    status.setdefault(summary["status"], []).append(name)
        unhealthy = [target for target in targets["targets"] if target["health"] != "up"]
        return results.MetricsCheck(
            minutes=minutes,
            scrape_targets=results.ScrapeTargets(count=targets["count"], unhealthy=unhealthy),
            metrics=status,
            errors=errors,
        )

    # --- logs ------------------------------------------------------------------------------------------------------

    async def search_logs(
        self,
        *,
        namespace: Annotated[str | None, Field(description="Kubernetes namespace (core, ran...)")] = None,
        pod: Annotated[str | None, Field(description="Beginning of the pod names")] = None,
        container: Annotated[str | None, Field(description="Container name")] = None,
        contains: Annotated[str | None, Field(description="Keep the lines that contain this text")] = None,
        quiet_layers: Annotated[
            list[str] | None,
            Field(description="gNB/CU/DU log layers to quiet (PHY, MAC, RLC, PDCP, RRC, NGAP, F1AP...)"),
        ] = None,
        keep_from: Annotated[
            Literal["info", "warning", "error", "none"],
            Field(description="Lowest level kept of the quiet layers; none leaves them out entirely"),
        ] = "warning",
        minutes: Minutes = 10,
        limit: Annotated[int, Field(ge=1, le=500, description="At most this many lines, the newest")] = 100,
    ) -> results.LogLines:
        """Read the last log lines of the pods, oldest first.

        quiet_layers leaves out the gNB/CU/DU lines of these layers below keep_from, in OCUDU and OAI logs, as an
        experiment run's loki_drop does; use it to see past chatty layers (OCUDU's PHY at info writes a line per slot).
        """
        matchers = [f"namespace={_quote(namespace)}" if namespace else 'namespace=~".+"']
        if pod:
            matchers.append(f"pod=~{_quote(re.escape(pod) + '.*')}")
        if container:
            matchers.append(f"container={_quote(container)}")
        try:
            dropped = ran_log_filter(quiet_layers, keep_from) if quiet_layers else []
        except ValueError as error:
            raise ToolError(str(error)) from error
        selector = log_query("{" + ", ".join(matchers) + "}" + (f" |= {_quote(contains)}" if contains else ""), dropped)
        end_ns = time.time_ns()
        start_ns = end_ns - minutes * 60 * 1_000_000_000
        async with self._loki() as url:
            try:
                records = await asyncio.to_thread(
                    query_logs, url, selector, start_ns, end_ns, limit, direction="backward"
                )
            except (OSError, ValueError, RuntimeError) as error:
                raise ToolError(f"Loki: {error}") from error
        lines = [
            results.LogLine(
                time_ns=int(record["timestamp_ns"]),
                pod=record["labels"].get("pod"),
                container=record["labels"].get("container"),
                line=record["line"][:MAX_LINE_CHARS],
            )
            for record in records
        ]
        return results.LogLines(
            selector=selector,
            dropped_lines_matching=dropped,
            minutes=minutes,
            truncated=len(records) >= limit,
            lines=lines,
        )

    # --- UEs and probes --------------------------------------------------------------------------------------------

    async def get_ue_context(
        self, limit: Annotated[int, Field(ge=1, le=500, description="At most this many UEs")] = 100
    ) -> results.UeContext:
        """Get the UEs the UE mapper knows (IMSI, IP, slice, tunnels...) and the RNTI of each in the RAN."""
        model = self.monitoring.deployment_model
        if not model.monitoring.needs_session_stack:
            raise ToolError("The UE mapper is not deployed: deploy a session metric (rtt, throughput...) first")
        path = (
            f"/api/v1/namespaces/{model.monitoring.namespace}/services/http:ue-mapper-api:8080/proxy/"
            f"inventory/ues?limit={limit}"
        )
        inventory = inventory_record(json.loads(await self._kubectl("get", "--raw", path)), limit)
        rntis = []
        if model.monitoring.metrics.ran_kpis or model.monitoring.metrics.csi:
            async with self._prometheus() as url:
                payload = await _prometheus_read(http_json, f"{url.rstrip('/')}/api/v1/query", {"query": "ran_ue_info"})
            rntis = [item["metric"] for item in payload.get("data", {}).get("result", [])]
        return results.UeContext(inventory=inventory, rntis=rntis)

    def get_probe_status(self) -> results.ProbeStatus:
        """Get each metric of the profile: running, and whether start_metric and stop_metric can switch it."""
        metrics = self.monitoring.deployment_model.monitoring.metrics
        states = [
            results.ProbeState(
                metric=name,
                profile_path=metric_path(name),
                running=metrics.running(name),
                switchable=name in CONTROLLER_METRICS or name in HOST_PROBES,
            )
            for names in METRIC_GROUPS.values()
            for name in names
            if metrics.available(name)
        ]
        return results.ProbeStatus(metrics=states)

    async def start_metric(
        self,
        metric: Metric,
        imsis: Annotated[list[str] | None, Field(description="Only these UEs (IMSIs)")] = None,
        slices: Annotated[list[str] | None, Field(description="Only these slices (SST-SD)")] = None,
        at: Annotated[list[str] | None, Field(description="Only at these RAN or UPF components")] = None,
    ) -> results.MetricState:
        """Start a deployed probe metric, or change its scope (UEs, slices, gNB/UPF), without reinstalling it."""
        try:
            await self.monitoring.start(metric, imsis=imsis, slices=slices, at=at, quiet=True)
        except ValueError as error:
            raise ToolError(str(error)) from error
        return self._metric(metric)

    async def stop_metric(self, metric: Metric) -> results.MetricState:
        """Stop a deployed probe metric; start_metric resumes it."""
        try:
            await self.monitoring.stop(metric, quiet=True)
        except ValueError as error:
            raise ToolError(str(error)) from error
        return self._metric(metric)

    async def deploy_metric(
        self,
        metric: Metric,
        options: Annotated[
            dict[str, Any] | bool,
            Field(description="Every option of the metric, as in monitoring.yaml; true for a metric without options"),
        ] = True,
    ) -> results.MetricState:
        """Deploy a metric on the running monitoring, or redeploy it with new options (reinstalls its Helm releases)."""
        try:
            await self.monitoring.deploy_probe(metric, options, quiet=True)
        except ValueError as error:
            raise ToolError(str(error)) from error
        return self._metric(metric)

    async def remove_metric(self, metric: Metric) -> results.MetricState:
        """Remove a metric: uninstall the Helm releases nothing else needs; its data stops."""
        try:
            await self.monitoring.remove_probe(metric, quiet=True)
        except ValueError as error:
            raise ToolError(str(error)) from error
        return self._metric(metric)

    def metric_state(self, metric: str) -> dict[str, Any] | None:
        """A metric of the profile, for the change record: deployed, running and its options; None if unknown."""
        metrics = self.monitoring.deployment_model.monitoring.metrics
        if metric not in type(metrics).model_fields:
            return None
        options = metrics.get(metric)
        return {
            "deployed": options is not None,
            "running": metrics.running(metric),
            "options": options.model_dump(mode="json") if options is not None else None,
        }

    def _metric(self, metric: str) -> results.MetricState:
        metrics = self.monitoring.deployment_model.monitoring.metrics
        return results.MetricState(
            metric=metric, deployed=metrics.get(metric) is not None, running=metrics.running(metric)
        )

    # --- traffic ---------------------------------------------------------------------------------------------------

    async def setup_traffic(
        self,
        server: Annotated[str, Field(description="The node that runs the iperf3 server")],
        interface: Annotated[str, Field(description="The UEs' tunnel interface (oaitun_ue1, tun_srsue...)")],
        clients: Annotated[list[str], Field(min_length=1, description="The UEs to run tests from")],
        physical_ues: Annotated[bool, Field(description="UE machines reached over SSH, not UE containers")] = False,
    ) -> results.TrafficSetup:
        """Prepare iperf3 between UEs and a server node: install it and find each UE's tunnel address."""
        base = self._ifran()
        try:
            manager = ProvisioningManagement(preceding=base) if physical_ues else UEManagement(preceding=base)
            iperf = await Iperf.setup(manager, server=server, interface=interface, clients=clients)
        except (ValueError, RuntimeError, ReferenceNotFoundError) as error:
            raise ToolError(str(error)) from error
        handle = _handle("traffic")
        self._traffic[handle] = Traffic(iperf)
        return results.TrafficSetup(traffic=handle, server=server, ue_addresses=iperf.ue_ips)

    async def run_traffic(
        self,
        traffic: Annotated[str, Field(description="The handle setup_traffic returned")],
        client: Annotated[str, Field(description="One of the UEs given to setup_traffic")],
        direction: Literal["uplink", "downlink"],
        seconds: Annotated[int, Field(ge=1, le=120, description="Duration of the test")] = 10,
        experiment: Annotated[str | None, Field(description="Save the report in this experiment")] = None,
    ) -> results.TrafficTest:
        """Run an iperf3 test from a UE, uplink or downlink, and return its throughput."""
        setup = self._traffic.get(traffic)
        if setup is None:
            raise ToolError(f"Unknown traffic {traffic!r}: setup_traffic gives one")
        if client not in setup.iperf.ue_ips:
            raise ToolError(f"Unknown client {client!r}: the clients are {sorted(setup.iperf.ue_ips)}")
        run = self._experiment(experiment).run if experiment else None
        report = await setup.iperf.run(client, direction, seconds)
        setup.tests += 1
        name = f"{client}_{direction}_{setup.tests}"
        saved = str(run.save_json(f"{name}.json", report)) if run else None
        return results.TrafficTest(test=name, seconds=seconds, saved=saved, **_throughput(report))

    # --- handover --------------------------------------------------------------------------------------------------

    async def watch_handover(
        self,
        source: Annotated[str, Field(description="The source DU")],
        target: Annotated[str, Field(description="The target DU")],
        cucp: Annotated[str, Field(description="The CU (OAI) or CU-CP (OCUDU) of both DUs")] = "cucp",
    ) -> results.HandoverWatchStarted:
        """Note the RAN containers before an F1 handover from source to target; trigger the handover after this."""
        try:
            watch = await HandoverWatch(
                RANManagement(preceding=self._ifran()), source=source, target=target, cucp=cucp
            ).start()
        except ValueError as error:
            raise ToolError(str(error)) from error
        handle = _handle("watch")
        self._watches[handle] = watch
        return results.HandoverWatchStarted(watch=handle, cucp=cucp, source=source, target=target)

    async def get_handover_report(
        self,
        watch: Annotated[str, Field(description="The handle watch_handover returned")],
        ue: Annotated[
            str, Field(description="The CU UE ID with OAI; the C-RNTI in the source cell (0x4601) with OCUDU")
        ],
    ) -> results.HandoverResult:
        """Get each step of the watched handover, proved or not by a log line, and why the first missing one failed."""
        handover = self._watches.get(watch)
        if handover is None:
            raise ToolError(f"Unknown watch {watch!r}: call watch_handover before triggering the handover")
        identifier: int | str = ue
        if handover.implementation == "oai":
            if not ue.isdigit():
                raise ToolError(f"With OAI, ue is the CU UE ID (a number), not {ue!r}")
            identifier = int(ue)
        report = await handover.report(identifier, quiet=True)
        steps = [
            results.HandoverStep(step=s.key, title=s.title, ok=s.ok, detail=s.detail, evidence=s.evidence)
            for s in report.steps
        ]
        return results.HandoverResult(
            implementation=report.implementation,
            ue=report.ue,
            source=report.source,
            target=report.target,
            success=report.success,
            diagnosis=report.diagnosis,
            steps=steps,
            aftermath=report.aftermath,
            rntis=report.rntis,
            ue_location=report.ue_location,
            restarts=report.restarts,
        )

    # --- experiments -----------------------------------------------------------------------------------------------

    async def start_experiment(
        self, name: Annotated[str, Field(min_length=1, max_length=80, description="Name of the experiment")]
    ) -> results.ExperimentStarted:
        """Start recording an experiment run: setup snapshot, UE context and, at the end, metrics and logs.

        One experiment is recorded at a time; finish_experiment ends it.
        """
        if self._experiments:
            (recording,) = self._experiments
            raise ToolError(f"The experiment {recording!r} is still recording: finish_experiment first")
        directory = self.runs / f"{time.strftime('%Y%m%d-%H%M%S')}-{safe_name(name)}"
        run = ExperimentRun(directory, name=name, monitoring=self.monitoring, **self.run_options)
        await run.__aenter__()
        self._experiments[directory.name] = Experiment(run)
        return results.ExperimentStarted(experiment=directory.name, directory=str(directory))

    def start_section(
        self,
        experiment: ExperimentHandle,
        name: Annotated[str, Field(min_length=1, description="Name of the section (a test, a load level...)")],
    ) -> results.Section:
        """Mark the start of a named section of the experiment; end_section closes it."""
        recording = self._experiment(experiment)
        if recording.section is not None:
            raise ToolError(f"The section {recording.section[0]!r} is open: end_section first")
        section = recording.run.section(name)
        try:
            section.__enter__()
        except ValueError as error:
            raise ToolError(str(error)) from error
        recording.section = (name, section)
        return results.Section(experiment=experiment, section=name, time=time.time())

    def end_section(self, experiment: ExperimentHandle) -> results.Section:
        """Mark the end of the experiment's open section."""
        recording = self._experiment(experiment)
        if recording.section is None:
            raise ToolError("No section is open: start_section first")
        name, section = recording.section
        section.__exit__(None, None, None)
        recording.section = None
        return results.Section(experiment=experiment, section=name, time=time.time())

    async def finish_experiment(self, experiment: ExperimentHandle) -> results.Run:
        """End the experiment (and its open section) and collect its evidence (metrics, logs...); return the run."""
        recording = self._experiment(experiment)
        if recording.section is not None:
            self.end_section(experiment)
        del self._experiments[experiment]
        with suppress(RuntimeError):  # an incomplete collection is recorded in the run's metadata, returned below
            await recording.run.__aexit__(None, None, None)
        return self.read_run(experiment)

    def list_runs(self) -> results.RunList:
        """List the experiment runs of the runs folder, newest first, with their number of warnings."""
        entries = []
        for path in sorted(self.runs.glob("*/experiment_metadata.json"), reverse=True):
            metadata = json.loads(path.read_text())
            entries.append(
                results.RunEntry(
                    run=path.parent.name,
                    name=metadata.get("name"),
                    status=metadata.get("status"),
                    warnings=len(metadata.get("warnings", [])),
                )
            )
        return results.RunList(runs=entries)

    def read_run(
        self, run: Annotated[str, Field(description="A run from list_runs (or an experiment handle)")]
    ) -> results.Run:
        """Read an experiment run: its outcome, warnings, timeline, collection errors, iperf3 results and files."""
        directory = (self.runs / run).resolve()
        if directory.parent != self.runs.resolve() or not (directory / "experiment_metadata.json").is_file():
            raise ToolError(f"Unknown run {run!r}: list_runs gives the runs")
        metadata = json.loads((directory / "experiment_metadata.json").read_text())
        recap = directory / "timeline_recap.txt"
        iperf = iperf_summary(directory)
        return results.Run(
            run=run,
            status=metadata.get("status"),
            warnings=metadata.get("warnings", []),
            metadata=metadata,
            timeline=recap.read_text().splitlines() if recap.is_file() else [],
            iperf=[] if iperf.startswith("No iperf report") else iperf.splitlines(),
            files=sorted(path.name + ("/" if path.is_dir() else "") for path in directory.iterdir()),
        )

    def _experiment(self, handle: str) -> Experiment:
        if handle not in self._experiments:
            raise ToolError(f"No experiment {handle!r} is recording: start_experiment gives one")
        return self._experiments[handle]

    # --- what the tools changed ------------------------------------------------------------------------------------

    def list_changes(
        self, limit: Annotated[int, Field(ge=1, le=1000, description="At most this many, the newest")] = 50
    ) -> results.ChangeList:
        """List what the tools changed since the server started, newest last, with each outcome.

        Starts, stops, deployments and removals of metrics (with the metric's state before and after), iperf3 tests
        and experiments.
        """
        return results.ChangeList(count=len(self.changes), file=str(self.changes_file), changes=self.changes[-limit:])

    def record(self, change: dict[str, Any]) -> None:
        """Keep a change in memory and append it to nador_changes.jsonl in the runs folder."""
        self.changes.append(change)
        self.changes_file.parent.mkdir(parents=True, exist_ok=True)
        with self.changes_file.open("a") as log:
            log.write(json.dumps(change, default=str) + "\n")

    # --- access to Prometheus, Loki and the cluster ----------------------------------------------------------------

    @asynccontextmanager
    async def _prometheus(self) -> AsyncIterator[str]:
        """Prometheus' URL: the given one, or an SSH tunnel open while the context is."""
        async with self._backend("Prometheus", self.prometheus_url, prometheus_connection) as url:
            yield url

    @asynccontextmanager
    async def _loki(self) -> AsyncIterator[str]:
        """Loki's URL: the given one, or an SSH tunnel open while the context is."""
        if not self.monitoring.deployment_model.monitoring.metrics.log_groups and not self.loki_url:
            raise ToolError("No logs are collected: deploy ran_logs, core_logs or host_logs first")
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
                raise ToolError(f"{name} is not reachable: {error}") from error
            yield opened

    def _ifran(self) -> BaseManagement:
        """The deployment as IFRAN's managers take it: without NADOR's monitoring part."""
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


def _handle(kind: str) -> str:
    """A new handle: its kind and a random part (``watch-3f9a1c2b``)."""
    return f"{kind}-{secrets.token_hex(4)}"


async def _prometheus_read(function: Any, *args: Any) -> Any:
    """A read of Prometheus, in a thread; a failure is a tool error, not a crash."""
    try:
        return await asyncio.to_thread(function, *args)
    except (OSError, ValueError) as error:
        raise ToolError(f"Prometheus: {error}") from error


def _number(value: str) -> float | None:
    """A Prometheus value; None for NaN or infinity, which JSON cannot carry."""
    number = float(value)
    return number if math.isfinite(number) else None


def _quote(value: str) -> str:
    """A LogQL string literal."""
    return json.dumps(value)


def _throughput(report: dict[str, Any]) -> dict[str, Any]:
    """Sent and received throughput and retransmissions of an iperf3 report, or its error."""
    if "end" not in report:
        return {"error": report.get("error", "no iperf3 report")}
    sent, received = report["end"].get("sum_sent", {}), report["end"].get("sum_received", {})
    return {
        "sent_mbps": round(sent["bits_per_second"] / 1e6, 2) if "bits_per_second" in sent else None,
        "received_mbps": round(received["bits_per_second"] / 1e6, 2) if "bits_per_second" in received else None,
        "retransmits": sent.get("retransmits"),
    }
