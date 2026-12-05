"""What the NADOR MCP server does: each public method of ``NadorTools`` is one tool.

How to read a tool:

* its parameters, with their limits (``Field(ge=..., le=...)``) and descriptions, become the tool's ``inputSchema``:
  the client checks a call against it, and the model sees the limits before calling;
* its return type, a model of ``results.py``, becomes its ``outputSchema``;
* its docstring is the description the model reads to choose the tool;
* a failure the agent can fix (unknown metric, no section open, Prometheus unreachable...) raises ``ToolError``: the
  agent receives the message as a tool error (``isError``) and can try again differently.

The tools are served with the server's name first (``query_metric`` as ``nador_query_metric``), and their messages
name them so. Each tool is one thing an agent wants (check the monitoring, set a metric, run a test), not one step of
NADOR's Python API: the steps it needs (installing iperf3, opening a section of the experiment) are taken for it.

State shared between calls (an experiment being recorded, a handover being watched) is kept under an explicit handle
that a tool returns and the next calls take, as the MCP specification recommends: the server keeps no hidden
per-connection state. Handles last until the server stops.

Every tool that changes something runs as an action of IFRAN's ``ActionRunner``, as IFRAN's own tools do: long ones
(deploying or removing a metric) in the background, with a handle for nador_get_actions; short ones inline. Each is
recorded in ``nador_actions.jsonl`` of the runs folder.

NADOR monitors the network IFRAN deployed and never changes it. Given IFRAN's deployment model file, it reads the
network from it, again whenever IFRAN's server saves it; when a metric needs settings in the RAN, set_metric refuses
it with the exact settings to pass to IFRAN's configure.

Every answer is bounded (time window, series, lines, points), so an agent cannot overload Prometheus or Loki or flood
its own context, and says what it was computed from (query, selector, time range), so its conclusions can be checked.
Long lists (log lines, actions, runs) come in pages: a ``next_cursor`` to pass back as ``cursor``.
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
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from ifran.deployment import ProvisioningManagement, RANManagement, UEManagement
from ifran.deployment.base import BaseManagement
from ifran.models.deployment import DeploymentModel
from ifran.utils.utils import ReferenceNotFoundError
from mcp.server.mcpserver.exceptions import ToolError
from metamodel_3gpp.models.metamodel import MetaModel
from nador import analysis
from nador.artifacts import ExperimentRun, iperf_summary
from nador.artifacts.loki_export import log_query, query_logs, ran_log_filter
from nador.artifacts.metrics_check_cli import check_targets, summarize_query
from nador.artifacts.prometheus_export import http_json, load_queries, query_range, timeseries_path
from nador.artifacts.ssh_tunnel import loki_connection, prometheus_connection
from nador.artifacts.timeline import safe_name
from nador.artifacts.ue_sampler import inventory_record
from nador.config import (
    CONTROLLER_METRICS,
    GROUP_OF,
    METRIC_GROUPS,
    Metrics,
    metric_path,
    profile_key,
    validate_deployment,
)
from nador.deployment import MonitoringManagement
from nador.handover import HandoverWatch
from nador.probes import HOST_PROBES
from nador.ran_setup import check_ran_logs, configure_ran_monitoring
from nador.traffic import Iperf
from pydantic import Field

from ifran_mcp.actions import ActionRunner, Work
from ifran_mcp.results import Action, ActionList
from ifran_mcp.serving import PAGE, Cursor, WaitSeconds, next_cursor, page_start
from nador_mcp import results

KUBECONFIG = "/etc/kubernetes/admin.conf"
MAX_POINTS = 120  # per series
MAX_LINE_CHARS = 500  # per log line

# The parameters several tools share, with their limits
Minutes = Annotated[int, Field(ge=1, le=60, description="How many minutes back, up to now")]
Metric = Annotated[str, Field(description="A metric of the profile, as nador_get_monitoring lists them (rtt...)")]
ExperimentHandle = Annotated[str, Field(description="The experiment handle nador_start_experiment returned")]
RunName = Annotated[str, Field(description="A run from nador_list_runs")]
Window = Annotated[
    str | None,
    Field(
        description='A section of the run, "start:end" in seconds from its first section such as "12:30", or none '
        "for the whole run"
    ),
]
MAX_TRAFFIC_UES = 50  # UEs in one nador_run_traffic call
MAX_INLINE_TRAFFIC_SECONDS = 120  # longer batches of iperf3 tests run in the background
RAN_METRICS = ("ran_kpis", "csi")  # the metrics that need settings in the RAN, applied before it is deployed
ProfileYAML = Annotated[str, Field(description="The monitoring profile (YAML), as nador://guide/profiles describes")]
NO_MONITORING = (
    "No monitoring deployed yet: read nador://guide/profiles and nador://network, write a profile, check it with "
    "nador_check_profile, then deploy it with nador_deploy_monitoring"
)


@dataclass
class Experiment:
    """An experiment being recorded, and the section nador_mark_section opened, if one is open."""

    run: ExperimentRun
    section: tuple[str, AbstractContextManager[None]] | None = None

    def end_section(self) -> None:
        """End the marked section, if one is open."""
        if self.section is not None:
            self.section[1].__exit__(None, None, None)
            self.section = None


@dataclass
class Traffic:
    """An iperf3 setup: the server and the client UEs it can run tests from."""

    iperf: Iperf
    tests: int = 0


class NadorTools:
    """The tools of the NADOR MCP server, on one deployment.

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
        self._ifran_mtime: float | None = None
        self.prometheus_url = prometheus_url
        self.loki_url = loki_url
        self.run_options = run_options or {}
        self.catalog = {query["name"]: query["query"] for query in load_queries(None)}
        self.actions = ActionRunner("nador", self.runs / "nador_actions.jsonl")
        # The state kept between calls: by handle, and the iperf3 setups by (server, interface, physical UEs)
        self._experiments: dict[str, Experiment] = {}
        self._watches: dict[str, HandoverWatch] = {}
        self._traffic: dict[tuple[str, str, bool], Traffic] = {}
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
            mtime = self.ifran_model_file.stat().st_mtime
            if mtime != self._ifran_mtime:
                network = DeploymentModel.from_yaml_file(str(self.ifran_model_file))
                base = BaseManagement(metamodel=self._monitoring.metamodel, deployment_model=network)
                self._monitoring = MonitoringManagement(
                    preceding=base, config=self._monitoring.deployment_model.monitoring
                )
                self._ifran_mtime = mtime
        return self._monitoring

    # --- context (served as resources) -----------------------------------------------------------------------------

    def profile(self) -> dict[str, Any]:
        """The monitoring profile as deployed: metrics, targets, images (no chart values)."""
        if self._monitoring is None:
            return {"profile": None, "next": NO_MONITORING}
        return self.monitoring.deployment_model.monitoring.model_dump(mode="json", exclude={"components"})

    def guide(self) -> str:
        """How to write a monitoring profile for nador_check_profile and nador_deploy_monitoring."""
        return (files("nador_mcp") / "profiles.md").read_text(encoding="utf-8")

    def network(self) -> dict[str, Any]:
        """The 5G network NADOR monitors: core and RAN components, nodes and UEs (no credentials or tokens)."""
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
            "nodes": sorted(model.nodes),
            "kubernetes_control_node": model.params.k8s.master_node,
            "core": components(model.core),
            "ran": components(model.ran),
            "ues": sorted(manager.metamodel.ues),
        }

    # --- metrics ---------------------------------------------------------------------------------------------------

    async def query_metric(
        self,
        name: Annotated[str, Field(description="A catalog metric, as nador_get_monitoring lists them")],
        minutes: Minutes = 5,
        labels: Annotated[dict[str, str] | None, Field(description="Keep the series with these labels")] = None,
        max_series: Annotated[int, Field(ge=1, le=50, description="At most this many series")] = 20,
    ) -> results.MetricValues:
        """Read the last minutes of a catalog metric, at most 120 points per series."""
        if name not in self.catalog:
            raise ToolError(f"Unknown metric {name!r}: nador_get_monitoring(contains=...) lists the catalog metrics")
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

    def get_monitoring(
        self, contains: Annotated[str, Field(description="Keep the catalog metrics whose name contains this")] = ""
    ) -> results.Monitoring:
        """What is monitored and what can be read, at once and without querying anything.

        The profile's metrics (what nador_set_metric switches): whether each runs and can be stopped and started
        without reinstalling. The catalog metrics: the names nador_query_metric reads.
        """
        metrics = self.monitoring.deployment_model.monitoring.metrics
        profile = [
            results.ProbeState(
                metric=name,
                profile_path=metric_path(name),
                running=metrics.running(name),
                switchable=name in CONTROLLER_METRICS or name in HOST_PROBES,
            )
            for group in METRIC_GROUPS.values()
            for name in group
            if metrics.available(name)
        ]
        catalog = [name for name in self.catalog if contains.lower() in name.lower()]
        return results.Monitoring(profile=profile, catalog=catalog, catalog_total=len(self.catalog))

    async def check_monitoring(
        self,
        names: Annotated[
            list[str] | None,
            Field(description="Only these catalog metrics; all of them when not given, one Prometheus query each"),
        ] = None,
        minutes: Minutes = 5,
    ) -> results.MonitoringCheck:
        """Check that the monitoring works: the failing scrape targets, and which catalog metrics have data."""
        unknown = sorted(set(names or []) - self.catalog.keys())
        if unknown:
            raise ToolError(f"Unknown catalog metrics: {unknown}; nador_get_monitoring lists them")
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
        return results.MonitoringCheck(
            minutes=minutes,
            scrape_targets=results.ScrapeTargets(count=targets["count"], unhealthy=unhealthy),
            catalog=status,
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
        limit: Annotated[int, Field(ge=1, le=500, description="Lines in a page")] = 100,
        cursor: Cursor = None,
    ) -> results.LogLines:
        """Read the last log lines of the pods, oldest first; next_cursor gives the page of older lines.

        It searches Loki: across pods and containers, and back in time, even for pods that restarted since. For the
        current log of one component, without monitoring, IFRAN's ifran_get_logs reads it from Kubernetes.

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
        now = time.time_ns()
        start_ns = now - minutes * 60 * 1_000_000_000
        end_ns = page_start(cursor) or now  # a cursor is the time of the oldest line read so far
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
            lines=lines,
            next_cursor=str(min(line.time_ns for line in lines)) if len(records) >= limit else None,
        )

    # --- UEs and metrics -------------------------------------------------------------------------------------------

    async def get_ue_context(
        self, limit: Annotated[int, Field(ge=1, le=500, description="At most this many UEs")] = 100
    ) -> results.UeContext:
        """Get the UEs the UE mapper knows (IMSI, IP, slice, tunnels...) and the RNTI of each in the RAN."""
        model = self.monitoring.deployment_model
        if not model.monitoring.needs_session_stack:
            raise ToolError("The UE mapper is not deployed: set a session metric (rtt, throughput...) running first")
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

    async def set_metric(  # noqa: PLR0913 - the scope of a metric
        self,
        metric: Metric,
        *,
        running: Annotated[bool, Field(description="false stops it; true deploys or starts it")] = True,
        options: Annotated[
            dict[str, Any] | bool | None,
            Field(
                description="Deploy (or redeploy) it with every option of the metric, as in monitoring.yaml; true for "
                "a metric without options. Not needed to start a deployed metric again"
            ),
        ] = None,
        imsis: Annotated[list[str] | None, Field(description="Only these UEs (IMSIs)")] = None,
        slices: Annotated[list[str] | None, Field(description="Only these slices (SST-SD)")] = None,
        at: Annotated[list[str] | None, Field(description="Only at these RAN or UPF components")] = None,
    ) -> Action:
        """Make a metric run, with this scope (UEs, slices, gNB/UPF), or stop it.

        A deployed metric is started, rescoped or stopped at once, without reinstalling it. A metric not deployed yet,
        or given options, is deployed in the background (Helm releases): nador_get_actions tells when it is done.
        ran_kpis and csi need settings in the RAN first: set_metric refuses them with the settings to apply with
        ifran_configure (layer ran) before IFRAN deploys the RAN; nador_get_ran_settings gives them without trying.
        """
        if metric not in Metrics.model_fields:
            raise ToolError(f"Unknown metric {metric!r}: nador_get_monitoring lists the metrics of the profile")
        deployed = self.monitoring.deployment_model.monitoring.metrics.get(metric) is not None
        scope = {"imsis": imsis, "slices": slices, "at": at}
        arguments = {"metric": metric, "running": running, "options": options, **scope}
        if not running:
            if not deployed:
                raise ToolError(f"{metric} is not deployed: there is nothing to stop")
            change = self._changing(metric, lambda m: m.stop(metric, quiet=True))
            return await self._now("set_metric", arguments, change)
        if deployed and options is None:
            change = self._changing(metric, lambda m: m.start(metric, imsis=imsis, slices=slices, at=at, quiet=True))
            return await self._now("set_metric", arguments, change)
        options = True if options is None else options
        if metric in RAN_METRICS:
            needed = self._ran_settings(metric, options)
            if needed.problems:
                raise ToolError(f"{metric} needs what only you can fix in the RAN: " + "; ".join(needed.problems))
            if needed.ifran_configure:
                raise ToolError(
                    f"{metric} needs settings in the RAN first. Call ifran_configure with "
                    f"{json.dumps(needed.ifran_configure)} (the RAN must not be installed: ifran_remove(layer='ran') "
                    "first if it is), deploy it with ifran_deploy(layer='ran'), then call nador_set_metric again"
                )

        async def deploy(monitoring: MonitoringManagement) -> None:
            await monitoring.deploy_probe(metric, options, quiet=True)
            if any(scope.values()):
                await monitoring.start(metric, imsis=imsis, slices=slices, at=at, quiet=True)

        return self.actions.start("set_metric", arguments, self._changing(metric, deploy))

    async def remove_metric(self, metric: Metric) -> Action:
        """Remove a metric: uninstall the Helm releases nothing else needs, in the background; its data stops."""
        if not self.monitoring.deployment_model.monitoring.metrics.available(metric):
            raise ToolError(f"{metric} is not deployed: nador_get_monitoring lists the deployed metrics")
        work = self._changing(metric, lambda m: m.remove_probe(metric, quiet=True))
        return self.actions.start("remove_metric", {"metric": metric}, work)

    async def get_actions(
        self,
        action: Annotated[str | None, Field(description="An action handle, from the tool that started it")] = None,
        cursor: Cursor = None,
        wait_seconds: WaitSeconds = 0,
    ) -> ActionList:
        """An action's state, or what the tools changed (metrics, iperf3 tests, experiments), newest first.

        An action's state says whether it runs, is done or failed, how long it took, why it failed, what it reports.
        To follow a running action, pass its handle and wait_seconds (such as 300) rather than calling again and again.
        """
        if wait_seconds and action is None:
            raise ToolError("wait_seconds needs an action: the handle of the action to wait for")
        if action is not None:
            await self.actions.wait(action, wait_seconds)
        return self.actions.page(action, cursor)

    def get_ran_settings(
        self,
        metric: Annotated[Literal["ran_kpis", "csi"], Field(description="The metric that needs settings in the RAN")],
        options: Annotated[
            dict[str, Any] | bool, Field(description="Every option of the metric, as in monitoring.yaml")
        ] = True,
    ) -> results.RanSettings:
        """The settings the RAN needs for ran_kpis or csi, as ifran_configure arguments, and what only you can fix.

        NADOR never changes the RAN: apply them with ifran_configure before IFRAN deploys the RAN, then
        nador_set_metric deploys the metric. satisfied says whether IFRAN's deployment model has them already.
        """
        return self._ran_settings(metric, options)

    def _ran_settings(self, metric: str, options: dict[str, Any] | bool) -> results.RanSettings:
        data = self.monitoring.deployment_model.monitoring.model_dump(mode="python")
        data["metrics"][GROUP_OF[metric]][profile_key(metric)] = options
        try:
            config = validate_deployment(data, explicit=True)
        except ValueError as error:
            raise ToolError(f"Invalid options for {metric}: {error}") from error
        components, problems = _ran_needs(self._ifran(), config)
        return results.RanSettings(
            metric=metric,
            satisfied=not components and not problems,
            ifran_configure={"layer": "ran", "components": components} if components else None,
            problems=problems,
        )

    # --- deploying the monitoring ----------------------------------------------------------------------------------

    def check_profile(self, profile: ProfileYAML) -> results.ProfileCheck:
        """Check a monitoring profile against the network IFRAN deployed, without deploying anything.

        It parses the profile as NADOR does (every metric written out, every option), finds each target in the
        network, and says which RAN settings ran_kpis or csi need first (as ifran_configure arguments). It answers
        with the problems to fix, warnings, and the metrics and targets it would deploy. Read nador://guide/profiles.
        """
        return self._check(profile)[0]

    async def deploy_monitoring(self, profile: ProfileYAML) -> Action:
        """Deploy NADOR's monitoring on the network with this profile, once nador_check_profile finds no problem.

        Only when no monitoring is deployed yet; afterwards nador_set_metric and nador_remove_metric change it. Deploy
        it after the RAN and before the UEs attach, so the session sniffers see them. It runs in the background (Helm
        releases, a few minutes): follow it with nador_get_actions(action=..., wait_seconds=300).
        """
        if self._monitoring is not None or self._deploying:
            raise ToolError("Monitoring is deployed already: nador_set_metric and nador_remove_metric change it")
        result, monitoring = self._check(profile)
        if not result.ok or monitoring is None:
            raise ToolError("nador_check_profile finds problems: " + "; ".join(result.problems))
        self._deploying = True

        async def work() -> dict[str, str]:
            try:
                await monitoring.deploy(quiet=True)
            finally:
                self._deploying = False
            self._monitoring = monitoring
            self._ifran_mtime = self.ifran_model_file.stat().st_mtime if self.ifran_model_file else None
            output = {"metrics": ", ".join(result.metrics), "targets": ", ".join(result.targets)}
            if self._save():
                output["model"] = str(self.model_file)
            if result.warnings:
                output["warnings"] = "; ".join(result.warnings)
            return output

        return self.actions.start("deploy_monitoring", {"metrics": result.metrics}, work)

    def _check(self, profile: str) -> tuple[results.ProfileCheck, MonitoringManagement | None]:
        """The check of a profile, and the monitoring it would deploy when there is no problem."""

        def refused(*problems: str) -> tuple[results.ProfileCheck, None]:
            return results.ProfileCheck(ok=False, problems=list(problems), warnings=[], metrics=[], targets=[]), None

        config, parse_problems = self._parsed(profile)
        if config is None:
            return refused(*parse_problems)
        network = self._network()
        ran = network.deployment_model.ran.components
        not_installed = sorted(name for name, component in ran.items() if not component.is_installed)
        # What the RAN needs, as if it were not deployed yet: the settings to apply before (re)deploying it
        undeployed = self._network()
        for component in undeployed.deployment_model.ran.components.values():
            component.is_installed = False
        components, problems = _ran_needs(undeployed, config)
        if components:
            before = (
                "ifran_deploy(layer='ran')"
                if len(not_installed) == len(ran)
                else (
                    "ifran_remove(layer='ran') first, since the RAN is deployed without them, then "
                    "ifran_deploy(layer='ran')"
                )
            )
            problems.append(
                "ran_kpis or csi need settings in the RAN, applied before it is deployed. Call ifran_configure with "
                f"{json.dumps({'layer': 'ran', 'components': components})}, then {before}, then check the profile "
                "again"
            )
        if not_installed:
            problems.append(
                f"The RAN is not deployed ({', '.join(not_installed)}): ifran_deploy(layer='ran') first; monitoring "
                "watches deployed components"
            )
            return refused(*problems)
        try:
            monitoring = MonitoringManagement(preceding=network, config=config)
            plan = monitoring.plan()
        except (ValueError, KeyError, ReferenceNotFoundError) as error:
            return refused(*problems, f"targets: {error}")
        warnings = []
        attached = sorted(
            name for name, ue in network.deployment_model.ues.items() if getattr(ue, "is_installed", False)
        )
        if attached and config.needs_session_stack:
            warnings.append(
                f"UEs already attached ({', '.join(attached)}): the NGAP and PFCP sniffers only see sessions set up "
                "after monitoring is deployed; ifran_remove(layer='ues') then ifran_deploy(layer='ues') afterwards"
            )
        metrics = [name for name in Metrics.model_fields if config.metrics.get(name) is not None]
        targets = [f"{target.component} ({target.role or 'scraped'})" for target in plan.targets]
        return (
            results.ProfileCheck(
                ok=not problems, problems=problems, warnings=warnings, metrics=metrics, targets=targets
            ),
            None if problems else monitoring,
        )

    def _parsed(self, profile: str) -> tuple[Any, list[str]]:
        """The profile as NADOR reads it (every metric and option written out), or why it cannot be read."""
        if self._monitoring is not None:
            return None, ["Monitoring is deployed already: nador_set_metric and nador_remove_metric change it"]
        try:
            data = yaml.safe_load(profile)
        except yaml.YAMLError as error:
            return None, [f"profile: not valid YAML: {error}"]
        if not isinstance(data, dict):
            return None, ["profile: a mapping, with namespace, metrics and targets (nador://guide/profiles)"]
        try:
            return validate_deployment(data, source="Invalid profile", explicit=True), []
        except ValueError as error:
            return None, [line.strip(" -") for line in str(error).splitlines()[1:]] or [str(error)]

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
        self._monitoring.output(deployment_model_file=str(self.model_file))
        return True

    async def _now(self, tool: str, arguments: dict[str, Any], work: Work) -> Action:
        """Run a short change inline, recorded as an action; what the agent can fix is a tool error."""
        try:
            return await self.actions.run(tool, arguments, work)
        except (ValueError, RuntimeError, ReferenceNotFoundError) as error:
            raise ToolError(str(error)) from error

    def _changing(self, metric: str, change: Any) -> Work:
        """``change(monitoring)`` as action work: it reports the metric's state before and after.

        The monitoring profile it changes is kept, even if IFRAN's file changed meanwhile and the network was re-read.
        """

        async def work() -> dict[str, str]:
            monitoring = self.monitoring
            before = _state(monitoring, metric)
            try:
                await change(monitoring)
            finally:
                self.monitoring.deployment_model.monitoring = monitoring.deployment_model.monitoring
                self._save()  # what is deployed now, for the next start of nador-mcp
            return {"before": before, "after": _state(monitoring, metric)}

        return work

    # --- traffic ---------------------------------------------------------------------------------------------------

    async def run_traffic(  # noqa: PLR0913 - iperf3 tests and where they run
        self,
        clients: Annotated[
            list[str], Field(min_length=1, max_length=MAX_TRAFFIC_UES, description="The UEs to test from")
        ],
        directions: Annotated[
            list[Literal["uplink", "downlink"]],
            Field(min_length=1, max_length=2, description="uplink, downlink or both, for each UE"),
        ],
        *,
        server: Annotated[str, Field(description="The node that runs the iperf3 server")],
        interface: Annotated[str, Field(description="The UEs' tunnel interface (oaitun_ue1, tun_srsue...)")],
        seconds: Annotated[int, Field(ge=1, le=120, description="Duration of each test")] = 10,
        physical_ues: Annotated[bool, Field(description="UE machines reached over SSH, not UE containers")] = False,
        experiment: Annotated[
            str | None, Field(description="Record each test, as a section with its report, in this experiment")
        ] = None,
    ) -> results.TrafficRun:
        """Run iperf3 tests from UEs to a server node: for each UE, each direction, one test after the other.

        Each test runs alone, so it measures the most the network gives that UE in that direction. iperf3 is
        installed and the UEs' tunnel addresses found the first time, then reused. Tests lasting at most 120 s in all
        run now and the answer has their throughput; longer, they run in the background and the answer has an action
        handle: nador_get_actions(action=..., wait_seconds=300) gives each test's throughput when they end. In an
        experiment, each test is its own section: a section nador_mark_section opened and left open is ended first,
        so sections never overlap (mark a new one after the tests if the experiment goes on).
        """
        recording = self._experiment(experiment) if experiment else None
        ues = list(dict.fromkeys(clients))  # each UE once, in the order given
        each: list[Literal["uplink", "downlink"]] = list(dict.fromkeys(directions))
        plan: list[tuple[str, Literal["uplink", "downlink"]]] = [(c, d) for c in ues for d in each]
        tests: list[results.TrafficTest] = []

        async def work() -> dict[str, str]:
            setup = await self._traffic_setup(ues, server, interface, physical_ues)
            output = {}
            for client, direction in plan:
                test = await self._traffic_test(setup, recording, client, direction, seconds)
                tests.append(test)
                output[test.test] = _test_line(test)
            return output

        arguments = {"clients": ues, "directions": directions, "server": server, "interface": interface}
        arguments |= {"seconds": seconds, "experiment": experiment}
        if len(plan) * seconds <= MAX_INLINE_TRAFFIC_SECONDS:
            await self._now("run_traffic", arguments, work)
            return results.TrafficRun(tests=tests)
        action = self.actions.start("run_traffic", arguments, work)
        return results.TrafficRun(tests=[], action=action.action, planned=[f"{c} {d}" for c, d in plan])

    async def _traffic_setup(self, clients: list[str], server: str, interface: str, physical_ues: bool) -> Traffic:
        """The iperf3 setup of this server and interface, extended to the UEs it does not know yet."""
        key = (server, interface, physical_ues)
        setup = self._traffic.get(key)
        if setup is None or any(client not in setup.iperf.ue_ips for client in clients):
            every: list[str] = sorted({*clients, *(setup.iperf.ue_ips if setup else [])})
            base = self._ifran()
            manager = ProvisioningManagement(preceding=base) if physical_ues else UEManagement(preceding=base)
            iperf = await Iperf.setup(manager, server=server, interface=interface, clients=every)
            setup = Traffic(iperf, tests=setup.tests if setup else 0)  # the tests keep their numbers
            self._traffic[key] = setup
        return setup

    @staticmethod
    async def _traffic_test(
        setup: Traffic,
        recording: "Experiment | None",
        client: str,
        direction: Literal["uplink", "downlink"],
        seconds: int,
    ) -> results.TrafficTest:
        """One iperf3 test, as its own section of the experiment when there is one."""
        setup.tests += 1
        name = f"{client}_{direction}_{setup.tests}"
        ended = None
        if recording is None:
            report = await setup.iperf.run(client, direction, seconds)
            saved = None
        else:
            if recording.section is not None:
                ended = recording.section[0]
                recording.end_section()
            with recording.run.section(name):
                report = await setup.iperf.run(client, direction, seconds)
            saved = str(recording.run.save_json(f"{name}.json", report))
        return results.TrafficTest(
            test=name,
            seconds=seconds,
            address=setup.iperf.ue_ips[client],
            saved=saved,
            ended_section=ended,
            **_throughput(report),
        )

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
            raise ToolError(f"Unknown watch {watch!r}: call nador_watch_handover before triggering the handover")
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
        self,
        name: Annotated[str, Field(min_length=1, max_length=80, description="Name of the experiment")],
        all_metrics: Annotated[
            bool,
            Field(
                description="Also record every RAN, core and probe metric NADOR's registry lists, not only its "
                "named queries: a larger run that the analysis tools see in full"
            ),
        ] = False,
    ) -> results.ExperimentStarted:
        """Start recording an experiment run: setup snapshot, UE context and, at the end, metrics and logs.

        One experiment is recorded at a time: pass its handle to nador_run_traffic and nador_mark_section, and end it
        with nador_finish_experiment. With all_metrics, the run records every metric of NADOR's metric registry.
        """
        if self._experiments:
            (recording,) = self._experiments
            raise ToolError(f"The experiment {recording!r} is still recording: nador_finish_experiment first")
        directory = self.runs / f"{time.strftime('%Y%m%d-%H%M%S')}-{safe_name(name)}"
        options: dict[str, Any] = {**self.run_options, **({"record_registry_metrics": True} if all_metrics else {})}
        run = ExperimentRun(directory, name=name, monitoring=self.monitoring, **options)

        async def work() -> dict[str, str]:
            await run.__aenter__()
            self._experiments[directory.name] = Experiment(run)
            return {"experiment": directory.name}

        await self._now("start_experiment", {"name": name, "all_metrics": all_metrics}, work)
        return results.ExperimentStarted(experiment=directory.name, directory=str(directory))

    async def mark_section(
        self,
        experiment: ExperimentHandle,
        name: Annotated[
            str | None,
            Field(min_length=1, description="Name of the section (a handover, a load level...); none only ends one"),
        ] = None,
    ) -> results.Section:
        """Mark where a named part of the experiment starts: it ends at the next mark, or when the experiment ends.

        The marks are in the run's timeline, so its metrics and logs can be read part by part.
        """
        recording = self._experiment(experiment)
        ended = recording.section[0] if recording.section else None
        if name is None and ended is None:
            raise ToolError("No section is open: pass a name to start one")

        async def work() -> None:
            recording.end_section()
            if name is not None:
                section = recording.run.section(name)
                section.__enter__()
                recording.section = (name, section)

        await self._now("mark_section", {"experiment": experiment, "name": name}, work)
        return results.Section(experiment=experiment, started=name, ended=ended, time=time.time())

    async def finish_experiment(self, experiment: ExperimentHandle) -> results.Run:
        """End the experiment (and its marked section) and collect its evidence (metrics, logs...); return the run."""
        recording = self._experiment(experiment)

        async def work() -> dict[str, str]:
            del self._experiments[experiment]
            recording.end_section()
            with suppress(RuntimeError):  # an incomplete collection is recorded in the run's metadata, read below
                await recording.run.__aexit__(None, None, None)
            return {"status": str(self.read_run(experiment).status)}

        await self._now("finish_experiment", {"experiment": experiment}, work)
        return self.read_run(experiment)

    def list_runs(self, cursor: Cursor = None) -> results.RunList:
        """List the experiment runs of the runs folder, newest first, with their number of warnings."""
        paths = sorted(self.runs.glob("*/experiment_metadata.json"), reverse=True)
        start = page_start(cursor)
        entries = []
        for path in paths[start : start + PAGE]:
            metadata = json.loads(path.read_text())
            entries.append(
                results.RunEntry(
                    run=path.parent.name,
                    name=metadata.get("name"),
                    status=metadata.get("status"),
                    warnings=len(metadata.get("warnings", [])),
                )
            )
        return results.RunList(runs=entries, next_cursor=next_cursor(start, PAGE, len(paths)))

    def read_run(
        self, run: Annotated[str, Field(description="A run from nador_list_runs (or an experiment handle)")]
    ) -> results.Run:
        """Read an experiment run: its outcome, warnings, timeline, collection errors, iperf3 results and files."""
        directory = self._run_directory(run)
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

    async def find_shifts(
        self,
        run: RunName,
        kind: Annotated[
            Literal["shift", "starts", "stops"],
            Field(description="shift: changes level; starts: begins after the run started; stops: ends before"),
        ] = "shift",
        contains: Annotated[str | None, Field(description="Only series or queries containing this text")] = None,
        cursor: Cursor = None,
    ) -> results.RunShifts:
        """Where each series of a recorded run changes level, starts or stops, found in the series itself.

        No window is taken as a reference, whatever the experiment: a shift splits a series in two parts whose medians
        differ by many times its sample-to-sample noise and by a real share of its query's scale. Each finding is
        evidence to cite (series, query, medians before and after, samples, when); those that stand out most first.
        """
        loaded = await self._analysed_run(run)
        found = await self._shifts(run, loaded)
        counts = {name: sum(shift.kind == name for shift in found) for name in ("shift", "starts", "stops")}
        chosen = [
            s for s in found if s.kind == kind and (not contains or contains in s.about.series + s.about.query_name)
        ]
        start = page_start(cursor)
        return results.RunShifts(
            run=run,
            counts=counts,
            shifts=[_run_shift(shift) for shift in chosen[start : start + PAGE]],
            next_cursor=next_cursor(start, PAGE, len(chosen)),
        )

    async def summarize(
        self,
        run: RunName,
        contains: Annotated[str, Field(min_length=1, description="Only series or queries containing this text")],
        window: Window = None,
        cursor: Cursor = None,
    ) -> results.RunSummaries:
        """Series of a recorded run over a window: samples, range, mean, median, percentiles, spread, trend, gaps."""
        loaded = await self._analysed_run(run)
        rows = await self._analysis(analysis.summarize, loaded, window, contains)
        start = page_start(cursor)
        return results.RunSummaries(
            run=run,
            summaries=[
                results.SeriesSummary(about=_about(row.about), summary=_summary(row))
                for row in rows[start : start + PAGE]
            ],
            next_cursor=next_cursor(start, PAGE, len(rows)),
        )

    async def compare_windows(
        self,
        run: RunName,
        a: Window,
        b: Window,
        contains: Annotated[str | None, Field(description="Only series or queries containing this text")] = None,
        cursor: Cursor = None,
    ) -> results.RunDifferences:
        """Series of a recorded run in two windows you choose, most different first; neither is a reference.

        The change is the median of b minus the median of a, also in the series' noise and as a share of its scale.
        """
        loaded = await self._analysed_run(run)
        rows = await self._analysis(analysis.compare_windows, loaded, a, b, contains)
        start = page_start(cursor)
        return results.RunDifferences(
            run=run,
            differences=[
                results.WindowDifference(
                    about=_about(row.about), a=_summary(row.a), b=_summary(row.b), change=row.change,
                    noise=row.noise, share=row.share,
                )
                for row in rows[start : start + PAGE]
            ],
            next_cursor=next_cursor(start, PAGE, len(rows)),
        )  # fmt: skip

    async def get_timeline(self, run: RunName, window: Window = None, cursor: Cursor = None) -> results.RunTimeline:
        """A recorded run's events in time order: sections, UEs, error bursts in its logs, the shifts standing out most.

        UEs are seen, lost or moved to another gNB; nador_find_shifts gives the evidence of each shift. Events close
        in time are worth reading together (nador_get_around); whether one caused another is checked with another run.
        """
        loaded = await self._analysed_run(run)
        found = await self._shifts(run, loaded)
        events = await self._analysis(analysis.timeline, loaded, found, 30, window)
        return _timeline(run, events, cursor)

    async def get_around(
        self,
        run: RunName,
        offset: Annotated[float, Field(description="The moment: seconds from the run's first section")],
        within: Annotated[float, Field(gt=0, le=300, description="Seconds before and after")] = 5.0,
        cursor: Cursor = None,
    ) -> results.RunTimeline:
        """Everything within a few seconds of a moment of a recorded run, nearest first: every shift, UE, error burst
        and section mark. What changed together with something.
        """  # noqa: D205
        loaded = await self._analysed_run(run)
        found = await self._shifts(run, loaded)
        events = await self._analysis(analysis.around, loaded, offset, within, found)
        return _timeline(run, events, cursor)

    def _run_directory(self, run: str) -> Path:
        """A run's folder: an entry of the runs folder, by its name only (it may link to a run kept elsewhere)."""
        directory = self.runs / run
        if run in ("", ".", "..") or Path(run).name != run or not (directory / "experiment_metadata.json").is_file():
            raise ToolError(f"Unknown run {run!r}: nador_list_runs gives the runs")
        return directory

    async def _analysis(self, function: Any, *args: Any) -> Any:
        """An analysis, in a thread: it reads large runs; a bad window is a tool error that lists the run's sections."""
        try:
            return await asyncio.to_thread(function, *args)
        except ValueError as error:
            raise ToolError(str(error)) from error

    async def _shifts(self, run: str, loaded: analysis.Run) -> list[analysis.Shift]:
        """The run's shifts, computed once per loaded run."""
        if run not in self._shifts_found or self._shifts_found[run][0] is not loaded:
            self._shifts_found[run] = (loaded, await self._analysis(analysis.shifts, loaded))
        return self._shifts_found[run][1]

    async def _analysed_run(self, run: str) -> analysis.Run:
        """The run read for analysis, again only when its series file changed."""
        directory = self._run_directory(run)
        series_file = timeseries_path(directory)  # compressed, or the CSV of a run recorded before
        mtime = series_file.stat().st_mtime if series_file.is_file() else 0.0
        cached = self._analysed.get(run)
        if cached is None or cached[0] != mtime:
            try:
                loaded = await asyncio.to_thread(analysis.load_run, directory)
            except ValueError as error:  # no timeline: not a recorded experiment run
                raise ToolError(str(error)) from error
            self._analysed[run] = (mtime, loaded)
        return self._analysed[run][1]

    def _experiment(self, handle: str) -> Experiment:
        if handle not in self._experiments:
            raise ToolError(f"No experiment {handle!r} is recording: nador_start_experiment gives one")
        return self._experiments[handle]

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


def _ran_needs(ran: BaseManagement, config: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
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


def _about(about: analysis.About) -> results.SeriesAbout:
    return results.SeriesAbout(**vars(about))


def _summary(summary: analysis.Summary) -> results.WindowSummary:
    return results.WindowSummary(**{key: value for key, value in vars(summary).items() if key != "about"})


def _run_shift(shift: analysis.Shift) -> results.RunShift:
    fields = {key: value for key, value in vars(shift).items() if key not in ("about", "time")}
    return results.RunShift(about=_about(shift.about), **fields)


def _timeline(run: str, events: list[analysis.Event], cursor: str | None) -> results.RunTimeline:
    start = page_start(cursor)
    return results.RunTimeline(
        run=run,
        events=[
            results.RunEvent(offset=e.offset, kind=e.kind, what=e.what, evidence=e.evidence)
            for e in events[start : start + PAGE]
        ],
        next_cursor=next_cursor(start, PAGE, len(events)),
    )


def _state(monitoring: MonitoringManagement, metric: str) -> str:
    """A metric's state, for the record: off, running, or deployed, stopped."""
    metrics = monitoring.deployment_model.monitoring.metrics
    if metrics.get(metric) is None:
        return "off"
    return "running" if metrics.running(metric) else "deployed, stopped"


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


def _test_line(test: results.TrafficTest) -> str:
    """One test's result in an action's output: its throughput, or its error."""
    if test.error:
        return f"error: {test.error}"
    return f"sent {test.sent_mbps} Mb/s, received {test.received_mbps} Mb/s, retransmits {test.retransmits}"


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
